#!/usr/bin/env bash
# Check that `dist/` holds exactly the chart that the job `prepare` of the
# release workflow (`.github/workflows/release.yml`) packaged: one file,
# with the name `FILE` and the SHA-256 `SHA256` (outputs of `prepare`).
# Any job of the run can overwrite artifacts with the run's token, so
# `release-chart` and `publish` run this after downloading the chart
# artifact, before they push, sign or attach it. Hidden files count too,
# so that nothing else is in `dist/`. Errors are GitHub annotations.
#
# Usage: FILE=<file> SHA256=<hex> bash scripts/check_chart_artifact.sh
set -euo pipefail

if [[ ! "${FILE:-}" =~ ^prowes-[0-9A-Za-z.+-]+\.tgz$ ]]; then
    echo "::error::Invalid chart file name '${FILE:-}'"
    exit 1
fi
if [[ ! "${SHA256:-}" =~ ^[0-9a-f]{64}$ ]]; then
    echo "::error::Invalid chart checksum '${SHA256:-}'"
    exit 1
fi
shopt -s nullglob dotglob
files=(dist/*)
if [[ "${#files[@]}" -ne 1 || "${files[0]}" != "dist/${FILE}" ]]; then
    echo "::error::Expected one chart in dist/, found: ${files[*]}"
    exit 1
fi
echo "${SHA256}  ${files[0]}" | sha256sum --check --strict
