#!/usr/bin/env bash
#
# Run the pump with a scripted phone on a session of its own: boot a build,
# bridge the emulated phone's HCI (the radio model's ble_central broker) to
# TCP, run tools/ble_host/phone.py on it, and show the firmware's console and
# the phone's launches together.
#
# Usage:
#   tools/ble_scenario.sh <vulnerable|hardened> [phone args...]
#
#   tools/ble_scenario.sh vulnerable crash-loop --relaunch 3     # the recall
#   tools/ble_scenario.sh hardened   crash-loop --relaunch 3
#   tools/ble_scenario.sh vulnerable periodic --every 30         # a well-behaved app
#
# The run ends when the phone does: after its --launches or --duration, or
# when it hasn't seen the pump for --give-up seconds (it has shut down). The
# session is then stopped. Logs go to build/scenario/<time>-<build>/: bridge.log
# (the firmware's console), phone.log, and phone.jsonl (one JSON object per
# launch).
#
# Needs both builds (./build.sh) and the emulator up for this project
# (emerson load). The bridge takes the first free localhost TCP port from
# $PUMP_HCI_PORT (default 9000) on. Concurrent runs started at the same moment
# can pick the same port, so stagger them or set PUMP_HCI_PORT for each.
#
# The bridge also serves its live traffic page (tools/ble_view.py) on the first
# free localhost port from 8078, and prints the address. PUMP_BLE_VIEW=8090 picks
# the port (it must be free) and also waits for Enter when the phone is done, so
# the page can still be looked at; PUMP_BLE_VIEW=off runs without the page.
#
# PUMP_VIEW=1 prints the address of the delivery view (.emerson/views/pump.html,
# which Franklin serves) on the new session and waits for Enter before the phone
# runs, so the view is open for every step; it too waits for Enter at the end:
#
#   PUMP_VIEW=1 tools/ble_scenario.sh vulnerable bolus --bolus 2
#
# `relay` in place of the phone's mode runs tools/ble_host/relay.py instead:
# a real phone, through the Mac's own Bluetooth, drives the pump until Ctrl-C.
# The rest of the arguments go to the relay. USB power is plugged in first so
# the tiny cell doesn't shut the pump down after about six minutes;
# PUMP_ON_BATTERY=1 leaves it on the cell.
#
#   tools/ble_scenario.sh vulnerable relay
set -euo pipefail
cd "$(dirname "$0")/.."

build="${1:-}"
case "$build" in
vulnerable | hardened) shift ;;
*)
    sed -n '2,/^set -e/p' "$0" | sed '$d; s/^# \{0,1\}//' >&2
    exit 2
    ;;
esac

# The first free localhost port from $PUMP_HCI_PORT (9000) on. Something else
# listening there (VS Code forwards ports on localhost, for one) would take the
# phone's connection instead of the bridge.
port_free() { python3 -c "import socket,sys; socket.socket().bind(('127.0.0.1', int(sys.argv[1])))" "$1" 2>/dev/null; }
PORT="${PUMP_HCI_PORT:-9000}"
for _ in $(seq 20); do
    port_free "$PORT" && break
    PORT=$((PORT + 1))
done
if ! port_free "$PORT"; then
    echo "No free localhost port from ${PUMP_HCI_PORT:-9000} on; set PUMP_HCI_PORT." >&2
    exit 1
fi
if [ ! -f "build/pump_$build.bin" ]; then
    echo "No firmware at build/pump_$build.bin - run ./build.sh first." >&2
    exit 1
fi
if ! emerson ctl project >/dev/null 2>&1; then
    echo "The emulator is not running for this project - run 'emerson load' first." >&2
    exit 1
fi

# The traffic view is always served, on the first free port from 8078, unless
# PUMP_BLE_VIEW names one (which must be free) or is "off".
VIEW_ASKED="${PUMP_BLE_VIEW:-}"
VIEW=""
view_args=()
case "$VIEW_ASKED" in
off | 0) VIEW_ASKED="" ;;
"")
    VIEW=8078
    for _ in $(seq 20); do
        [ "$VIEW" != "$PORT" ] && port_free "$VIEW" && break
        VIEW=$((VIEW + 1))
    done
    if [ "$VIEW" = "$PORT" ] || ! port_free "$VIEW"; then
        echo "No free localhost port from 8078 on for the traffic view; running without it." >&2
        VIEW=""
    fi
    ;;
*)
    VIEW="$VIEW_ASKED"
    if [ "$VIEW" = "$PORT" ] || ! port_free "$VIEW"; then
        echo "Port $VIEW (PUMP_BLE_VIEW) is in use." >&2
        exit 1
    fi
    ;;
esac
[ -n "$VIEW" ] && view_args=(-p "$VIEW")

PVIEW="${PUMP_VIEW:-}"

out="build/scenario/$(date +%Y%m%d-%H%M%S)-$build"
mkdir -p "$out"

session=""
bridge_pid=""
cleanup() {
    set +e   # every step runs, whatever the one before it returned
    if [ -n "$bridge_pid" ]; then
        kill "$bridge_pid" 2>/dev/null
        wait "$bridge_pid" 2>/dev/null
    fi
    [ -n "$session" ] && emerson run tools/session.py stop "$session" >/dev/null
    echo "logs: $out"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

echo "booting the $build build on a new session..."
session="$(emerson run tools/session.py start "$build" | tail -1)"
echo "session $session, HCI bridge on localhost:$PORT"

# The bridge also prints the firmware's console. All of it goes to bridge.log;
# the terminal gets status lines, alarms, shutdown, and the Bluetooth lines that
# aren't one-per-launch.
emerson run -p "$PORT" ${view_args[@]+"${view_args[@]}"} --session "$session" \
    tools/hci_bridge.py --port "$PORT" --console ${VIEW:+--view "$VIEW"} \
    > >(tee "$out/bridge.log" |
        grep --line-buffered -E '^\[pump\]|ALARM|cleared|^\[ble\] (up|excessive|back-off)|^Traceback|Error' |
        sed -u 's/^/  fw | /') 2>&1 &
bridge_pid=$!
until grep -q "listening on" "$out/bridge.log" 2>/dev/null; do
    if ! kill -0 "$bridge_pid" 2>/dev/null; then
        echo "the bridge didn't start; see $out/bridge.log" >&2
        exit 1
    fi
    sleep 0.5
done
[ -n "$VIEW" ] && echo "traffic view on http://localhost:$VIEW"
if [ -n "$PVIEW" ]; then
    echo "pump view on http://localhost:10314/views/${EMERSON_PROJECT:-rp2350w}/$session/workspace/pump.html"
    if [ -t 0 ]; then
        read -r -p "open it, then press Enter to start the phone... " _ || true
    fi
fi

set +e
if [ "${1:-}" = relay ]; then
    shift
    if [ -z "${PUMP_ON_BATTERY:-}" ]; then
        emerson ctl --session "$session" action /world/usb restore >/dev/null && echo "USB power plugged in"
    fi
    tools/ble_host/run.sh relay "$@" --bridge "tcp-client:127.0.0.1:$PORT" 2>&1 | tee "$out/relay.log"
    exit "${PIPESTATUS[0]}"
fi
tools/ble_host/run.sh phone "$@" --bridge "tcp-client:127.0.0.1:$PORT" --jsonl "$out/phone.jsonl" \
    2>&1 | tee "$out/phone.log" | grep --line-buffered -v ' INFO \| DEBUG '
status=${PIPESTATUS[0]}
set -e
sleep 2   # the firmware's last lines
if [ -n "$VIEW_ASKED$PVIEW" ] && [ -t 0 ]; then
    read -r -p "the phone is done; press Enter to stop the session and the views... " _ || true
fi
exit "$status"
