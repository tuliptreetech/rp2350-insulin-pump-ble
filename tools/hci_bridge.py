"""
Bridge the emulated phone's HCI (the CYW43439 model's `ble_central` broker)
to a TCP socket, so a host stack outside the emulator can play the phone.

The CYW43439 model has the pump's Bluetooth controller inside it, as the chip
has: the firmware's BTstack brings it up at boot and the pump advertises with
nothing attached. On the same simulated air sits a second controller, a
phone's, with no host. Its HCI is the `ble_central` broker, as an H4 stream (a
packet-type byte, then the packet). This script carries that stream out to a
TCP port, where a host stack (Bumble, in tools/ble_host/phone.py) attaches and
drives the phone's controller: scans, connects to the pump, talks GATT.

    emerson run -p 9000 tools/hci_bridge.py        # this, in the container
    tools/ble_host/run.sh phone                    # Bumble, on the host

--console also prints the firmware's console, so one terminal shows both.
--view PORT serves a live page of every packet relayed, both directions,
decoded (tools/ble_view.py), with the pump's radio state, which it asks the
radio model for twice a second; publish that port too:

    emerson run -p 9000 -p 8078 tools/hci_bridge.py --view 8078

It uses only the standard library and the `emerson` module, so it runs in the
throwaway container `emerson run` starts without installing anything. Run it
from the project root (it must be inside the directory `emerson run` mounts).

One phone at a time. It may come and go: each attaches with an HCI_Reset of
the phone's controller. Packets the controller sends while no phone is
attached are dropped. Both directions are framed into whole H4 packets, so a
host never sees half a packet even if the bridge joined the stream in the
middle of one.
"""

import argparse
import os
import select
import socket
import sys
import time

import emerson

BROKER = "ble_central"
CONSOLE = "tty0"
RADIO = "/board/cyw43439"
RADIO_POLL_S = 0.5   # how often --view asks the radio model what the pump's radio is doing
RADIO_RETRY_S = 2.0  # and, after a failure, how long until it asks again

H4_NAMES = {0x01: "CMD", 0x02: "ACL", 0x03: "SCO", 0x04: "EVT", 0x05: "ISO"}


def h4_length(buf):
    """Total length of the H4 packet at the start of `buf`, None if its header
    isn't all there yet, or -1 if the first byte isn't an H4 packet type."""
    kind = buf[0]
    if kind in (0x01, 0x03):              # command, SCO: 3-byte header, u8 length
        return 4 + buf[3] if len(buf) >= 4 else None
    if kind == 0x04:                      # event: 2-byte header, u8 length
        return 3 + buf[2] if len(buf) >= 3 else None
    if kind in (0x02, 0x05):              # ACL, ISO: 4-byte header, u16 length
        if len(buf) < 5:
            return None
        n = buf[3] | (buf[4] << 8)
        return 5 + (n & 0x3FFF if kind == 0x05 else n)
    return -1


class Framer:
    """Cuts a byte stream into whole H4 packets, skipping bytes that can't
    start one until it finds a packet boundary."""

    def __init__(self, label):
        self.label = label
        self.buf = bytearray()
        self.skipped = 0

    def feed(self, data):
        self.buf += data
        packets = []
        while self.buf:
            n = h4_length(self.buf)
            if n == -1:
                del self.buf[0]
                self.skipped += 1
                continue
            if n is None or len(self.buf) < n:
                break
            packets.append(bytes(self.buf[:n]))
            del self.buf[:n]
        if self.skipped:
            log(f"{self.label}: skipped {self.skipped} byte(s) to find a packet boundary")
            self.skipped = 0
        return packets

    def reset(self):
        self.buf.clear()


def log(msg):
    print(f"[hci_bridge] {msg}", flush=True)


def describe(direction, pkt):
    kind = H4_NAMES.get(pkt[0], f"{pkt[0]:02x}")
    if pkt[0] == 0x01:
        op = pkt[1] | (pkt[2] << 8)
        detail = f"opcode 0x{op:04x} (OGF 0x{op >> 10:02x} OCF 0x{op & 0x3FF:03x})"
    elif pkt[0] == 0x04:
        detail = f"event 0x{pkt[1]:02x}"
        if pkt[1] == 0x0E and len(pkt) >= 6:      # Command Complete
            detail += f" for 0x{pkt[4] | (pkt[5] << 8):04x}"
        elif pkt[1] == 0x3E and len(pkt) >= 4:    # LE Meta
            detail += f" sub 0x{pkt[3]:02x}"
    else:
        detail = ""
    return f"{direction} {kind} {len(pkt):4d} B {detail}  {pkt[:16].hex(' ')}{' ...' if len(pkt) > 16 else ''}"


def console_lines(sub, state):
    """Whole lines the firmware's console has printed since the last call."""
    data = sub.read(timeout=0.001)
    if not data:
        return []
    state["buf"] += data.decode("utf-8", "replace").replace("\r", "")
    *lines, state["buf"] = state["buf"].split("\n")
    return [l for l in lines if l.strip()]


def serve(machine, port, verbose, console, view=None):
    host = os.environ.get("EMERSON_BIND_HOST", "0.0.0.0")
    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lsock.bind((host, port))
    lsock.listen(1)
    lsock.setblocking(False)
    log(f"listening on {host}:{port}, relaying broker '{BROKER}'")
    tap = None
    if view:
        import ble_view   # next to this script; only needed for --view
        tap = ble_view.Tap()
        ble_view.serve(tap, view, host)
        log(f"traffic view on http://localhost:{view}")

    sub = machine.subscribe_broker(BROKER)
    tty = machine.subscribe_broker(CONSOLE) if console else None
    tty_state = {"buf": ""}
    radio = machine.get_device(RADIO) if tap else None
    next_radio = 0.0
    from_ctl = Framer("controller->phone")
    from_host = Framer("phone->controller")
    client = None
    dropped = 0
    counts = {"to_host": 0, "to_ctl": 0}
    last_report = time.monotonic()

    try:
        while True:
            # The phone's controller -> its host. A short read timeout is the loop's pace.
            data = sub.read(timeout=0.005)
            if data:
                for pkt in from_ctl.feed(data):
                    if tap:
                        tap.record("out", pkt, dropped=client is None)
                    if client is None:
                        dropped += 1
                        continue
                    if verbose:
                        log(describe("ctl->phone", pkt))
                    try:
                        client.sendall(pkt)
                        counts["to_host"] += 1
                    except OSError as e:
                        log(f"phone went away ({e})")
                        if tap:
                            tap.phone_attached(False)
                        client.close()
                        client = None
                        from_host.reset()

            # Accept a phone, or read from the one we have.
            rlist = [client] if client else [lsock]
            ready, _, _ = select.select(rlist, [], [], 0.005)
            if lsock in ready:
                client, addr = lsock.accept()
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                from_ctl.reset()     # start the phone on a packet boundary
                from_host.reset()
                log(f"phone connected from {addr[0]}:{addr[1]}"
                    f" ({dropped} controller packet(s) dropped while none was)")
                dropped = 0
                if tap:
                    tap.phone_attached(True)
            elif client in ready:
                try:
                    data = client.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    log("phone disconnected")
                    if tap:
                        tap.phone_attached(False)
                    client.close()
                    client = None
                    from_host.reset()
                    continue
                for pkt in from_host.feed(data):
                    if verbose:
                        log(describe("phone->ctl", pkt))
                    machine.send_to_broker(BROKER, pkt)
                    if tap:
                        tap.record("in", pkt)
                    counts["to_ctl"] += 1

            # The radio's state is also the view's evidence that the session still answers: the
            # page warns when these reads stop succeeding (tools/feed_watch.py).
            if radio is not None and time.monotonic() >= next_radio:
                next_radio = time.monotonic() + RADIO_POLL_S
                try:
                    tap.radio_status(str(radio.invoke_action("get_radio_power")))
                    tap.session_state = str(machine.state)
                    if tap.feed.failures:
                        log("reading the radio's state again")
                    tap.feed.ok()
                except Exception as e:  # noqa: BLE001 - the view does without it, and says so
                    if not tap.feed.failures:
                        log(f"can't read the radio's state ({e}); retrying every {RADIO_RETRY_S:g} s")
                    tap.feed.failed(e)
                    next_radio = time.monotonic() + RADIO_RETRY_S

            if tty:
                for line in console_lines(tty, tty_state):
                    print(line, flush=True)

            now = time.monotonic()
            if not console and now - last_report >= 10:
                last_report = now
                log(f"{counts['to_ctl']} packet(s) to the phone's controller, {counts['to_host']} to the phone"
                    + ("" if client else f"; no phone ({dropped} dropped)"))
    finally:
        sub.close()
        if tty:
            tty.close()
        if client:
            client.close()
        lsock.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=9000,
                    help="TCP port to listen on inside the container (publish it with -p)")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every packet")
    ap.add_argument("--console", action="store_true",
                    help=f"also print the firmware's console ({CONSOLE}), instead of packet counts")
    ap.add_argument("--view", type=int, metavar="PORT",
                    help="also serve a live page of the traffic on this port (publish it with -p too)")
    args = ap.parse_args()

    with emerson.attach_session() as machine:
        if BROKER not in machine.list_brokers():
            sys.exit(f"this session has no '{BROKER}' broker")
        try:
            serve(machine, args.port, args.verbose, args.console, args.view)
        except KeyboardInterrupt:
            pass
        except EOFError as e:   # the broker subscription closed under us: the session stopped
            log(f"the session went away ({e}). Start a new one, then the bridge again.")
            sys.exit(1)


if __name__ == "__main__":
    main()
