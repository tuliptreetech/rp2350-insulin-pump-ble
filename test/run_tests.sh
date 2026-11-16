#!/usr/bin/env bash
#
# Run the pump's test suite against both builds, in parallel emulator sessions.
#
# Usage:
#   test/run_tests.sh                    # everything, 4 workers
#   test/run_tests.sh -k cutoff          # anything after goes to pytest
#   PUMP_TEST_WORKERS=1 test/run_tests.sh
#
# Needs both builds (./build.sh) and the emulator up for this project
# (emerson load). Each test starts and stops its own session; sessions already
# running, such as the one `emerson start` recorded, are left alone.
set -euo pipefail
cd "$(dirname "$0")/.."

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

exec emerson run test/run_tests.py ${worker_args[@]+"${worker_args[@]}"} "$@"
