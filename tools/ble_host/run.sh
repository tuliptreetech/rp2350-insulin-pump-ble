#!/usr/bin/env bash
# Run one of the host-side Bluetooth scripts in tools/ble_host with its
# pinned Bumble, creating the venv on first use:
#   tools/ble_host/run.sh controller [args]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$1"; shift
exec uv run --quiet --project "$here" python "$here/$script.py" "$@"
