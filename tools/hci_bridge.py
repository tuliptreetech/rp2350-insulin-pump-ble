"""
Bridge the emulated CYW43439's `hci` broker to a TCP socket, so a Bluetooth
controller outside the emulator can answer the firmware's HCI.

The firmware's BTstack talks HCI to the CYW43439 over gSPI. The emulator's
radio model takes that traffic off the bus and puts it on the `hci` broker as
an H4 stream (a packet-type byte, then the packet), and whatever arrives on
the broker goes back to the stack the same way. Nothing in the image answers
it, so this script carries it out to a TCP port where a controller can:

    emerson run -p 9000 tools/hci_bridge.py        # this, in the container
    tools/ble_host/run.sh phone                    # Bumble, on the host

--console also prints the firmware's console, so one terminal shows both.
--view PORT serves a live page of every packet relayed, both directions,
decoded (tools/ble_view.py); publish that port too:

    emerson run -p 9000 -p 8078 tools/hci_bridge.py --view 8078

It uses only the standard library and the `emerson` module, so it runs in the
throwaway container `emerson run` starts without installing anything. Run it
from the project root (it must be inside the directory `emerson run` mounts).

One client at a time. Packets the firmware sends while no client is connected
are dropped; BTstack retries HCI_Reset until it gets an answer, so the stack
comes up whenever a controller connects. Both directions are framed into whole
H4 packets, so a client never sees half a packet even if the bridge joined the
stream in the middle of one.
"""

import argparse
import os
import select
import socket
import sys
import time

import emerson

BROKER = "hci"
CONSOLE = "tty0"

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
    from_fw = Framer("firmware->controller")
    from_ctl = Framer("controller->firmware")
    client = None
    dropped = 0
    counts = {"to_ctl": 0, "to_fw": 0}
    last_report = time.monotonic()

    try:
        while True:
            # Firmware -> controller. A short read timeout is the loop's pace.
            data = sub.read(timeout=0.005)
            if data:
                for pkt in from_fw.feed(data):
                    if tap:
                        tap.record("out", pkt, dropped=client is None)
                    if client is None:
                        dropped += 1
                        continue
                    if verbose:
                        log(describe("fw->ctl", pkt))
                    try:
                        client.sendall(pkt)
                        counts["to_ctl"] += 1
                    except OSError as e:
                        log(f"controller went away ({e})")
                        if tap:
                            tap.controller_attached(False)
                        client.close()
                        client = None
                        from_ctl.reset()

            # Accept a controller, or read from the one we have.
            rlist = [client] if client else [lsock]
            ready, _, _ = select.select(rlist, [], [], 0.005)
            if lsock in ready:
                client, addr = lsock.accept()
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                from_fw.reset()     # start the controller on a packet boundary
                from_ctl.reset()
                log(f"controller connected from {addr[0]}:{addr[1]}"
                    f" ({dropped} firmware packet(s) dropped while none was)")
                dropped = 0
                if tap:
                    tap.controller_attached(True)
            elif client in ready:
                try:
                    data = client.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    log("controller disconnected")
                    if tap:
                        tap.controller_attached(False)
                    client.close()
                    client = None
                    from_ctl.reset()
                    continue
                for pkt in from_ctl.feed(data):
                    if verbose:
                        log(describe("ctl->fw", pkt))
                    machine.send_to_broker(BROKER, pkt)
                    if tap:
                        tap.record("in", pkt)
                    counts["to_fw"] += 1

            if tty:
                for line in console_lines(tty, tty_state):
                    print(line, flush=True)

            now = time.monotonic()
            if not console and now - last_report >= 10:
                last_report = now
                log(f"{counts['to_ctl']} packet(s) to the controller, {counts['to_fw']} to the firmware"
                    + ("" if client else f"; no controller ({dropped} dropped)"))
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


if __name__ == "__main__":
    main()
