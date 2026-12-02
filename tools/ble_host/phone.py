"""A scripted phone for the emulated pump: the companion app, well-behaved or
caught in the crash-and-relaunch loop of FDA recall Z-1609-2024.

The pump's Bluetooth controller is inside the emulated CYW43439, and so is a
phone's, on the same simulated air. This is the phone's host stack: Bumble,
attached to the phone's controller through tools/hci_bridge.py (the
`ble_central` broker, over TCP). It plays the app:

    tools/ble_host/run.sh phone once                   # one sync, then exit
    tools/ble_host/run.sh phone periodic --every 30    # a well-behaved app
    tools/ble_host/run.sh phone crash-loop --relaunch 3  # the recall
    tools/ble_host/run.sh phone stay --for 60 --poll 10  # an app left open
    tools/ble_host/run.sh phone bolus --bolus 2          # deliver one bolus

Each *launch* of the app is what a relaunch does on the phone: scan for
PicoPump, connect, ask for a larger ATT MTU as iOS does, discover the pump
service, read status, and subscribe to history, which starts a sync. Then:

  - a well-behaved launch waits for the sync's end marker, acknowledges it,
    and disconnects (--linger seconds later: an app doesn't hang up the
    instant it's done, and the hardened build's slow-interval request needs
    a few connection events to take);
  - a crashing launch never acknowledges. It drops the link (the OS tearing
    down a dead app's connection) once the sync ends, or after --hold more
    seconds connected, or after --crash-after seconds if that comes first;
  - a staying launch (the app left open on screen) syncs and acknowledges,
    then subscribes to status, which the pump pushes at every battery sample
    (5 s of pump time), and prints a `[phone] status push:` line whenever the
    pump's alarms change. It reads status every --poll seconds, optionally sets
    the basal rate (--basal U/h) and requests one bolus (--bolus U), and
    disconnects --for seconds after connecting. A bolus really runs the pump's
    stepper: it uses reservoir, logs history and draws motor current;
  - a bolus launch syncs and acknowledges, subscribes to status, asks for a
    bolus of --bolus units (default 1), and stays connected until a status
    push shows the reservoir down by that much (delivered), or --timeout
    seconds pass (cut short or never started), then hangs up. One launch
    unless --launches says more, --every seconds apart. The pump view
    (.emerson/views/pump.html) shows the plunger move.

The vulnerable build answers every relaunch with the whole history log at a
fast connection interval; the hardened build sends only what was never
acknowledged, and refuses the 4th connection in 60 s and stops advertising for
30 s. A refused launch shows up here as the pump dropping the link before the
service is discovered.

The phone keeps its own clock, the wall clock. The emulator runs the firmware
at about real time, so 10 s here is about 10 s of pump time, but the two
aren't locked: pump time stops when the session pauses.

Every launch prints one line; --jsonl FILE also writes each as a JSON object,
for scripts and tests. The run ends after --launches launches, --duration
seconds, or when the pump hasn't been seen for --give-up seconds (it has shut
down, or stopped advertising for longer than any back-off).
"""

import argparse
import asyncio
import json
import logging
import struct
import time

from bumble.core import BT_LE_TRANSPORT, UUID, AdvertisingData
from bumble.device import Device, Peer
from bumble.hci import HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR, Address
from bumble.transport import open_transport

log = logging.getLogger("phone")

PUMP_NAME = "PicoPump"
DEFAULT_BRIDGE = "tcp-client:127.0.0.1:9000"
PHONE_ADDRESS = "C0:11:22:33:44:55"   # the static random address the phone connects from
IOS_ATT_MTU = 185   # what an iPhone asks for


def pump_uuid(n):
    return UUID(f"7d1f{n:04x}-5a2c-4e6b-9c3e-2b8a41c0de00")


UUID_SERVICE = pump_uuid(0x0001)
UUID_STATUS = pump_uuid(0x0002)
UUID_BASAL = pump_uuid(0x0003)
UUID_BOLUS = pump_uuid(0x0004)
UUID_CONTROL = pump_uuid(0x0005)
UUID_HISTORY = pump_uuid(0x0006)

RECORD_BYTES = 12

ALARM_NAMES = [
    "OCCLUSION", "PRESSURE_SENSOR_FAULT", "FLOW_SENSOR_LOST", "FLOW_CRC", "AIR_IN_LINE",
    "HIGH_FLOW", "DRIVER_FAULT", "UNDER_DELIVERY", "LOW_BATTERY", "BATTERY_CUTOFF",
    "LOW_RESERVOIR", "EMPTY_RESERVOIR", "EXCESSIVE_CONNECTIONS",
]


def decode_status(b):
    """The 18-byte status blob (firmware/ble.c, status_blob)."""
    mv, pct, flags, res_mu, alarms, basal, next_idx, left = struct.unpack("<HBBIHHIH", b[:18])
    return {
        "battery_mv": mv, "battery_pct": pct, "flags": flags, "reservoir_u": res_mu / 1000,
        "alarms": [n for i, n in enumerate(ALARM_NAMES) if alarms >> i & 1],
        "basal_u_per_h": basal / 1000, "next_record": next_idx, "seconds_left": left,
    }


async def open_bridge(bridge, retry_s=1.0):
    """The bridge's transport, retrying until the bridge is up."""
    while True:
        try:
            return await open_transport(bridge)
        except (OSError, ConnectionError) as e:
            log.info("bridge at %s not up yet (%s); retrying", bridge, e)
            await asyncio.sleep(retry_s)


async def make_phone(transport):
    """The phone: Bumble's host on the emulated phone's controller. Powering
    on resets that controller, so a phone attaching starts from a clean one."""
    device = Device.with_hci("phone", Address(PHONE_ADDRESS), transport.source, transport.sink)
    await device.power_on()
    return device


async def find_pump(device, timeout):
    """The pump's address once it's heard advertising, or None after `timeout`."""
    found = asyncio.get_running_loop().create_future()

    def on_adv(adv):
        name = adv.data.get(AdvertisingData.COMPLETE_LOCAL_NAME)
        if name == PUMP_NAME and not found.done():
            found.set_result(adv.address)

    device.on("advertisement", on_adv)
    await device.start_scanning(filter_duplicates=True)
    try:
        return await asyncio.wait_for(found, timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        device.remove_listener("advertisement", on_adv)
        await device.stop_scanning()


class PumpClient:
    """The pump service over one connection."""

    def __init__(self, connection):
        self.connection = connection
        self.peer = Peer(connection)
        self.chars = {}
        self.records = []
        self.sync_done = asyncio.get_running_loop().create_future()
        self.sync_end_t = None

    async def discover(self):
        await self.peer.discover_services([UUID_SERVICE])
        service = self.peer.get_services_by_uuid(UUID_SERVICE)[0]
        await service.discover_characteristics()
        for uuid in (UUID_STATUS, UUID_BASAL, UUID_BOLUS, UUID_CONTROL, UUID_HISTORY):
            self.chars[uuid] = service.get_characteristics_by_uuid(uuid)[0]

    async def status(self):
        return decode_status(await self.chars[UUID_STATUS].read_value())

    def _on_history(self, value):
        value = bytes(value)
        if value[0] == 0x00:
            body = value[1:]
            for i in range(0, len(body) - RECORD_BYTES + 1, RECORD_BYTES):
                self.records.append(body[i:i + RECORD_BYTES])
        elif value[0] == 0x01 and not self.sync_done.done():
            self.sync_end_t = time.monotonic()
            self.sync_done.set_result(struct.unpack("<II", value[1:9]))  # (next index, sent)

    async def start_sync(self):
        """Subscribe to history, which starts a sync; `sync_done` resolves with
        (next index, records the pump says it sent) at the end marker."""
        await self.chars[UUID_HISTORY].subscribe(self._on_history)

    async def ack(self, next_idx):
        await self.chars[UUID_CONTROL].write_value(struct.pack("<BI", 0x02, next_idx), with_response=True)

    async def subscribe_status(self, on_status):
        await self.chars[UUID_STATUS].subscribe(lambda v: on_status(decode_status(bytes(v))))

    async def write_mu(self, uuid, mu):
        """Write a basal rate (mU/h) or a bolus (mU). Returns None if the pump
        accepted it, or the ATT error code it answered with."""
        try:
            await self.chars[uuid].write_value(struct.pack("<H", mu), with_response=True)
        except Exception as e:  # noqa: BLE001 - bumble's ATT_Error; anything else re-raises below
            if getattr(e, "error_code", None) is None:
                raise
            return e.error_code
        return None


def milli(units):
    return int(round(units * 1000))


async def stay(client, step, args, t_conn, result):
    """The app left open: watch status, poll it, maybe change basal and bolus,
    until --for seconds after connecting."""
    def on_status(st):
        result["notifications"] = result.get("notifications", 0) + 1
        result["status"] = st
        # What the app would show the user: say so whenever the pump's alarms change.
        changes = result["alarm_changes"]
        if not changes or changes[-1]["alarms"] != st["alarms"]:
            t = round(time.monotonic() - t_conn, 2)
            changes.append({"t": t, "alarms": st["alarms"], "battery_pct": st["battery_pct"],
                            "seconds_left": st["seconds_left"]})
            print(f"[phone] status push: alarms={','.join(st['alarms']) or 'none'} "
                  f"batt {st['battery_mv']} mV {st['battery_pct']}% left={st['seconds_left']}s", flush=True)

    result["notifications"] = 0
    result["alarm_changes"] = []
    result["polls"] = 0
    await step(client.subscribe_status(on_status))
    if args.basal is not None:
        err = await step(client.write_mu(UUID_BASAL, milli(args.basal)))
        result["basal"] = "ok" if err is None else f"refused 0x{err:02x}"
    if args.bolus is not None:
        err = await step(client.write_mu(UUID_BOLUS, milli(args.bolus)))
        result["bolus"] = "ok" if err is None else f"refused 0x{err:02x}"
    end = t_conn + args.stay_for
    while (left := end - time.monotonic()) > 0:
        wait = min(args.poll, left) if args.poll > 0 else left
        await step(asyncio.sleep(wait), timeout=wait + 1)
        if args.poll > 0 and time.monotonic() < end:
            result["status"] = await step(client.status())
            result["polls"] += 1


BOLUS_ERRORS = {0x80: "not delivering", 0x81: "one bolus at a time", 0x82: "bad amount",
                0x83: "more than the reservoir holds"}


async def bolus(client, step, args, result):
    """Ask for one bolus and wait until the pump's status says it went out."""
    units = args.bolus if args.bolus is not None else 1.0
    pushed = asyncio.Queue()
    await step(client.subscribe_status(pushed.put_nowait))
    before = (await step(client.status()))["reservoir_u"]
    err = await step(client.write_mu(UUID_BOLUS, milli(units)))
    result.update(bolus_u=units, reservoir_before=before)
    if err is not None:
        result["bolus"] = f"refused 0x{err:02x} ({BOLUS_ERRORS.get(err, 'ATT error')})"
        return
    result["bolus"] = "ok"
    t0 = time.monotonic()
    st = None
    while (left := args.timeout - (time.monotonic() - t0)) > 0:
        try:
            st = await step(pushed.get(), timeout=left)
        except asyncio.TimeoutError:
            break
        if before - st["reservoir_u"] >= units - 1e-6 or any(
                a in st["alarms"] for a in ("OCCLUSION", "AIR_IN_LINE", "DRIVER_FAULT", "EMPTY_RESERVOIR")):
            break
    if st is None:
        st = await step(client.status())
    result["status"] = st
    result["reservoir_after"] = st["reservoir_u"]
    result["delivered_u"] = round(before - st["reservoir_u"], 3)
    result["bolus_s"] = round(time.monotonic() - t0, 2)


async def launch(phone, n, args, crash):
    """One launch of the app. Returns a dict describing what happened."""
    t0 = time.monotonic()
    mode = "crash" if crash else args.mode if args.mode in ("stay", "bolus") else "sync"
    result = {"launch": n, "mode": mode, "outcome": None}

    addr = await find_pump(phone, args.scan_timeout)
    result["scan_s"] = round(time.monotonic() - t0, 2)
    if addr is None:
        result["outcome"] = "not_found"
        return result

    try:
        connection = await phone.connect(addr, transport=BT_LE_TRANSPORT, timeout=args.timeout)
    except Exception as e:  # noqa: BLE001 - any failure to connect is an outcome, not a crash of ours
        result.update(outcome="connect_failed", error=repr(e))
        return result
    t_conn = time.monotonic()
    dropped = asyncio.get_running_loop().create_future()
    connection.on("disconnection", lambda reason: dropped.done() or dropped.set_result(reason))

    async def step(aw, timeout=None):
        """Await `aw` (a GATT step), but fail fast if the pump drops the link
        meanwhile. On `timeout` (default --timeout) raises asyncio.TimeoutError."""
        task = asyncio.ensure_future(aw)
        done, _ = await asyncio.wait({task, dropped}, return_when=asyncio.FIRST_COMPLETED,
                                     timeout=args.timeout if timeout is None else timeout)
        if task in done:
            if task.cancelled():
                # Bumble cancels a pending GATT request when the link goes, and
                # that can land before our own disconnection handler runs.
                raise ConnectionAbortedError("pump dropped the link")
            return task.result()
        task.cancel()
        if dropped in done:
            raise ConnectionAbortedError("pump dropped the link")
        raise asyncio.TimeoutError()

    client = PumpClient(connection)
    try:
        result["mtu"] = await step(client.peer.request_mtu(IOS_ATT_MTU))
        await step(client.discover())
        status = await step(client.status())
        result["status"] = status
        await step(client.start_sync())
        t_sub = time.monotonic()
        if crash:
            # Crash once the sync is over plus --hold, or at --crash-after, whichever is first.
            try:
                await step(asyncio.shield(client.sync_done), timeout=args.crash_after)
                left = args.crash_after - (time.monotonic() - t_sub)
                if args.hold > 0 and left > 0:
                    await step(asyncio.sleep(min(args.hold, left)), timeout=left + 1)
            except asyncio.TimeoutError:
                pass
            result["outcome"] = "crashed"
        else:
            next_idx, _ = await step(asyncio.shield(client.sync_done))
            await step(client.ack(next_idx))
            if mode == "stay":
                await stay(client, step, args, t_conn, result)
                result["outcome"] = "stayed"
            elif mode == "bolus":
                await bolus(client, step, args, result)
                result["outcome"] = ("bolus_delivered" if result.get("delivered_u", 0) >= result["bolus_u"] - 1e-6
                                     else "bolus_refused" if result["bolus"] != "ok" else "bolus_short")
            else:
                if args.linger > 0:
                    await step(asyncio.sleep(args.linger), timeout=args.linger + 1)
                result["outcome"] = "synced"
        if client.sync_done.done():
            result["next_record"], result["sent"] = client.sync_done.result()
            result["sync_s"] = round(client.sync_end_t - t_sub, 3)
    except ConnectionAbortedError as e:
        result.update(outcome="dropped_by_pump", error=str(e))
    except asyncio.TimeoutError:
        result.update(outcome="timeout", error="GATT step timed out")
    except Exception as e:  # noqa: BLE001
        result.update(outcome="dropped_by_pump" if dropped.done() else "error", error=repr(e))
    finally:
        result["records"] = len(client.records)
        if not dropped.done():
            try:
                await connection.disconnect(HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR)
            except Exception:  # noqa: BLE001 - already gone
                pass
        result["connected_s"] = round(time.monotonic() - t_conn, 2)
    return result


def describe(r):
    s = f"launch {r['launch']:3d} {r['mode']:5s} {r['outcome']:15s}"
    if "connected_s" in r:
        s += f" connected {r['connected_s']:5.2f}s, {r['records']:3d} record(s)"
        if "next_record" in r:
            s += f" of {r['next_record']}"
    if st := r.get("status"):
        s += (f" | batt {st['battery_mv']} mV {st['battery_pct']}% left={st['seconds_left']}s"
              f" alarms={','.join(st['alarms']) or 'none'}")
    if r["mode"] == "stay" and "polls" in r:
        s += f" | {r['notifications']} status push(es), {r['polls']} poll(s)"
        for k in ("basal", "bolus"):
            if k in r:
                s += f", {k} {r[k]}"
    if r["mode"] == "bolus" and "bolus" in r:
        s += f" | bolus {r['bolus_u']:.2f} U {r['bolus']}"
        if "delivered_u" in r:
            s += (f", reservoir {r['reservoir_before']:.2f} -> {r['reservoir_after']:.2f} U"
                  f" (the pump counts {r['delivered_u']:.2f} U delivered, {r['bolus_s']:.1f}s)")
    if "error" in r and r["outcome"] not in ("dropped_by_pump",):
        s += f" | {r['error']}"
    return s


async def run(phone, args):
    out = open(args.jsonl, "a") if args.jsonl else None
    start = time.monotonic()
    last_seen = start
    n = 0
    summary = {}
    try:
        while True:
            n += 1
            crash = args.mode == "crash-loop"
            r = await launch(phone, n, args, crash)
            r["t"] = round(time.monotonic() - start, 2)
            summary[r["outcome"]] = summary.get(r["outcome"], 0) + 1
            print(f"[phone] t={r['t']:7.1f}s {describe(r)}", flush=True)
            if out:
                out.write(json.dumps(r) + "\n")
                out.flush()
            now = time.monotonic()
            if r["outcome"] != "not_found":
                last_seen = now
            elif args.give_up and now - last_seen >= args.give_up:
                print(f"[phone] no pump for {now - last_seen:.0f}s: giving up", flush=True)
                break
            if args.mode == "once" or (args.mode == "bolus" and not args.launches) \
                    or (args.launches and n >= args.launches):
                break
            if args.duration and now - start >= args.duration:
                break
            if r["outcome"] != "not_found":
                await asyncio.sleep(args.relaunch if args.mode == "crash-loop" else args.every)
    finally:
        if out:
            out.close()
        print(f"[phone] {n} launch(es) in {time.monotonic() - start:.0f}s: "
              + ", ".join(f"{k} {v}" for k, v in sorted(summary.items())), flush=True)


async def main(args):
    transport = await open_bridge(args.bridge)
    phone = await make_phone(transport)
    try:
        await run(phone, args)
    finally:
        await asyncio.sleep(0.2)   # let the last disconnect out through the TCP transport
        await transport.close()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="A scripted phone for the emulated pump.",
                                 formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("mode", nargs="?", default="once", choices=["once", "periodic", "crash-loop", "stay", "bolus"])
    ap.add_argument("--bridge", default=DEFAULT_BRIDGE)
    g = ap.add_argument_group("app behaviour (wall-clock seconds)")
    g.add_argument("--every", type=float, default=30.0,
                   help="periodic, stay, bolus: time from one launch's disconnect to the next launch")
    g.add_argument("--linger", type=float, default=0.0,
                   help="once, periodic: how long a launch stays connected after acknowledging")
    g.add_argument("--relaunch", type=float, default=3.0, help="crash-loop: time from a crash to the relaunch")
    g.add_argument("--hold", type=float, default=0.0,
                   help="crash-loop: how long a launch stays connected after the sync before crashing")
    g.add_argument("--crash-after", type=float, default=30.0,
                   help="crash-loop: crash this long after subscribing even if the sync isn't over")
    g.add_argument("--for", dest="stay_for", type=float, default=60.0,
                   help="stay: how long each launch stays connected")
    g.add_argument("--poll", type=float, default=10.0, help="stay: time between status reads (0: never)")
    g.add_argument("--basal", type=float, help="stay: set this basal rate, in U/h, on each launch")
    g.add_argument("--bolus", type=float,
                   help="stay, bolus: request a bolus of this many units on each launch (really delivers;"
                        " bolus mode's default is 1)")
    g = ap.add_argument_group("run limits (wall-clock seconds)")
    g.add_argument("--launches", type=int, default=0, help="stop after this many launches (0: no limit)")
    g.add_argument("--duration", type=float, default=0.0, help="stop after this long (0: no limit)")
    g.add_argument("--give-up", type=float, default=120.0,
                   help="stop when the pump hasn't been seen this long (0: never)")
    g.add_argument("--scan-timeout", type=float, default=60.0, help="how long one launch scans")
    g.add_argument("--timeout", type=float, default=30.0, help="how long each GATT step may take")
    ap.add_argument("--jsonl", help="append each launch's result to this file as JSON")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(main(args))
