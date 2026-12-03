#!/usr/bin/env bash
# Integration test of proWES against WESkit, a real WES implementation,
# started with the Compose override of this directory (`compose.yaml`, on
# top of the smoke test's override): runs of the workflows of `workflows/`,
# for each workflow type (Snakemake and Nextflow), that complete and fail,
# and one that WESkit can't cancel, with their states, run logs and the run
# list as clients see them, and the states and outputs that WESkit reports
# for them. Requests carry an access token of
# the smoke test's fake identity provider. It also reports the WES version
# of WESkit's service info (to the job summary in CI). The functions it
# shares with the other integration tests are in `../lib.sh`.
#
# Run it from the repository root, with the base URL of proWES's WES API as
# argument (default `http://localhost:8090/ga4gh/wes/v1`), after starting
# the services (see `compose.yaml`); needs curl, jq and Docker Compose, with
# `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` as for `up` (the defaults
# below). Each wait polls up to `FINAL_WAIT` times (default 300), about once
# a second. Every request has a limit of 60 seconds (for the whole Compose
# call only where `timeout` of GNU coreutils exists). On failure, it shows
# the logs of the services.
set -euo pipefail

api="${1:-http://localhost:8090/ga4gh/wes/v1}"
export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yaml:tests/smoke/compose.yaml:tests/integration/weskit/compose.yaml}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-prowes-integration-weskit}"
final_wait="${FINAL_WAIT:-300}"
backend_name=WESkit
backend_api=http://weskit:5000/ga4gh/wes/v1
# shellcheck source=tests/integration/lib.sh
source "$(dirname "$0")/../lib.sh"

# The workflow types of the runs: type, version (WESkit takes the version
# of the engine in its image as the version of the workflow type), the file
# of each workflow of `workflows/<workflow>/` and the engine's command
workflow_types=("SMK 9.16.3 Snakefile snakemake" "NFL 25.04.3 main.nf nextflow")

# Create a run of a workflow of `workflows/` (relative to WESkit's
# directory of installed workflows, `WESKIT_WORKFLOWS`: WESkit takes no
# other URLs but those of TRS) with parameters, of the workflow type
# `${type}` at `${version}`, from the file `${file}`; the identifier is in
# `${id}`
create() {
  check POST /runs 200 '.run_id | length > 0' \
    "workflow_params=$2" "workflow_type=${type}" \
    "workflow_type_version=${version}" "workflow_url=$1/${file}"
  id="$(jq -r .run_id "${body}")"
}

# A file of the run directory of a run of proWES at WESkit (`WESKIT_DATA`,
# in a directory named after the first 4 characters of the run's
# identifier at WESkit)
run_file() {
  local remote
  remote="$(backend_id "$1")" || return 1
  # shellcheck disable=SC2016 # expanded by sh in the container
  limited docker compose exec -T weskit-worker sh -c \
    'cat "/data/$(printf %.4s "$1")/$1/$2"' sh "${remote}" "$2"
}

echo "WESkit: service info"
report_versions

get_token

for entry in "${workflow_types[@]}"; do
  read -r type version file engine <<< "${entry}"

  # The output file is in the run directory at WESkit, which lists it in
  # the run's outputs (as a list of paths, not an object as WES has them,
  # so proWES doesn't store them: an invalid field of the run log)
  echo "proWES: a run that completes (${type})"
  message="integration-$(date +%s)-${RANDOM}"
  create hello "{\"message\": \"${message}\"}"
  done_id="${id}"
  await_state "${done_id}" COMPLETE
  await_log "${done_id}" '.run_log.exit_code != null'
  check GET "/runs/${done_id}" 200 "
    .run_id == \"${done_id}\"
    and .state == \"COMPLETE\"
    and .request.workflow_url == \"hello/${file}\"
    and .request.workflow_type == \"${type}\"
    and .request.workflow_params.message == \"${message}\"
    and .run_log.exit_code == 0
    and (.run_log.cmd | index(\"${engine}\") != null)"
  [ "$(backend_state "${done_id}")" = COMPLETE ] \
    || { echo "::error::run ${done_id} isn't complete at WESkit"; exit 1; }
  remote="$(backend_id "${done_id}")"
  greeting="$(backend GET "/runs/${remote}")"
  if ! jq -e '.body.outputs.filesystem | index("greeting.txt") != null' \
      <<< "${greeting}" > /dev/null; then
    echo "::error::run ${done_id} has no output greeting.txt at WESkit"
    echo "${greeting}"
    exit 1
  fi
  # The workflow got the run's parameters
  content="$(run_file "${done_id}" greeting.txt)"
  if [ "${content}" != "${message}" ]; then
    echo "::error::greeting.txt of run ${done_id} is '${content}', not '${message}'"
    exit 1
  fi
  check GET '/runs?page_size=100' 200 \
    "any(.runs[]; .run_id == \"${done_id}\" and .state == \"COMPLETE\")"
  # Finished runs aren't cancelable (not forwarded to WESkit)
  check POST "/runs/${done_id}/cancel" 409 '.status == 409'

  echo "proWES: a run that fails (${type})"
  create fail '{}'
  failed="${id}"
  await_state "${failed}" EXECUTOR_ERROR
  await_log "${failed}" '.run_log.exit_code != null'
  check GET "/runs/${failed}" 200 '.state == "EXECUTOR_ERROR" and .run_log.exit_code != 0'

  # WESkit 1.0.0 doesn't cancel runs (`500`, `NotImplementedError` of its
  # `Manager.cancel()`): proWES passes the error on, and the run goes on,
  # at WESkit and in proWES, until it completes. `on_exit` can't cancel it
  # either if the test fails: the sleep of a minute (long enough for the
  # checks while it runs) bounds how long it runs on
  echo "proWES: a run that WESkit can't cancel (${type})"
  create sleep '{"seconds": 60}'
  running="${id}"
  await_state "${running}" RUNNING
  check POST "/runs/${running}/cancel" 500 \
    '.status == 500 and .detail == "The remote WES service answered with an error."'
  check GET "/runs/${running}/status" 200 '.state == "RUNNING"'
  [ "$(backend_state "${running}")" = RUNNING ] \
    || { echo "::error::run ${running} isn't running at WESkit"; exit 1; }
  await_state "${running}" COMPLETE
  running=""
  check GET '/runs?page_size=100' 200 \
    "any(.runs[]; .run_id == \"${done_id}\") and any(.runs[]; .run_id == \"${failed}\")"
done

echo "Integration test passed"
