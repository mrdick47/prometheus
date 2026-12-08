#!/usr/bin/env bash
# Verify the pinned AI model files under a drive root against scripts/models.manifest
# (size, then SHA-256 with sha256sum). A file that is not on the drive is only reported;
# a file whose size or hash differs is a MISMATCH and the exit code is 1. Reads only.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<'USAGE'
Usage: verify-models.sh [DRIVE_ROOT] [MANIFEST]

Check every model file listed in scripts/models.manifest that is present under DRIVE_ROOT
(default: the folder above scripts/) against its pinned size and SHA-256.
Exit 0 when nothing differs (absent files are only listed), 1 on a mismatch, 2 on a bad manifest.
USAGE
}

case "${1:-}" in -h|--help) usage; exit 0 ;; esac

root="${1:-${SCRIPT_DIR}/..}"
manifest="${2:-${SCRIPT_DIR}/models.manifest}"

if command -v sha256sum >/dev/null 2>&1; then
  sha256_of() { sha256sum -- "$1" | awk '{print $1}'; }
else
  sha256_of() { shasum -a 256 -- "$1" | awk '{print $1}'; }   # macOS
fi

mismatches=0
while IFS= read -r line || [[ -n "${line}" ]]; do
  line="${line%$'\r'}"
  [[ -z "${line//[[:space:]]/}" || "${line}" == \#* ]] && continue
  IFS=$'\t' read -r _kind dir file sha size _url <<<"${line}"
  if [[ -z "${file:-}" || "${#sha}" -ne 64 || ! "${size}" =~ ^[0-9]+$ ]]; then
    echo "verify-models: bad manifest line: ${line}" >&2
    exit 2
  fi
  path="${root}/${dir}/${file}"
  if [[ ! -f "${path}" ]]; then
    echo "absent   ${dir}/${file}"
    continue
  fi
  actual_size="$(wc -c <"${path}" | tr -d '[:space:]')"
  if [[ "${actual_size}" != "${size}" ]]; then
    echo "MISMATCH ${dir}/${file} : size ${actual_size}, pinned ${size}"
    mismatches=$((mismatches + 1))
    continue
  fi
  actual_sha="$(sha256_of "${path}")"
  if [[ "${actual_sha}" != "${sha}" ]]; then
    echo "MISMATCH ${dir}/${file} : sha256 ${actual_sha}, pinned ${sha}"
    mismatches=$((mismatches + 1))
    continue
  fi
  echo "ok       ${dir}/${file}"
done <"${manifest}"

[[ "${mismatches}" -eq 0 ]]
