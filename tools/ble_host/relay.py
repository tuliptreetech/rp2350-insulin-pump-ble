"""Relay a real phone to the emulated pump, through the Mac's own Bluetooth.

The emulated pump's radio is on simulated air, which a real phone can't hear.
This relay sits on both sides:

    real phone ~ air ~ Mac's Bluetooth ─ relay.py ─ TCP ─ hci_bridge.py ─ emulated phone controller ~ pump
                       (CoreBluetooth peripheral)       (Bumble host, as phone.py)

Through CoreBluetooth it advertises as PicoPump with the pump's own service
(firmware/pump_service.gatt). When the phone first reads, writes or subscribes,
the relay connects to the emulated pump as the scripted phone does, and passes
on every read, write and subscription. The pump's answers, its ATT errors
(such as 0x80 for a bolus it won't deliver) and its notifications go back to
the phone.

    emerson run -p 9000 tools/hci_bridge.py --console      # terminal 1, on a started session
    tools/ble_host/run.sh relay                            # terminal 2

or both at once, on a session of their own: tools/ble_scenario.sh vulnerable relay

CoreBluetooth doesn't tell a peripheral when a phone connects or disconnects,
only when it subscribes or unsubscribes (which it also does on disconnecting).
So the pump connection opens on the phone's first request, and closes --idle
seconds after the phone's last request once it has no subscriptions left. If
the pump drops the link (it shut down, or the hardened build refused the
connection) the phone stays connected to the Mac; its next request connects to
the pump again and restores its subscriptions.

History notifications longer than the phone can take are split at record
boundaries, so every record arrives whatever ATT MTU the phone negotiated.

The terminal that runs it needs Bluetooth permission (System Settings >
Privacy & Security > Bluetooth); macOS asks the first time.
"""

import argparse
import asyncio
import logging
import struct
import time

from bumble.core import BT_LE_TRANSPORT
from bumble.hci import HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR

from phone import (BOLUS_ERRORS, DEFAULT_BRIDGE, IOS_ATT_MTU, PUMP_NAME, RECORD_BYTES, UUID_BASAL,
                   UUID_BOLUS, UUID_CONTROL, UUID_HISTORY, UUID_SERVICE, UUID_STATUS, PumpClient,
                   decode_status, find_pump, make_phone, open_bridge)

log = logging.getLogger("relay")

NAMES = {UUID_STATUS: "status", UUID_BASAL: "basal", UUID_BOLUS: "bolus",
         UUID_CONTROL: "history control", UUID_HISTORY: "history"}
UNLIKELY = 0x0E   # ATT "unlikely error": the pump couldn't be reached


class RelayError(Exception):
    """An ATT error code to answer the phone with."""

    def __init__(self, code):
        super().__init__(f"ATT error 0x{code:02x}")
        self.code = code


def say(msg):
    print(f"[relay] {time.strftime('%H:%M:%S')} {msg}", flush=True)


def describe_status(st):
    return (f"batt {st['battery_mv']} mV {st['battery_pct']}% left={st['seconds_left']}s"
            f" reservoir {st['reservoir_u']:.2f} U basal {st['basal_u_per_h']:.2f} U/h"
            f" alarms={','.join(st['alarms']) or 'none'}")


def describe_write(uuid, value):
    if uuid in (UUID_BASAL, UUID_BOLUS) and len(value) == 2:
        mu = struct.unpack("<H", value)[0]
        return f"basal {mu / 1000:.2f} U/h" if uuid == UUID_BASAL else f"bolus {mu / 1000:.2f} U"
    if uuid == UUID_CONTROL and len(value) == 5:
        op, n = struct.unpack("<BI", value)
        return {1: f"history from record {n}", 2: f"history ack below {n}"}.get(op, f"control {value.hex()}")
    return f"{NAMES.get(uuid, uuid)} {value.hex()}"


def fit(uuid, value, room):
    """`value` as notifications of at most `room` bytes. History records are
    split at record boundaries; anything else that doesn't fit is truncated."""
    if len(value) <= room:
        return [value]
    if uuid == UUID_HISTORY and value[0] == 0x00 and room >= 1 + RECORD_BYTES:
        step = (room - 1) // RECORD_BYTES * RECORD_BYTES
        body = value[1:]
        return [b"\x00" + body[i:i + step] for i in range(0, len(body), step)]
    log.warning("%s notification of %d bytes truncated to %d", NAMES.get(uuid), len(value), room)
    return [value[:room]]


class Relay:
    """The pump side: one connection to the emulated pump, opened on demand,
    and the phone's requests against it. `front` is the phone side; it has
    `notify(uuid, value)` (a coroutine) and `max_notify` (bytes)."""

    def __init__(self, args, emu):
        self.args = args
        self.emu = emu
        self.front = None
        self.conn = None
        self.client = None
        self.opening = None
        self.wanted = set()        # what the phone is subscribed to
        self.subscribed = {}       # uuid -> callback, on the current pump connection
        self.last_request = time.monotonic()
        self.notifications = asyncio.Queue()
        self.tasks = [asyncio.create_task(self._send_notifications()), asyncio.create_task(self._watch_idle())]

    async def _client(self):
        """The pump connection, opening it if need be."""
        self.last_request = time.monotonic()
        if self.client is not None:
            return self.client
        if self.opening is None or self.opening.done():
            self.opening = asyncio.create_task(self._open())
        try:
            return await asyncio.wait_for(asyncio.shield(self.opening), self.args.scan_timeout + self.args.timeout)
        except Exception as e:  # noqa: BLE001 - not reachable: an ATT error for the phone
            raise RelayError(UNLIKELY) from e

    async def _open(self):
        say("connecting to the emulated pump")
        try:
            addr = await find_pump(self.emu, self.args.scan_timeout)
            if addr is None:
                raise ConnectionError(f"the pump isn't advertising (scanned {self.args.scan_timeout:.0f}s)")
            conn = await self.emu.connect(addr, transport=BT_LE_TRANSPORT, timeout=self.args.timeout)
            conn.on("disconnection", lambda reason: self._on_pump_gone(conn, reason))
            client = PumpClient(conn)
            mtu = await asyncio.wait_for(client.peer.request_mtu(IOS_ATT_MTU), self.args.timeout)
            await asyncio.wait_for(client.discover(), self.args.timeout)
        except Exception as e:
            say(f"couldn't reach the pump: {e!r}")
            raise
        self.conn, self.client, self.subscribed = conn, client, {}
        say(f"connected to the emulated pump (ATT MTU {mtu})")
        for uuid in list(self.wanted):
            await self._subscribe(uuid)
        return client

    def _on_pump_gone(self, conn, reason):
        if conn is not self.conn:
            return
        self.conn = self.client = None
        self.subscribed = {}
        say(f"the pump dropped the link (reason 0x{reason:02x}); the phone's next request reconnects")

    async def _hang_up(self, why):
        conn, self.conn, self.client, self.subscribed = self.conn, None, None, {}
        if conn is not None:
            say(f"hanging up on the pump: {why}")
            try:
                await conn.disconnect(HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR)
            except Exception:  # noqa: BLE001 - already gone
                pass

    async def _watch_idle(self):
        while True:
            await asyncio.sleep(1)
            if self.conn is not None and not self.wanted \
                    and time.monotonic() - self.last_request > self.args.idle:
                await self._hang_up(f"no requests from the phone for {self.args.idle:.0f}s and no subscriptions")

    async def _step(self, aw):
        """A GATT step against the pump; its ATT errors become the phone's."""
        try:
            return await asyncio.wait_for(aw, self.args.timeout)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "error_code", None)
            if code is None:
                log.warning("pump step failed: %r", e)
            raise RelayError(UNLIKELY if code is None else code) from e

    async def read(self, uuid):
        client = await self._client()
        value = bytes(await self._step(client.chars[uuid].read_value()))
        if uuid == UUID_STATUS and len(value) >= 18:
            say(f"phone read status: {describe_status(decode_status(value))}")
        elif uuid == UUID_BASAL and len(value) == 2:
            say(f"phone read basal: {struct.unpack('<H', value)[0] / 1000:.2f} U/h")
        return value

    async def write(self, uuid, value):
        what = describe_write(uuid, value)
        try:
            client = await self._client()
            await self._step(client.chars[uuid].write_value(value, with_response=True))
        except RelayError as e:
            note = "the pump couldn't be reached" if e.code == UNLIKELY else \
                BOLUS_ERRORS.get(e.code, "") if uuid == UUID_BOLUS else ""
            say(f"phone wrote {what}: refused 0x{e.code:02x}{f' ({note})' if note else ''}")
            raise
        say(f"phone wrote {what}: ok")

    async def subscription(self, uuid, enabled):
        if enabled:
            self.wanted.add(uuid)
            say(f"phone subscribed to {NAMES[uuid]}"
                + (" (the pump starts a history sync)" if uuid == UUID_HISTORY else ""))
            if (await self._client()) is self.client:
                await self._subscribe(uuid)
        else:
            self.wanted.discard(uuid)
            self.last_request = time.monotonic()
            say(f"phone unsubscribed from {NAMES[uuid]}")
            if self.client is not None and uuid in self.subscribed:
                await self._step(self.client.chars[uuid].unsubscribe(self.subscribed.pop(uuid)))

    async def _subscribe(self, uuid):
        if uuid in self.subscribed or self.client is None:
            return

        def on_value(value, uuid=uuid):
            self.notifications.put_nowait((uuid, bytes(value)))
        self.subscribed[uuid] = on_value
        await self._step(self.client.chars[uuid].subscribe(on_value))

    async def _send_notifications(self):
        """The pump's notifications to the phone, in order."""
        records = 0
        while True:
            uuid, value = await self.notifications.get()
            if uuid == UUID_HISTORY:
                if value[0] == 0x00:
                    records += (len(value) - 1) // RECORD_BYTES
                elif value[0] == 0x01 and len(value) >= 9:
                    next_idx, sent = struct.unpack("<II", value[1:9])
                    say(f"history sync ended: {records} record(s) relayed, pump says {sent} sent, next {next_idx}")
                    records = 0
            elif uuid == UUID_STATUS and len(value) >= 18:
                log.info("status push: %s", describe_status(decode_status(value)))
            if uuid not in self.wanted or self.front is None:
                continue
            for chunk in fit(uuid, value, self.front.max_notify):
                try:
                    await self.front.notify(uuid, chunk)
                except Exception as e:  # noqa: BLE001 - the phone has gone
                    log.info("notification not sent: %r", e)
                    break


class MacPeripheral:
    """The phone side: the pump's service on the Mac's Bluetooth, through
    CoreBluetooth's peripheral manager. Its delegate runs on a dispatch queue
    of its own; everything it hears is handed to the asyncio loop, and every
    call back into CoreBluetooth goes through that queue."""

    def __init__(self, relay):
        import CoreBluetooth as cb
        import libdispatch
        import objc
        from Foundation import NSData, NSObject

        self.cb, self.dispatch, self.NSData = cb, libdispatch, NSData
        self.relay = relay
        self.loop = asyncio.get_running_loop()
        self.started = self.loop.create_future()
        self.ready_to_update = asyncio.Event()
        self.centrals = {}        # identifier -> maximum update length
        self.chars = {}           # uuid -> CBMutableCharacteristic
        self.by_cb_uuid = {}      # CBUUID string -> uuid
        self.last_read = {}       # uuid -> value, for reads at an offset
        outer = self

        class Delegate(NSObject):
            def peripheralManagerDidUpdateState_(self, pm):
                outer._post(outer._on_state, pm.state())

            def peripheralManager_didAddService_error_(self, pm, service, error):
                outer._post(outer._on_added, error)

            def peripheralManagerDidStartAdvertising_error_(self, pm, error):
                outer._post(outer._on_advertising, error)

            def peripheralManager_didReceiveReadRequest_(self, pm, request):
                outer._post(outer._on_read, request)

            def peripheralManager_didReceiveWriteRequests_(self, pm, requests):
                outer._post(outer._on_writes, list(requests))

            def peripheralManager_central_didSubscribeToCharacteristic_(self, pm, central, char):
                outer._post(outer._on_subscription, central, char, True)

            def peripheralManager_central_didUnsubscribeFromCharacteristic_(self, pm, central, char):
                outer._post(outer._on_subscription, central, char, False)

            def peripheralManagerIsReadyToUpdateSubscribers_(self, pm):
                outer._post(outer.ready_to_update.set)

        self.objc = objc
        self.queue = libdispatch.dispatch_queue_create(b"pump.relay", libdispatch.DISPATCH_QUEUE_SERIAL)
        self.delegate = Delegate.alloc().init()
        self.pm = cb.CBPeripheralManager.alloc().initWithDelegate_queue_(self.delegate, self.queue)
        relay.front = self

    @property
    def max_notify(self):
        return min(self.centrals.values(), default=20)

    def _post(self, fn, *args):
        self.loop.call_soon_threadsafe(fn, *args)

    def _on_queue(self, fn):
        def block():   # a dispatch block must return None, or PyObjC aborts the process
            fn()
        self.dispatch.dispatch_async(self.queue, block)

    def _fail_start(self, why):
        if not self.started.done():
            self.started.set_exception(RuntimeError(why))

    def _on_state(self, state):
        names = {0: "unknown", 1: "resetting", 2: "unsupported", 3: "unauthorized", 4: "powered off", 5: "powered on"}
        log.info("Bluetooth %s", names.get(state, state))
        if state == 5 and not self.chars:
            self._add_service()
        elif state in (2, 3, 4):
            self._fail_start(f"the Mac's Bluetooth is {names[state]}"
                             + (": allow this terminal under System Settings > Privacy & Security > Bluetooth"
                                if state == 3 else ""))

    def _add_service(self):
        cb = self.cb
        R, W, N = (cb.CBCharacteristicPropertyRead, cb.CBCharacteristicPropertyWrite,
                   cb.CBCharacteristicPropertyNotify)
        readable, writeable = cb.CBAttributePermissionsReadable, cb.CBAttributePermissionsWriteable
        spec = [(UUID_STATUS, R | N, readable), (UUID_BASAL, R | W, readable | writeable),
                (UUID_BOLUS, W, writeable), (UUID_CONTROL, W, writeable), (UUID_HISTORY, N, readable)]
        for uuid, props, perms in spec:
            cbuuid = cb.CBUUID.UUIDWithString_(str(uuid))
            self.chars[uuid] = cb.CBMutableCharacteristic.alloc().initWithType_properties_value_permissions_(
                cbuuid, props, None, perms)
            self.by_cb_uuid[str(cbuuid.UUIDString()).upper()] = uuid
        service = cb.CBMutableService.alloc().initWithType_primary_(cb.CBUUID.UUIDWithString_(str(UUID_SERVICE)), True)
        service.setCharacteristics_(list(self.chars.values()))
        self._on_queue(lambda: self.pm.addService_(service))

    def _on_added(self, error):
        if error is not None:
            self._fail_start(f"couldn't add the pump service: {error}")
            return
        cb = self.cb
        adv = {cb.CBAdvertisementDataLocalNameKey: PUMP_NAME,
               cb.CBAdvertisementDataServiceUUIDsKey: [cb.CBUUID.UUIDWithString_(str(UUID_SERVICE))]}
        self._on_queue(lambda: self.pm.startAdvertising_(adv))

    def _on_advertising(self, error):
        if error is not None:
            self._fail_start(f"couldn't advertise: {error}")
        elif not self.started.done():
            self.started.set_result(None)

    def _uuid(self, char):
        return self.by_cb_uuid.get(str(char.UUID().UUIDString()).upper())

    def _respond(self, request, code, value=None):
        def go():
            if value is not None:
                request.setValue_(self.NSData.dataWithBytes_length_(value, len(value)))
            self.pm.respondToRequest_withResult_(request, code)
        self._on_queue(go)

    def _on_read(self, request):
        uuid = self._uuid(request.characteristic())
        offset = request.offset()

        async def run():
            try:
                if offset == 0 or uuid not in self.last_read:
                    self.last_read[uuid] = await self.relay.read(uuid)
                value = self.last_read[uuid]
                if offset > len(value):
                    self._respond(request, self.cb.CBATTErrorInvalidOffset)
                else:
                    self._respond(request, self.cb.CBATTErrorSuccess, value[offset:])
            except RelayError as e:
                self._respond(request, e.code)
        asyncio.create_task(run())

    def _on_writes(self, requests):
        # CoreBluetooth answers a batch of writes with one response, to the first.
        async def run():
            code = self.cb.CBATTErrorSuccess
            for request in requests:
                uuid = self._uuid(request.characteristic())
                value = bytes(request.value() or b"")
                try:
                    await self.relay.write(uuid, value)
                except RelayError as e:
                    code = e.code
                    break
            self._respond(requests[0], code)
        asyncio.create_task(run())

    def _on_subscription(self, central, char, enabled):
        uuid = self._uuid(char)
        key = str(central.identifier())
        if enabled:
            self.centrals[key] = int(central.maximumUpdateValueLength())
            log.info("central %s takes notifications up to %d bytes", key, self.centrals[key])

        async def run():
            try:
                await self.relay.subscription(uuid, enabled)
            except RelayError as e:
                say(f"couldn't pass on the {NAMES[uuid]} subscription: {e}")
        asyncio.create_task(run())

    async def notify(self, uuid, value):
        """Send one notification to the subscribed phones, waiting for room in
        CoreBluetooth's queue when it's full."""
        data = self.NSData.dataWithBytes_length_(value, len(value))
        char = self.chars[uuid]
        while True:
            sent = self.loop.create_future()

            def go():
                ok = self.pm.updateValue_forCharacteristic_onSubscribedCentrals_(data, char, None)
                self._post(lambda: sent.done() or sent.set_result(bool(ok)))
            self.ready_to_update.clear()
            self._on_queue(go)
            if await sent:
                return
            await asyncio.wait_for(self.ready_to_update.wait(), self.relay.args.timeout)

    async def start(self):
        await asyncio.wait_for(self.started, 30)
        say(f"advertising as {PUMP_NAME} on the Mac's Bluetooth: connect your phone")

    def stop(self):
        def go():
            self.pm.stopAdvertising()
            self.pm.removeAllServices()
        self._on_queue(go)


async def main(args):
    bridge = await open_bridge(args.bridge)
    try:
        emu = await make_phone(bridge)
        say(f"attached to the emulated phone controller at {args.bridge}")
        relay = Relay(args, emu)
        mac = MacPeripheral(relay)
        await mac.start()
        try:
            await asyncio.get_running_loop().create_future()   # until Ctrl-C
        finally:
            mac.stop()
            await relay._hang_up("the relay is stopping")
            await asyncio.sleep(0.3)
    finally:
        await bridge.close()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Relay a real phone to the emulated pump through the Mac's Bluetooth.",
                                 formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--bridge", default=DEFAULT_BRIDGE, help="the HCI bridge to the emulated phone controller")
    ap.add_argument("--idle", type=float, default=10.0,
                    help="hang up on the pump this long after the phone's last request, once it has no subscriptions")
    ap.add_argument("--scan-timeout", type=float, default=10.0, help="how long to look for the pump per connection")
    ap.add_argument("--timeout", type=float, default=20.0, help="how long each step against the pump may take")
    ap.add_argument("-v", "--verbose", action="store_true", help="log status pushes and the phone's MTU")
    return ap.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass
