#!/usr/bin/env bash
# Image digests for the release workflow (`.github/workflows/release.yml`):
#
# - `check <digest>`: fails unless the digest is a SHA-256 digest
#   (`sha256:<64 lowercase hex digits>`), as `push` outputs it, before
#   `scan` scans it and `release-image` signs and tags it.
# - `lookup <image>:<tag>`: prints the digest the tag points to, or nothing
#   if the tag doesn't exist ("not found" or "manifest unknown"); any other
#   error (e.g., rate limits) fails, so that a check of whether a version is
#   released never passes by mistake. The matching of the registry's error
#   messages is best-effort: if they change, the lookup fails closed.
#
# Errors are GitHub annotations on standard error (standard output carries
# only the digest). Needs Docker Buildx and jq.
set -euo pipefail

check() {
    if [[ ! "$1" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo "::error::Invalid image digest '$1'" >&2
        return 1
    fi
}

case "${1:-}" in
    check)
        check "${2:-}"
        ;;
    lookup)
        ref="${2:?usage: image_digest.sh lookup <image>:<tag>}"
        status=0
        output="$(docker buildx imagetools inspect "${ref}" \
            --format '{{ json .Manifest }}' 2>&1)" || status=$?
        if [[ "${status}" != 0 ]]; then
            if grep -qiE 'not found|manifest unknown' <<< "${output}"; then
                exit 0
            fi
            echo "::error::Cannot look up ${ref}: ${output}" >&2
            exit 1
        fi
        digest="$(jq -r .digest <<< "${output}" 2>/dev/null)" || digest=""
        check "${digest}"
        echo "${digest}"
        ;;
    *)
        echo "usage: image_digest.sh check <digest> | lookup <image>:<tag>" >&2
        exit 2
        ;;
esac
