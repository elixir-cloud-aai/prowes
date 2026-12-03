# shellcheck shell=bash
# shellcheck disable=SC2154 # api, backend_name, backend_api, final_wait: of the sourcing script
# Functions shared by the integration tests against real WES implementations
# (`check.sh` of this directory and of each backend's directory), sourced by
# them. They expect these variables of the sourcing script:
#
# - `api`: base URL of proWES's WES API;
# - `backend_name`: name of the WES implementation, for messages;
# - `backend_api`: base URL of its WES API in the Compose network (it isn't
#   published on the host);
# - `final_wait`: polls of each wait, about one a second.
#
# They keep the last response of proWES in the file `${body}`, the access
# token of requests in `${token}` (sent to curl on its standard input, so
# that it doesn't show up in the process list) and the run that is canceled
# while it runs, once created, in `${running}`: on failure, `on_exit`
# cancels it (best effort, where the backend cancels runs), so that it
# doesn't keep running into the next test run, and shows the logs of the
# services. A test that tags that run with the value `${running_tag}` of the
# tag `${running_tag_name}` (set before it creates the run) lets `on_exit`
# find the run when its creation failed after proWES accepted it.

body="$(mktemp)"
token=""
running=""
running_tag=""
running_tag_name=integration_test_run

# The identifiers of the runs of proWES (of the first 100) that aren't
# finished and have the tag `${running_tag_name}` with the value `$1`
tagged_runs() {
  local run
  for run in $(get_quietly "/runs?page_size=100" \
      | jq -r '.runs[]? | select(.state | IN("COMPLETE", "EXECUTOR_ERROR",
          "SYSTEM_ERROR", "CANCELED", "PREEMPTED") | not) | .run_id'); do
    if get_quietly "/runs/${run}" \
        | jq -e --arg name "${running_tag_name}" --arg value "$1" \
          '.request.tags[$name] == $value' > /dev/null; then
      echo "${run}"
    fi
  done
}

# Request a path of proWES with the access token (on curl's standard
# input) and print the response body, without checks
get_quietly() {
  printf 'Authorization: Bearer %s\n' "${token}" \
    | curl --silent --max-time 60 --header @- "${api}$1"
}

on_exit() {
  local status=$?
  rm -f "${body}"
  if [ "${status}" -ne 0 ]; then
    if [ -z "${running}" ] && [ -n "${running_tag}" ]; then
      running="$(tagged_runs "${running_tag}" | head -n 1)" || true
    fi
    if [ -n "${running}" ]; then
      printf 'Authorization: Bearer %s\n' "${token}" \
        | curl --silent --output /dev/null --max-time 60 --header @- \
          -X POST "${api}/runs/${running}/cancel" || true
    fi
    echo "Integration test failed; logs of the services:"
    docker compose logs --tail 100 || true
  fi
  exit "${status}"
}
trap on_exit EXIT

# Run a command with a limit of 60 seconds where `timeout` exists
limited() {
  if command -v timeout > /dev/null; then
    timeout 60 "$@"
  else
    "$@"
  fi
}

# Request a path of the WES API of the backend from the Compose network
# (from the fake WES, which has Python), with an optional URL-encoded form
# (`<key>=<value>` arguments); prints the status and the JSON body as
# `{"status": ..., "body": ...}`
backend() {
  limited docker compose exec -T fake-wes python -c '
import json, sys, urllib.error, urllib.parse, urllib.request
url, method, path, fields = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
data = urllib.parse.urlencode([tuple(f.split("=", 1)) for f in fields]).encode() if fields else None
request = urllib.request.Request(url + path, data=data, method=method)
try:
    with urllib.request.urlopen(request, timeout=60) as response:
        status, body = response.status, response.read()
except urllib.error.HTTPError as error:
    status, body = error.code, error.read()
print(json.dumps({"status": status, "body": json.loads(body)}))
' "${backend_api}" "$@"
}

# Print the version of the backend and the WES versions of its service info,
# to the job summary too in CI; checks that it lists supported WES versions
# and, where it has a `type`, that it is a WES (a service info without
# `type`, which isn't a GA4GH service info, is reported as such)
report_versions() {
  local info summary
  info="$(backend GET /service-info)"
  jq -e '.status == 200 and (.body.supported_wes_versions | length > 0)
    and (.body.type == null or .body.type.artifact == "wes")' <<< "${info}" > /dev/null \
    || { echo "::error::${backend_name}: no service info of a WES"; echo "${info}"; return 1; }
  summary="$(jq -r --arg name "${backend_name}" '.body | "\($name) \(.version // "(no version)") reports WES version \(.type.version // "none (no `type`)") (`type.version`), supported WES versions \(.supported_wes_versions | join(", ")) (`supported_wes_versions`)"' <<< "${info}")"
  echo "${summary}"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    echo "${summary}" >> "${GITHUB_STEP_SUMMARY}"
  fi
}

# Request a path of proWES, with an optional form (curl `--form-string`
# arguments); check the status and that the JSON response matches a jq
# filter
check() {
  local method="$1" path="$2" status="$3" filter="$4" actual field
  shift 4
  local args=(--silent --show-error --max-time 60 --output "${body}"
    --write-out '%{http_code}' -X "${method}"
    --header 'Accept: application/json' --header @-)
  for field in "$@"; do
    args+=(--form-string "${field}")
  done
  actual="$(printf 'Authorization: Bearer %s\n' "${token}" \
    | curl "${args[@]}" "${api}${path}")" \
    || { echo "::error::${method} ${path}: request failed"; return 1; }
  if [ "${actual}" != "${status}" ] \
      || ! jq -e "${filter}" "${body}" > /dev/null; then
    echo "::error::${method} ${path}: status ${actual}, expected ${status} and ${filter}"
    cat "${body}"
    return 1
  fi
}

# Wait until a run has a state; fails at once if it ends in another one
await_state() {
  local state=""
  for _ in $(seq "${final_wait}"); do
    check GET "/runs/$1/status" 200 '.state != null'
    state="$(jq -r .state "${body}")"
    [ "${state}" = "$2" ] && return
    case "${state}" in
      COMPLETE | EXECUTOR_ERROR | SYSTEM_ERROR | CANCELED | PREEMPTED) break ;;
    esac
    sleep 1
  done
  echo "::error::run $1 is ${state}, not $2"
  check GET "/runs/$1" 200 'true'
  cat "${body}"
  return 1
}

# Wait until the run log of a run matches a jq filter: the Celery worker
# stores the final state before it fetches and stores the final run log
await_log() {
  for _ in $(seq "${final_wait}"); do
    check GET "/runs/$1" 200 '.run_id != null'
    jq -e "$2" "${body}" > /dev/null 2>&1 && return
    sleep 1
  done
  echo "::error::run log of run $1 doesn't match $2"
  cat "${body}"
  return 1
}

# The identifier of a run of proWES at the backend, from proWES's database
backend_id() {
  local remote
  remote="$(limited docker compose exec -T mongodb mongosh --quiet runStore \
    --eval "print(db.runs.findOne({'run_log.run_id': '$1'}).wes_endpoint.run_id)")"
  if [ -z "${remote}" ]; then
    echo "::error::run $1 has no identifier at ${backend_name}" >&2
    return 1
  fi
  echo "${remote}"
}

# The state of a run of proWES as the backend reports it
backend_state() {
  local remote
  remote="$(backend_id "$1")" || return 1
  backend GET "/runs/${remote}/status" | jq -r .body.state
}

# Get an access token of the smoke test's fake identity provider
get_token() {
  token="$(limited docker compose exec -T fake-wes python /smoke/fake_wes.py token alice)"
}
