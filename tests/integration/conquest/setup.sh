#!/usr/bin/env bash
# Sets up Conquest for the integration test against Conquest (`check.sh` of
# this directory) on the current Kubernetes cluster, which must be the kind
# cluster of `kind.sh` (it refuses other contexts): applies `cluster.yaml`
# (namespace `conquest`, PostgreSQL, an S3 server and their Secrets), then
# installs Conquest's Helm chart from its commit `CONQUEST_COMMIT`
# (Conquest publishes no chart; the images of `values.yaml` are of the same
# commit), and serves Conquest's API at the node port 30080 of the
# cluster's node, where proWES reaches it (`compose.yaml`).
#
# Run it from the repository root, with `KUBECONFIG` set to the cluster's;
# needs curl, tar, kind, kubectl and helm. Run by the matrix entry
# `Conquest` of the `integration` job of `.github/workflows/ci.yml`.
set -euo pipefail

# The commit of Conquest's chart and images (`values.yaml`); update both
# together
CONQUEST_COMMIT=3147d100e4fb6a24b26e998337d97172cdbddcc0
# The node port of Conquest's API, which `config.yaml` and `check.sh` name
# too
NODE_PORT=30080
here="$(dirname "$0")"
# shellcheck source=tests/integration/conquest/kind.sh
source "${here}/kind.sh"

# Only on the kind cluster: the script installs into the current context
require_kind_cluster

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
