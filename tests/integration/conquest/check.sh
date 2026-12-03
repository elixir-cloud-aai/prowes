#!/usr/bin/env bash
# Integration test of proWES against Conquest, a real WES implementation
# that runs workflows on its own TES on Kubernetes, set up on a kind
# cluster by `setup.sh` and reached by proWES as `compose.yaml` of this
# directory describes (on top of the smoke test's override): runs of
# Snakemake and WDL workflows that complete, fail and are canceled while they
# run,
# with their states, run logs and the run list as clients see them, and the
# states and tasks that Conquest reports for them. Requests carry an access
# token of the smoke test's fake identity provider. It also reports the WES
# versions of Conquest's service info (to the job summary in CI). The
# functions it shares with the other integration tests are in `../lib.sh`.
#
# Conquest fetches workflows from GitHub repositories only (a `git clone`
# and a checkout of a commit of a branch or tag): the runs use the
# Snakefiles of the WESkit test (`../weskit/workflows/`) and the WDL
# workflows of `workflows/` in this repository, at the commit
# `WORKFLOW_REVISION`, which must be on its `dev` branch. Nextflow (`NFL`)
# isn't covered: Conquest's Nextflow runner needs `main.nf` at the root of
# the repository (see `docs/development.md`).
#
# Run it from the repository root, with the base URL of proWES's WES API as
# argument (default `http://localhost:8090/ga4gh/wes/v1`), after `setup.sh`
# and after starting the services (see `compose.yaml`); needs curl, jq,
# kubectl (with `KUBECONFIG` of the cluster) and Docker Compose, with
# `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` as for `up` (the defaults
# below). Each wait polls up to `FINAL_WAIT` times (default 600), about once
# a second: the first run pulls Conquest's runner and task images. Every
# request has a limit of 60 seconds (for the whole Compose call only where
# `timeout` of GNU coreutils exists). On failure, it cancels the sleeping
# run and shows the logs of the services.
set -euo pipefail

api="${1:-http://localhost:8090/ga4gh/wes/v1}"
export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yaml:tests/smoke/compose.yaml:tests/integration/conquest/compose.yaml}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-prowes-integration-conquest}"
final_wait="${FINAL_WAIT:-600}"
backend_name=Conquest
backend_api=http://prowes-conquest-control-plane:30080/ga4gh/wes/v1
# The repository and commit of the workflows
workflow_repository=https://github.com/elixir-cloud-aai/prowes
WORKFLOW_REVISION=944d42802106b63084eca5f54df5d89a8bf7589d
# shellcheck source=tests/integration/lib.sh
source "$(dirname "$0")/../lib.sh"

# The workflow types that the test runs at Conquest, as `<type> <type
# version> <engine parameter> <path> <greeting task>` lines: Snakemake at
# the version of Snakemake that Conquest runs (which Conquest takes as the
# version of the workflow type), and WDL; the engine parameter names the
# workflow file, whose path has `%s` for the workflow (`hello`, `fail`,
# `sleep`); the run of `hello` has a task whose name starts with the
# greeting task
workflow_types=(
  "SMK 9.17.3 snakefile tests/integration/weskit/workflows/%s/Snakefile snakejob.greeting."
  "WDL 1.0 main_workflow_path tests/integration/conquest/workflows/%s/main.wdl call-greeting"
)

# Create a run of the workflow `$1` of the current workflow type with
# parameters; the identifier is in `${id}`
create() {
  local path
  # shellcheck disable=SC2059 # the format is the path of `workflow_types`
  printf -v path "${path_format}" "$1"
  check POST /runs 200 '.run_id | length > 0' \
    "workflow_params=$2" "workflow_type=${type}" \
    "workflow_type_version=${version}" "workflow_url=${workflow_repository}" \
    "workflow_engine_parameters={\"revision\": \"${WORKFLOW_REVISION}\", \"${engine_parameter}\": \"${path}\"}"
  id="$(jq -r .run_id "${body}")"
}

# The content of an object of Conquest's S3 server (`s3://<bucket>/<key>`),
# read from the server's directory
s3_file() {
  local key="${1#s3://}"
  kubectl -n conquest exec deploy/s3 -c versitygw -- cat "/data/${key}"
}

# The Pods of a run at Conquest (its runner and its tasks, which carry the
# run's identifier as label `conquest.io/run-id`), in any phase or in the
# phases of the field selector `$2`, as `<job type> <name> <phase>` lines
# (`runner` for the runner); fails if kubectl fails, so that an error never
# reads as "no Pods"
run_pods() {
  local remote
  remote="$(backend_id "$1")" || return 1
  kubectl -n conquest get pods -l "conquest.io/run-id=${remote}" \
    ${2:+--field-selector "$2"} --no-headers \
    -o custom-columns='TYPE:.metadata.labels.conquest\.io/job-type,NAME:.metadata.name,PHASE:.status.phase'
}

echo "Conquest: service info"
report_versions

get_token

for workflow_type in "${workflow_types[@]}"; do
  read -r type version engine_parameter path_format greeting_task \
    <<< "${workflow_type}"

  echo "proWES: a run that completes (${type})"
  message="integration-$(date +%s)-${RANDOM}"
  create hello "{\"message\": \"${message}\"}"
  done_id="${id}"
  await_state "${done_id}" COMPLETE
  await_log "${done_id}" '.run_log.end_time != null'
  check GET "/runs/${done_id}" 200 "
    .run_id == \"${done_id}\"
    and .state == \"COMPLETE\"
    and .request.workflow_url == \"${workflow_repository}\"
    and .request.workflow_type == \"${type}\"
    and .request.workflow_params.message == \"${message}\"
    and (.run_log.stdout | startswith(\"s3://\"))"
  [ "$(backend_state "${done_id}")" = COMPLETE ] \
    || { echo "::error::run ${done_id} isn't complete at Conquest"; exit 1; }
  # Conquest's run log has no exit code; its tasks (one per Snakemake job or
  # WDL call, on its TES) have theirs
  remote="$(backend_id "${done_id}")"
  tasks="$(backend GET "/runs/${remote}/tasks")"
  if ! jq -e --arg task "${greeting_task}" \
      '.status == 200 and any(.body.task_logs[]; (.name | startswith($task)) and .exit_code == 0)' \
      <<< "${tasks}" > /dev/null; then
    echo "::error::run ${done_id} has no successful task greeting at Conquest"
    echo "${tasks}"
    exit 1
  fi
  # Conquest lists the outputs of WDL runs (not of Snakemake runs) in the run
  # log, as objects of its S3 server: the greeting holds the message
  if [ "${type}" = WDL ]; then
    greeting="$(backend GET "/runs/${remote}" \
      | jq -r '.body.outputs["hello.greeting_file"] // empty')"
    [ -n "${greeting}" ] \
      || { echo "::error::run ${done_id} has no greeting at Conquest"; exit 1; }
    [ "$(s3_file "${greeting}")" = "${message}" ] \
      || { echo "::error::the greeting of run ${done_id} isn't the message"; exit 1; }
  fi
  check GET '/runs?page_size=100' 200 \
    "any(.runs[]; .run_id == \"${done_id}\" and .state == \"COMPLETE\")"
  # Finished runs aren't cancelable (not forwarded to Conquest)
  check POST "/runs/${done_id}/cancel" 409 '.status == 409'

  echo "proWES: a run that fails (${type})"
  create fail '{}'
  failed="${id}"
  await_state "${failed}" EXECUTOR_ERROR
  check GET "/runs/${failed}" 200 '.state == "EXECUTOR_ERROR"'
  [ "$(backend_state "${failed}")" = EXECUTOR_ERROR ] \
    || { echo "::error::run ${failed} isn't failed at Conquest"; exit 1; }

  echo "proWES: a run that is canceled while it runs (${type})"
  create sleep '{"seconds": 600}'
  running="${id}"
  await_state "${running}" RUNNING
  # Cancel once the task of the run (the sleep, a Pod of Conquest's TES)
  # runs, so that the test shows that Conquest stops the runner and the task
  for _ in $(seq "${final_wait}"); do
    pods="$(run_pods "${running}" status.phase=Running)"
    grep -qv '^runner ' <<< "${pods}" && break
    sleep 1
  done
  if ! grep -qv '^runner ' <<< "${pods}"; then
    echo "::error::the task of run ${running} doesn't run at Conquest"
    run_pods "${running}"
    exit 1
  fi
  check POST "/runs/${running}/cancel" 200 ".run_id == \"${running}\""
  await_state "${running}" CANCELED
  [ "$(backend_state "${running}")" = CANCELED ] \
    || { echo "::error::run ${running} isn't canceled at Conquest"; exit 1; }
  # Conquest deletes the runner and the task Pods of a canceled run (in any
  # phase)
  for _ in $(seq 120); do
    pods="$(run_pods "${running}")"
    [ -z "${pods}" ] && break
    sleep 1
  done
  if [ -n "${pods}" ]; then
    echo "::error::Pods of run ${running} are left at Conquest"
    echo "${pods}"
    exit 1
  fi
  running=""
  check GET '/runs?page_size=100' 200 \
    "any(.runs[]; .run_id == \"${failed}\" and .state == \"EXECUTOR_ERROR\")"
done

echo "Integration test passed"
