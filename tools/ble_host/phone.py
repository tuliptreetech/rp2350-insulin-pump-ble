"""A scripted phone for the emulated pump.

Runs the pump's controller (on the emulator's HCI bridge) and a second
controller for the phone on the same Bumble LocalLink, then plays the phone's
side of the pump service:

    tools/ble_host/run.sh phone            # one well-behaved session, then exit

A session: scan for PicoPump, connect, read the status characteristic,
subscribe to history (which starts a sync), collect records until the end
marker, acknowledge them, read status again, disconnect.
"""

import argparse
import asyncio
import logging
import struct

from bumble.controller import Controller
from bumble.core import BT_LE_TRANSPORT, UUID, AdvertisingData
from bumble.device import Device, Peer
from bumble.hci import Address
from bumble.host import Host
from bumble.transport.common import AsyncPipeSink

from link import DEFAULT_BRIDGE, PumpLink, open_pump_controller

log = logging.getLogger("phone")

PUMP_NAME = "PicoPump"
PHONE_ADDRESS = "C0:11:22:33:44:55"


def pump_uuid(n):
    return UUID(f"7d1f{n:04x}-5a2c-4e6b-9c3e-2b8a41c0de00")


UUID_SERVICE = pump_uuid(0x0001)
UUID_STATUS = pump_uuid(0x0002)
UUID_BASAL = pump_uuid(0x0003)
UUID_BOLUS = pump_uuid(0x0004)
UUID_CONTROL = pump_uuid(0x0005)
UUID_HISTORY = pump_uuid(0x0006)

RECORD_BYTES = 12


def decode_status(b):
    """The 18-byte status blob (firmware/ble.c, status_blob)."""
    mv, pct, flags, res_mu, alarms, basal, next_idx, left = struct.unpack("<HBBIHHIH", b[:18])
    return {
        "battery_mv": mv, "battery_pct": pct, "flags": flags, "reservoir_u": res_mu / 1000,
        "alarms": alarms, "basal_u_per_h": basal / 1000, "next_record": next_idx, "seconds_left": left,
    }


async def make_phone(link):
    controller = Controller("phone", link=link, public_address=PHONE_ADDRESS)
    host = Host(controller, AsyncPipeSink(controller))
    device = Device(name="phone", address=Address(PHONE_ADDRESS), host=host)
    await device.power_on()
    return device


async def find_pump(device, timeout):
    found = asyncio.get_running_loop().create_future()

    def on_adv(adv):
        name = adv.data.get(AdvertisingData.COMPLETE_LOCAL_NAME)
        if name == PUMP_NAME and not found.done():
            found.set_result(adv.address)

    device.on("advertisement", on_adv)
    await device.start_scanning(filter_duplicates=True)
    try:
        return await asyncio.wait_for(found, timeout)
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
        self.sync_done = None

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
        elif value[0] == 0x01 and self.sync_done and not self.sync_done.done():
            next_idx, sent = struct.unpack("<II", value[1:9])
            self.sync_done.set_result((next_idx, sent))

    async def sync_history(self, timeout):
        """Subscribe to history (which starts a sync) and wait for the end marker.
        Returns (next index, records the pump says it sent)."""
        self.sync_done = asyncio.get_running_loop().create_future()
        await self.chars[UUID_HISTORY].subscribe(self._on_history)
        return await asyncio.wait_for(self.sync_done, timeout)

    async def ack(self, next_idx):
        await self.chars[UUID_CONTROL].write_value(struct.pack("<BI", 0x02, next_idx), with_response=True)


async def one_session(phone, args):
    log.info("scanning for %s", PUMP_NAME)
    addr = await find_pump(phone, args.scan_timeout)
    log.info("found %s at %s; connecting", PUMP_NAME, addr)
    connection = await phone.connect(addr, transport=BT_LE_TRANSPORT, timeout=args.timeout)
    log.info("connected, handle 0x%04x, interval %.2f ms", connection.handle,
             connection.parameters.connection_interval)
    try:
        client = PumpClient(connection)
        await client.discover()
        log.info("status: %s", await client.status())
        next_idx, sent = await client.sync_history(args.timeout)
        log.info("history sync: %d record(s) received, pump says it sent %d, next index %d",
                 len(client.records), sent, next_idx)
        await client.ack(next_idx)
        log.info("acknowledged up to %d", next_idx)
        log.info("status: %s", await client.status())
    finally:
        await connection.disconnect()
        log.info("disconnected")


async def settle(pump_controller, timeout=5.0):
    """Wait for the pump's controller to drop its connections, so the
    firmware gets its Disconnection Complete before the bridge closes. The
    link delivers the phone's LL_TERMINATE_IND on a later loop turn than the
    phone's own disconnect completes on."""
    deadline = asyncio.get_running_loop().time() + timeout
    while pump_controller.le_connections and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)   # let the event out through the TCP transport


async def main(args):
    link = PumpLink()
    transport, pump_controller = await open_pump_controller(link, args.bridge)
    phone = await make_phone(link)
    try:
        await one_session(phone, args)
    finally:
        await settle(pump_controller)
        await transport.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="A scripted phone for the emulated pump.")
    ap.add_argument("--bridge", default=DEFAULT_BRIDGE)
    ap.add_argument("--scan-timeout", type=float, default=60.0,
                    help="seconds to wait for the pump's advertising (wall clock)")
    ap.add_argument("--timeout", type=float, default=60.0,
                    help="seconds to wait for each GATT step (wall clock)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(main(args))
