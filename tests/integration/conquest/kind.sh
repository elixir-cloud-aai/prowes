# shellcheck shell=bash
# The kind cluster of the integration test against Conquest, sourced by
# `setup.sh` and `check.sh` of this directory: its name (`config.yaml` and
# the CI job, which can't read it, repeat it) and a guard against running
# on another cluster.

CLUSTER=prowes-conquest

# Fail unless the current context is kind's context of the cluster and
# points to the API server of the kind cluster of that name, as `kind get
# kubeconfig` names it: both scripts read from or write to the current
# context's cluster
require_kind_cluster() {
  local context server kind_server
  context="$(kubectl config current-context)"
  if [ "${context}" != "kind-${CLUSTER}" ]; then
    echo "::error::the current context is ${context}, not kind-${CLUSTER}" >&2
    return 1
  fi
  server="$(kubectl config view --minify \
    -o jsonpath='{.clusters[0].cluster.server}')"
  kind_server="$(kind get kubeconfig --name "${CLUSTER}" \
    | kubectl config view --kubeconfig /dev/stdin \
      -o jsonpath="{.clusters[?(@.name==\"kind-${CLUSTER}\")].cluster.server}")"
  if [ -z "${kind_server}" ] || [ "${server}" != "${kind_server}" ]; then
    echo "::error::the context kind-${CLUSTER} points to ${server}, not to" \
      "the API server of the kind cluster ${CLUSTER} (${kind_server:-none})" >&2
    return 1
  fi
}
