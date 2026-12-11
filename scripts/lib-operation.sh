#!/usr/bin/env bash
# Source only. Call before any destination checks/writes; pass the complete
# script invocation. The exec preserves the descriptor, including through Bash.
docal_operation_enter() {
  local sites_dir="$1"; shift
  local helper
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/operation_coordinator.py"
  if [[ -n "${DOCAL_OPERATION_FD:-}" ]]; then
    python3 "${helper}" --sites-dir "${sites_dir}" --check-inherited || exit "$?"
  else
    exec python3 "${helper}" --sites-dir "${sites_dir}" -- "$@"
  fi
}
