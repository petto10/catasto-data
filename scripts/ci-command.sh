#!/usr/bin/env bash
# Keep the normal job log and make the failure visible in the check annotations.
set -euo pipefail

log=$(mktemp)
trap 'rm -f "$log"' EXIT
if "$@" 2>&1 | tee "$log"; then
  exit 0
else
  status=$?
  excerpt=$(tail -n 40 "$log" | cut -c 1-240)
  excerpt=${excerpt//%/%25}
  excerpt=${excerpt//$'\r'/%0D}
  excerpt=${excerpt//$'\n'/%0A}
  printf '::error::%s\n' "${excerpt:-Il comando è terminato con un errore}"
  exit "$status"
fi
