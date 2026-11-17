#!/usr/bin/env bash
#
# Run the Bluetooth tests: on the host, in tools/ble_host's venv (Bumble,
# pytest), each test with its own emulator sessions, HCI bridges and scripted
# phones (test/ble/scenario.py).
#
# Usage:
#   test/ble/run_tests.sh                 # everything, 4 workers (about 5 min)
#   test/ble/run_tests.sh -k well_behaved # anything after goes to pytest
#   PUMP_TEST_WORKERS=1 test/ble/run_tests.sh
#
# Needs both builds (./build.sh), the emulator up for this project (emerson
# load), and uv. The firmware-only tests are test/run_tests.sh.
set -euo pipefail
cd "$(dirname "$0")/../.."

WORKERS="${PUMP_TEST_WORKERS:-4}"

for bin in build/pump_vulnerable.bin build/pump_hardened.bin; do
    if [ ! -f "$bin" ]; then
        echo "No firmware at $bin - run ./build.sh first." >&2
        exit 1
    fi
done
if ! emerson ctl project >/dev/null 2>&1; then
    echo "The emulator is not running for this project - run 'emerson load' first." >&2
    exit 1
fi

worker_args=()
if [ "$WORKERS" -gt 1 ]; then
    worker_args=(-n "$WORKERS" --dist load)
fi

# --confcutdir keeps pytest from loading test/conftest.py, which is for the
# container (it imports emerson).
exec uv run --quiet --project tools/ble_host --group test \
    pytest test/ble --confcutdir test/ble -p no:cacheprovider -v -ra \
    ${worker_args[@]+"${worker_args[@]}"} "$@"
