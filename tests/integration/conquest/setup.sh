#!/usr/bin/env bash
# Sets up Conquest for the integration test against Conquest (`check.sh` of
# this directory) on the current Kubernetes cluster, a kind cluster
# (`prowes-conquest`; it refuses other contexts):
# applies `cluster.yaml` (namespace `conquest`, PostgreSQL, an S3 server
# and their Secrets), then installs Conquest's Helm chart from its commit `CONQUEST_COMMIT` (Conquest
# publishes no chart; the images of `values.yaml` are of the same commit),
# and serves Conquest's API at the node port 30080 of
# the cluster's node, where proWES reaches it (`compose.yaml`).
#
# Run it from the repository root, with `KUBECONFIG` set to the cluster's;
# needs curl, tar, kind, kubectl and helm. Run by the matrix entry
# `Conquest` of the `integration` job of `.github/workflows/ci.yml`.
set -euo pipefail

# The commit of Conquest's chart and images (`values.yaml`); update both
# together
CONQUEST_COMMIT=3147d100e4fb6a24b26e998337d97172cdbddcc0
# The cluster and the node port of Conquest's API, which `config.yaml`,
# `check.sh` and the CI job name too
CLUSTER=prowes-conquest
NODE_PORT=30080
here="$(dirname "$0")"

# Only on the kind cluster: the script installs into the current context,
# which must be kind's context of the cluster and point to its API server
context="$(kubectl config current-context)"
if [ "${context}" != "kind-${CLUSTER}" ]; then
  echo "The current context is ${context}, not kind-${CLUSTER}" >&2
  exit 1
fi
server="$(kubectl config view --minify \
  -o jsonpath='{.clusters[0].cluster.server}')"
kind_server="$(kind get kubeconfig --name "${CLUSTER}" \
  | kubectl config view --kubeconfig /dev/stdin \
    -o jsonpath="{.clusters[?(@.name==\"kind-${CLUSTER}\")].cluster.server}")"
if [ -z "${kind_server}" ] || [ "${server}" != "${kind_server}" ]; then
  echo "The context kind-${CLUSTER} points to ${server}, not to the API" \
    "server of the kind cluster ${CLUSTER} (${kind_server:-none})" >&2
  exit 1
fi

kubectl apply -f "${here}/cluster.yaml"
kubectl -n conquest rollout status deployment/postgres --timeout 300s
kubectl -n conquest rollout status deployment/s3 --timeout 300s

chart="$(mktemp -d)"
trap 'rm -rf "${chart}"' EXIT
curl --fail --silent --show-error --location --max-time 120 \
  "https://codeload.github.com/anuragxxd/conquest/tar.gz/${CONQUEST_COMMIT}" \
  | tar -xz -C "${chart}" --strip-components 4 \
    "conquest-${CONQUEST_COMMIT}/deploy/charts/conquest"

helm upgrade --install conquest "${chart}" --namespace conquest \
  --values "${here}/values.yaml" --wait --timeout 600s
kubectl -n conquest patch service conquest --type json --patch \
  "[{\"op\": \"replace\", \"path\": \"/spec/ports/0/nodePort\", \"value\": ${NODE_PORT}}]"
