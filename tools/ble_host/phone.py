"""A scripted phone for the emulated pump: the companion app, well-behaved or
caught in the crash-and-relaunch loop of FDA recall Z-1609-2024.

Runs the pump's controller (on the emulator's HCI bridge) and a second
controller for the phone on the same Bumble LocalLink, then plays the app:

    tools/ble_host/run.sh phone once                   # one sync, then exit
    tools/ble_host/run.sh phone periodic --every 30    # a well-behaved app
    tools/ble_host/run.sh phone crash-loop --relaunch 3  # the recall

Each *launch* of the app is what a relaunch does on the phone: scan for
PicoPump, connect, ask for a larger ATT MTU as iOS does, discover the pump
service, read status, and subscribe to history, which starts a sync. Then:

  - a well-behaved launch waits for the sync's end marker, acknowledges it,
    and disconnects;
  - a crashing launch never acknowledges. It drops the link (the OS tearing
    down a dead app's connection) once the sync ends, or after --hold more
    seconds connected, or after --crash-after seconds if that comes first.

The vulnerable build answers every relaunch with the whole history log at a
fast connection interval; the hardened build sends only what was never
acknowledged, and refuses the 4th connection in 60 s and stops advertising for
30 s. A refused launch shows up here as the pump dropping the link before the
service is discovered.

The phone keeps its own clock, the wall clock; the emulator runs the firmware
at about 0.6x real time, so 10 s here is about 6 s of pump time.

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

from bumble.controller import Controller
from bumble.core import BT_LE_TRANSPORT, UUID, AdvertisingData
from bumble.device import Device, Peer
from bumble.hci import HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR, Address
from bumble.host import Host
from bumble.transport.common import AsyncPipeSink

from link import DEFAULT_BRIDGE, PumpLink, open_pump_controller

log = logging.getLogger("phone")

PUMP_NAME = "PicoPump"
PHONE_ADDRESS = "C0:11:22:33:44:55"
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


async def make_phone(link):
    controller = Controller("phone", link=link, public_address=PHONE_ADDRESS)
    host = Host(controller, AsyncPipeSink(controller))
    device = Device(name="phone", address=Address(PHONE_ADDRESS), host=host)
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


async def launch(phone, n, args, crash):
    """One launch of the app. Returns a dict describing what happened."""
    t0 = time.monotonic()
    result = {"launch": n, "mode": "crash" if crash else "sync", "outcome": None}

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
            if args.mode == "once" or (args.launches and n >= args.launches):
                break
            if args.duration and now - start >= args.duration:
                break
            if r["outcome"] != "not_found":
                await asyncio.sleep(args.every if args.mode == "periodic" else args.relaunch)
    finally:
        if out:
            out.close()
        print(f"[phone] {n} launch(es) in {time.monotonic() - start:.0f}s: "
              + ", ".join(f"{k} {v}" for k, v in sorted(summary.items())), flush=True)


async def settle(pump_controller, timeout=5.0):
    """Wait for the pump's controller to drop its connections, so the
    firmware gets its Disconnection Complete before the bridge closes. The
    link delivers the phone's LL_TERMINATE_IND on a later loop turn than the
    phone's own disconnect completes on."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while pump_controller.le_connections and loop.time() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)   # let the event out through the TCP transport


async def main(args):
    link = PumpLink()
    transport, pump_controller = await open_pump_controller(link, args.bridge)
    phone = await make_phone(link)
    try:
        await run(phone, args)
    finally:
        await settle(pump_controller)
        await transport.close()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="A scripted phone for the emulated pump.",
                                 formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("mode", nargs="?", default="once", choices=["once", "periodic", "crash-loop"])
    ap.add_argument("--bridge", default=DEFAULT_BRIDGE)
    g = ap.add_argument_group("app behaviour (wall-clock seconds)")
    g.add_argument("--every", type=float, default=30.0, help="periodic: time between syncs")
    g.add_argument("--relaunch", type=float, default=3.0, help="crash-loop: time from a crash to the relaunch")
    g.add_argument("--hold", type=float, default=0.0,
                   help="crash-loop: how long a launch stays connected after the sync before crashing")
    g.add_argument("--crash-after", type=float, default=30.0,
                   help="crash-loop: crash this long after subscribing even if the sync isn't over")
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
