"""
A live view of the Bluetooth traffic tools/hci_bridge.py relays, in the browser.

    emerson run -p 9000 -p 8078 tools/hci_bridge.py --view 8078   # then open http://localhost:8078

The bridge relays the phone's HCI: the emulated CYW43439 carries the pump's
own controller and, on the same simulated air, a second controller for a
phone, whose HCI is the `ble_central` broker. The phone's host stack (Bumble,
tools/ble_host/phone.py) attaches through the bridge. The bridge hands every
whole H4 packet to a Tap, in both directions: "out" is what the phone's
controller sent its host (off the broker: events, and the pump's data as it
arrives), "in" is what the phone's host sent (onto the broker: commands, and
data for the pump). So ACL "out" is from the pump and ACL "in" is to it.

The Tap decodes the packets into one-line summaries (HCI commands and events,
L2CAP signaling, ATT, and the pump service's own status and history payloads),
keeps track of the pump's advertising as the phone hears it and of each
connection, and serves both as JSON to tools/ble_view.html.

The pump's own radio isn't on the bridge, so the bridge also asks the radio
model for its state twice a second (`get_radio_power` on /board/cyw43439) and
hands the answer to the Tap: advertising, connected, or idle, and the current
it draws. That is the one thing the view takes from the emulator rather than
from the relayed packets. Without it, advertising shows only while the phone
scans and hears the pump.

Times are wall-clock seconds since the
bridge started, which run close to the firmware's own clock (the emulator
runs this image at about real time) but not in step with it. For the battery and the radio's current
draw, open the battery view (.emerson/views/battery.html) in Franklin alongside.

Stdlib only, like the bridge, so it runs in the container `emerson run` starts.
"""

import collections
import glob
import json
import os
import re
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from feed_watch import Feed, send_js

KEEP = 20000     # packets kept for the page
HEX_BYTES = 48   # bytes of each packet shown as hex

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "ble_view.html")
GATT_HEADERS = os.path.join(HERE, "..", "build", "generated", "*pump_service_gatt_header", "pump_service.h")

# The characteristics of firmware/pump_service.gatt, by UUID suffix.
PUMP_CHARS = {"0002": "status", "0003": "basal", "0004": "bolus",
              "0005": "history control", "0006": "history data"}
STATUS_BYTES = 18
RECORD_BYTES = 12

COMMANDS = {
    0x0401: "Inquiry", 0x0406: "Disconnect", 0x041D: "Read Remote Version Information",
    0x0C01: "Set Event Mask", 0x0C03: "Reset", 0x0C13: "Write Local Name",
    0x0C31: "Set Controller To Host Flow Control", 0x0C33: "Host Buffer Size",
    0x0C35: "Host Number Of Completed Packets", 0x0C63: "Set Event Mask Page 2",
    0x0C6D: "Write LE Host Support",
    0x1001: "Read Local Version Information", 0x1002: "Read Local Supported Commands",
    0x1003: "Read Local Supported Features", 0x1005: "Read Buffer Size", 0x1009: "Read BD_ADDR",
    0x1405: "Read RSSI",
    0x2001: "LE Set Event Mask", 0x2002: "LE Read Buffer Size", 0x2003: "LE Read Local Supported Features",
    0x2005: "LE Set Random Address", 0x2006: "LE Set Advertising Parameters",
    0x2007: "LE Read Advertising Channel Tx Power", 0x2008: "LE Set Advertising Data",
    0x2009: "LE Set Scan Response Data", 0x200A: "LE Set Advertising Enable",
    0x200B: "LE Set Scan Parameters", 0x200C: "LE Set Scan Enable", 0x200D: "LE Create Connection",
    0x200E: "LE Create Connection Cancel", 0x200F: "LE Read Filter Accept List Size",
    0x2010: "LE Clear Filter Accept List", 0x2013: "LE Connection Update",
    0x2016: "LE Read Remote Features", 0x2018: "LE Rand", 0x2020: "LE Remote Connection Parameter Request Reply",
    0x2022: "LE Set Data Length", 0x2024: "LE Write Suggested Default Data Length",
    0x2027: "LE Add Device To Resolving List", 0x2029: "LE Clear Resolving List",
    0x202A: "LE Read Resolving List Size", 0x202D: "LE Set Address Resolution Enable",
    0x202F: "LE Read Maximum Data Length", 0x2030: "LE Read PHY", 0x2031: "LE Set Default PHY",
    0x2041: "LE Set Extended Scan Parameters", 0x2042: "LE Set Extended Scan Enable",
    0x2043: "LE Extended Create Connection", 0x2060: "LE Read Buffer Size v2",
}

EVENTS = {
    0x05: "Disconnection Complete", 0x08: "Encryption Change", 0x0C: "Read Remote Version Complete",
    0x0E: "Command Complete", 0x0F: "Command Status", 0x10: "Hardware Error",
    0x13: "Number Of Completed Packets", 0x1A: "Data Buffer Overflow", 0x3E: "LE Meta",
}

LE_SUBEVENTS = {
    0x01: "LE Connection Complete", 0x02: "LE Advertising Report", 0x03: "LE Connection Update Complete",
    0x04: "LE Read Remote Features Complete", 0x06: "LE Remote Connection Parameter Request",
    0x07: "LE Data Length Change", 0x0A: "LE Enhanced Connection Complete", 0x0C: "LE PHY Update Complete",
    0x0D: "LE Extended Advertising Report", 0x29: "LE Enhanced Connection Complete",
}

REASONS = {
    0x05: "authentication failure", 0x08: "supervision timeout", 0x13: "remote user terminated",
    0x14: "remote low resources", 0x15: "remote power off", 0x16: "terminated by local host",
    0x1A: "unsupported remote feature", 0x22: "LL response timeout", 0x3B: "unacceptable parameters",
    0x3D: "MIC failure", 0x3E: "failed to establish",
}

ATT_OPS = {
    0x01: "Error Response", 0x02: "Exchange MTU Request", 0x03: "Exchange MTU Response",
    0x04: "Find Information Request", 0x05: "Find Information Response",
    0x06: "Find By Type Value Request", 0x07: "Find By Type Value Response",
    0x08: "Read By Type Request", 0x09: "Read By Type Response", 0x0A: "Read Request", 0x0B: "Read Response",
    0x0C: "Read Blob Request", 0x0D: "Read Blob Response",
    0x10: "Read By Group Type Request", 0x11: "Read By Group Type Response",
    0x12: "Write Request", 0x13: "Write Response", 0x1B: "Notification", 0x1D: "Indication",
    0x1E: "Confirmation", 0x52: "Write Command",
}

ATT_ERRORS = {0x01: "invalid handle", 0x02: "read not permitted", 0x03: "write not permitted",
              0x06: "request not supported", 0x0A: "attribute not found", 0x0E: "unlikely error"}

UUID16 = {0x2800: "primary service", 0x2801: "secondary service", 0x2802: "include",
          0x2803: "characteristic", 0x2902: "CCCD", 0x2A00: "device name", 0x2B2A: "database hash"}

ALARM_NAMES = [
    "OCCLUSION", "PRESSURE_SENSOR_FAULT", "FLOW_SENSOR_LOST", "FLOW_CRC", "AIR_IN_LINE",
    "HIGH_FLOW", "DRIVER_FAULT", "UNDER_DELIVERY", "LOW_BATTERY", "BATTERY_CUTOFF",
    "LOW_RESERVOIR", "EMPTY_RESERVOIR", "EXCESSIVE_CONNECTIONS",
]


def load_handle_names():
    """ATT handle -> name, from the GATT header the build generates (both builds share one
    database). Empty if the project hasn't been built; handles then show as numbers."""
    names = {}
    for path in sorted(glob.glob(GATT_HEADERS)):
        for line in open(path):
            m = re.match(r"#define ATT_CHARACTERISTIC_(\w+?)_01_(VALUE|CLIENT_CONFIGURATION)_HANDLE (0x[0-9a-fA-F]+)", line)
            if not m:
                continue
            key, kind, handle = m.groups()
            u = re.match(r"7d1f(\w{4})_", key)
            name = PUMP_CHARS.get(u.group(1), key) if u else key.lower().replace("_", " ")
            names[int(handle, 16)] = name if kind == "VALUE" else f"{name} CCCD"
        break
    return names


def addr(b):
    return ":".join(f"{x:02X}" for x in reversed(b))


def ms(units_1250us):
    return units_1250us * 1.25


def status_blob(b):
    mv, pct, _flags, res_mu, alarms, basal, nxt, left = struct.unpack("<HBBIHHIH", b[:STATUS_BYTES])
    on = [n for i, n in enumerate(ALARM_NAMES) if alarms >> i & 1]
    return (f"{mv / 1000:.3f} V {pct}% · {left} s left · reservoir {res_mu / 1000:.1f} U"
            f" · next record {nxt}" + (f" · {','.join(on)}" if on else ""))


class Tap:
    """Every packet the bridge relays, decoded, and the connections they make up."""

    def __init__(self):
        self.lock = threading.Lock()
        self.t0 = time.monotonic()
        self.names = load_handle_names()
        self.packets = collections.deque(maxlen=KEEP)
        self.seq = 0
        self.conns = []           # every connection, oldest first
        self.open = {}            # HCI handle -> its entry in conns
        self.adv = False          # the phone hears the pump advertising
        self.adv_spans = []       # [start, end or None]
        self.adv_last = None      # when the phone last heard it
        self.adv_names = {}       # advertiser address -> the name it advertised
        self.radio = None         # the pump's radio as the model reports it: state, uA, intervals
        self.radio_spans = []     # [state, start, end or None]
        self.phone = False        # a phone's host attached to the bridge
        self.feed = Feed("the emulator session")   # the bridge's reads of the radio model
        self.session_state = None # the session's run state, as the bridge last read it
        self.marks = []           # (t, text): the phone's host detaching
        self.totals = {"out": [0, 0], "in": [0, 0]}   # packets, bytes
        self.frags = {}           # (direction, handle) -> bytearray of an L2CAP PDU being reassembled
        self.pending_read = {}    # HCI handle -> ATT handle of the last Read Request
        self.last_cmd = {}        # opcode -> parameters, to finish a Command Complete's summary

    def now(self):
        return round(time.monotonic() - self.t0, 4)

    # -- what the bridge calls ------------------------------------------------

    def phone_attached(self, attached):
        with self.lock:
            self.phone = attached
            if not attached:
                self.marks.append((self.now(), "phone detached"))
                self._close_all("phone detached")
                self._set_adv(False)

    RADIO = re.compile(r"state ([\w-]+); draws ([\d.]+) uA.*?advertising interval ([\d.]+) ms;"
                       r" connections: (none|.*?);")

    def radio_status(self, text):
        """The radio model's get_radio_power answer: the pump's radio state."""
        m = self.RADIO.search(text)
        if not m:
            return
        state, ua, adv_ms, conns = m.groups()
        every = [float(x) for x in re.findall(r"every ([\d.]+) ms", conns)]
        with self.lock:
            t = self.now()
            self.radio = {"state": state, "ua": float(ua), "adv_ms": float(adv_ms), "conn_ms": every}
            if not self.radio_spans or self.radio_spans[-1][0] != state:
                if self.radio_spans:
                    self.radio_spans[-1][2] = t
                self.radio_spans.append([state, t, None])

    def record(self, direction, pkt, dropped=False):
        with self.lock:
            t = self.now()
            self.totals[direction][0] += 1
            self.totals[direction][1] += len(pkt)
            try:
                kind, summary, cat, conn = self._decode(direction, pkt, t)
            except Exception as e:  # a malformed packet shouldn't take the bridge down
                kind, summary, cat, conn = "?", f"undecodable ({e})", "err", None
            if dropped:
                summary += "  (no phone attached: dropped)"
            if conn is not None:
                conn["pkts"][direction] += 1
                conn["bytes"][direction] += len(pkt)
            self.seq += 1
            self.packets.append({
                "n": self.seq, "t": t, "d": direction, "k": kind, "len": len(pkt), "s": summary,
                "c": cat, "conn": conn["id"] if conn else None,
                "hex": pkt[:HEX_BYTES].hex(" ") + (" …" if len(pkt) > HEX_BYTES else ""),
            })

    # -- state ------------------------------------------------------------------

    def _set_adv(self, on, t=None):
        if on == self.adv:
            return
        self.adv = on
        if on:
            self.adv_spans.append([self.now() if t is None else t, None])
        elif self.adv_spans:
            self.adv_spans[-1][1] = self.now() if t is None else t

    # The pump advertises every 500 ms of pump time, about 0.85 s wall-clock.
    # Unheard for longer than this, it has stopped (or the phone stopped
    # scanning): the span ends where it was last heard.
    ADV_GAP = 2.5

    def _heard_adv(self, t):
        if self.adv and self.adv_last is not None and t - self.adv_last > self.ADV_GAP:
            self._set_adv(False, self.adv_last)
        self._set_adv(True, t)
        self.adv_last = t

    def _expire_adv(self):
        if self.adv and self.adv_last is not None and self.now() - self.adv_last > self.ADV_GAP:
            self._set_adv(False, self.adv_last)

    def _close_all(self, why):
        for c in self.open.values():
            c["end"], c["ended"] = self.now(), why
        self.open.clear()
        self.frags.clear()

    # -- decoding -------------------------------------------------------------

    def _decode(self, d, p, t):
        kind = {1: "CMD", 2: "ACL", 4: "EVT"}.get(p[0], f"H4 {p[0]:02x}")
        if p[0] == 0x01:
            return (kind,) + self._command(p)
        if p[0] == 0x04:
            return (kind,) + self._event(p, t)
        if p[0] == 0x02:
            return (kind,) + self._acl(d, p)
        return kind, f"{len(p)} bytes", "hci", None

    def _command(self, p):
        op = p[1] | p[2] << 8
        a = p[4:]
        name = COMMANDS.get(op, f"command OGF 0x{op >> 10:02x} OCF 0x{op & 0x3FF:03x}")
        self.last_cmd[op] = a
        if op == 0x0C03:
            self._close_all("the phone reset its controller")
            self._set_adv(False)
            return name, "boot", None
        if op == 0x0C35:
            return name, "noise", None
        if op in (0x200C, 0x2042):
            if not (a and a[0]):
                self._set_adv(False, self.adv_last)
            return f"{name}: the phone {'scans' if a and a[0] else 'stops scanning'}", "adv", None
        if op in (0x200D, 0x2043):
            return f"{name}: the phone connects to the pump", "link", None
        if op == 0x2006 and len(a) >= 4:
            lo, hi = struct.unpack_from("<HH", a)
            span = f"{lo * 0.625:g}" if lo == hi else f"{lo * 0.625:g}–{hi * 0.625:g}"
            return f"{name}: every {span} ms", "adv", None
        if op == 0x2008 and a:
            n = a[0]
            m = re.search(rb"\x09([\x20-\x7e]+)", bytes(a[1:1 + n]))
            return f"{name}: {n} bytes" + (f", name '{m.group(1).decode()}'" if m else ""), "adv", None
        if op == 0x0406 and len(a) >= 3:
            h = (a[0] | a[1] << 8) & 0xFFF
            c = self.open.get(h)
            if c:
                c["phone_dropped"] = True
            return f"{name}: the phone hangs up connection #{c['id'] if c else '?'}", "link", c
        if op == 0x2013 and len(a) >= 10:
            h, lo, hi, lat, to = struct.unpack_from("<HHHHH", a)
            c = self.open.get(h & 0xFFF)
            return (f"{name}: the phone moves to {ms(lo):g}–{ms(hi):g} ms, latency {lat},"
                    f" timeout {to * 10} ms", "link", c)
        return name, "boot", None

    def _event(self, p, t):
        code, a = p[1], p[3:]
        name = EVENTS.get(code, f"event 0x{code:02x}")
        if code == 0x0E and len(a) >= 4:
            op = a[1] | a[2] << 8
            st = a[3]
            what = COMMANDS.get(op, f"0x{op:04x}") if op else "no command"
            cat = "noise"
            if op in (0x200C, 0x2042) and st == 0:
                cat = "adv"
            return f"✓ {what}" + ("" if st == 0 else f" failed (0x{st:02x})"), \
                ("err" if st else cat), None
        if code == 0x0F and len(a) >= 4:
            op = a[2] | a[3] << 8
            st = a[0]
            return f"… {COMMANDS.get(op, f'0x{op:04x}')}: " + ("pending" if st == 0 else f"failed (0x{st:02x})"), \
                ("err" if st else "noise"), None
        if code == 0x13:
            n = a[0] if a else 0
            done = sum(struct.unpack_from("<H", a, 1 + n * 2 + i * 2)[0] for i in range(n)) if n else 0
            return f"{name}: {done} sent", "noise", None
        if code == 0x05 and len(a) >= 4:
            h = (a[1] | a[2] << 8) & 0xFFF
            c = self.open.pop(h, None)
            # The phone hangs up with "remote user terminated" too, so the reason code
            # alone doesn't say which side did: a Disconnect command from the phone does.
            # Otherwise "remote" is the pump.
            if c and c.pop("phone_dropped", False):
                why = "the phone closed it"
            else:
                why = {0x13: "the pump closed it", 0x16: "the phone closed it"}.get(
                    a[3], REASONS.get(a[3], f"reason 0x{a[3]:02x}"))
            if c:
                c["end"], c["ended"] = t, why
                return f"Disconnected #{c['id']} after {t - c['start']:.2f} s: {why}", "link", c
            return f"Disconnected handle 0x{h:03x}: {why}", "link", None
        if code == 0x3E and a:
            return self._le_meta(a, t)
        return name, "hci", None

    def _le_meta(self, a, t):
        sub = a[0]
        name = LE_SUBEVENTS.get(sub, f"LE subevent 0x{sub:02x}")
        if sub in (0x02, 0x0D):
            return self._adv_report(sub, a, t)
        if sub in (0x01, 0x0A, 0x29) and len(a) >= 19:
            st, h, role, _ptype = a[1], (a[2] | a[3] << 8) & 0xFFF, a[4], a[5]
            peer = addr(a[6:12])
            o = 12 if sub == 0x01 else 24
            iv, lat, to = struct.unpack_from("<HHH", a, o)
            if st:
                return f"{name}: failed (0x{st:02x})", "err", None
            self._set_adv(False, self.adv_last)   # a peripheral stops advertising once connected
            c = {"id": len(self.conns) + 1, "handle": h, "peer": peer, "start": t, "end": None,
                 "ended": None, "interval": ms(iv), "latency": lat, "mtu": 23,
                 "pkts": {"out": 0, "in": 0}, "bytes": {"out": 0, "in": 0},
                 "records": 0, "syncs": 0, "acked": None, "ends": 0}
            self.conns.append(c)
            self.open[h] = c
            who = "the pump" if role == 0 else "a central"   # role is the phone's own
            return (f"Connected #{c['id']}: the phone to {who} at {peer},"
                    f" interval {ms(iv):g} ms, latency {lat}, timeout {to * 10} ms"), "link", c
        if sub == 0x03 and len(a) >= 10:
            st, h, iv, lat, to = struct.unpack_from("<BHHHH", a, 1)
            c = self.open.get(h & 0xFFF)
            if c and st == 0:
                c["interval"], c["latency"] = ms(iv), lat
            return (f"Connection #{c['id'] if c else '?'} now every {ms(iv):g} ms, latency {lat}"
                    if st == 0 else f"{name}: failed (0x{st:02x})"), "link", c
        if sub == 0x07 and len(a) >= 11:
            h, tx, _ttx, rx, _trx = struct.unpack_from("<HHHHH", a, 1)
            return f"{name}: {tx} B out, {rx} B in", "hci", self.open.get(h & 0xFFF)
        if sub == 0x04 and len(a) >= 4:
            return name, "hci", self.open.get((a[2] | a[3] << 8) & 0xFFF)
        return name, "hci", None

    def _adv_report(self, sub, a, t):
        """An advertising report: the phone hearing an advertiser while it scans.
        Legacy (0x02) and extended (0x0D) reports; the first report's name and
        address are enough for a summary."""
        n = a[1] if len(a) > 1 else 0
        name = peer = None
        if n and sub == 0x02 and len(a) >= 12:
            peer = addr(a[4:10])
            ln = a[10]
            data = bytes(a[11:11 + ln])
        elif n and sub == 0x0D and len(a) >= 26:
            peer = addr(a[5:11])
            ln = a[25]
            data = bytes(a[26:26 + ln])
        else:
            data = b""
        i = 0
        while i + 1 < len(data):
            ln, typ = data[i], data[i + 1]
            if ln == 0:
                break
            if typ in (0x08, 0x09):
                name = data[i + 2:i + 1 + ln].decode("utf-8", "replace")
            i += 1 + ln
        # A scan response (legacy event type 4) carries no name: it's the
        # advertiser's answer to the phone's scan request.
        scan_rsp = n and sub == 0x02 and a[2] == 0x04
        if name and peer:
            self.adv_names[peer] = name
        name = name or self.adv_names.get(peer)
        if name == "PicoPump":
            self._heard_adv(t)
        what = f"{name or 'an advertiser'}{chr(39) + 's scan response' if scan_rsp else ''}"
        return f"the phone hears {what}" + (f" at {peer}" if peer else ""), "adv", None

    def _acl(self, d, p):
        hf, n = struct.unpack_from("<HH", p, 1)
        h, pb = hf & 0xFFF, (hf >> 12) & 3
        data = p[5:5 + n]
        c = self.open.get(h)
        key = (d, h)
        if pb == 0x01:   # continuation of an L2CAP PDU
            buf = self.frags.get(key)
            if buf is None:
                return "fragment, start not seen", "hci", c
            buf += data
        else:
            buf = self.frags[key] = bytearray(data)
        if len(buf) < 4:
            return "L2CAP header split across packets", "hci", c
        need = 4 + (buf[0] | buf[1] << 8)
        if len(buf) < need:
            return self._fragment(buf, need), self._fragment_cat(buf), c
        del self.frags[key]
        cid = buf[2] | buf[3] << 8
        pdu = bytes(buf[4:need])
        if cid == 0x0004:
            s, cat = self._att(d, c, pdu)
        elif cid == 0x0005:
            s, cat = self._signaling(pdu), "link"
        elif cid == 0x0006:
            s, cat = f"SMP code 0x{pdu[0]:02x}" if pdu else "SMP", "hci"
        else:
            s, cat = f"L2CAP CID 0x{cid:04x}, {len(pdu)} bytes", "hci"
        return s, cat, c

    def _fragment(self, buf, need):
        """A part of an L2CAP PDU that spans ACL packets, named after the ATT PDU it starts."""
        what = "L2CAP PDU"
        if (buf[2] | buf[3] << 8) == 0x0004 and len(buf) >= 5:
            what = ATT_OPS.get(buf[4], f"ATT 0x{buf[4]:02x}")
            if buf[4] in (0x1B, 0x1D, 0x12, 0x52) and len(buf) >= 7:
                what += f": {self._hname(buf[5] | buf[6] << 8)}"
        return f"part of {what} ({len(buf)} of {need} bytes)"

    def _fragment_cat(self, buf):
        if len(buf) >= 7 and buf[4] in (0x1B, 0x1D) and self.names.get(buf[5] | buf[6] << 8, "").startswith("history"):
            return "hist"
        return "att"

    def _signaling(self, s):
        if len(s) < 4:
            return "L2CAP signaling"
        code = s[0]
        if code == 0x12 and len(s) >= 12:
            lo, hi, lat, to = struct.unpack_from("<HHHH", s, 4)
            return f"L2CAP: Connection Parameter Update Request, {ms(lo):g}–{ms(hi):g} ms, latency {lat}"
        if code == 0x13 and len(s) >= 6:
            return "L2CAP: Connection Parameter Update " + ("accepted" if s[4] == 0 else "rejected")
        if code == 0x01:
            return "L2CAP: Command Reject"
        return f"L2CAP signaling code 0x{code:02x}"

    def _hname(self, h):
        return self.names.get(h, f"handle 0x{h:04x}")

    def _att(self, d, c, a):
        if not a:
            return "ATT (empty)", "att"
        op = a[0]
        name = ATT_OPS.get(op, f"ATT 0x{op:02x}")
        who = "pump" if d == "out" else "phone"
        hid = c["id"] if c else None
        if op in (0x02, 0x03) and len(a) >= 3:
            mtu = a[1] | a[2] << 8
            if c and op == 0x03:
                c["mtu"] = min(mtu, c.get("asked_mtu", mtu))
            elif c:
                c["asked_mtu"] = mtu
            return f"{name}: {who} MTU {mtu}", "att"
        if op == 0x01 and len(a) >= 5:
            req, h, err = a[1], a[2] | a[3] << 8, a[4]
            cat = "att" if err == 0x0A else "err"
            return (f"{name} to {ATT_OPS.get(req, hex(req))} at 0x{h:04x}: "
                    f"{ATT_ERRORS.get(err, f'0x{err:02x}')}"), cat
        if op in (0x08, 0x10) and len(a) >= 7:
            s, e = struct.unpack_from("<HH", a, 1)
            u = a[5:]
            uu = UUID16.get(u[0] | u[1] << 8, f"0x{u[0] | u[1] << 8:04x}") if len(u) == 2 else "128-bit UUID"
            verb = "discover services" if op == 0x10 else f"find {uu}"
            return f"{name}: {verb} in 0x{s:04x}–0x{e:04x}", "att"
        if op in (0x09, 0x11, 0x05, 0x07) and len(a) >= 2:
            per = a[1] if op in (0x09, 0x11) else (4 if a[1] == 1 else 18)
            count = (len(a) - 2) // per if per else 0
            return f"{name}: {count} entr{'y' if count == 1 else 'ies'}", "att"
        if op == 0x04 and len(a) >= 5:
            s, e = struct.unpack_from("<HH", a, 1)
            return f"{name}: 0x{s:04x}–0x{e:04x}", "att"
        if op in (0x0A, 0x0C) and len(a) >= 3:
            h = a[1] | a[2] << 8
            if hid is not None:
                self.pending_read[hid] = h
            return f"{name}: {self._hname(h)}", "att"
        if op in (0x0B, 0x0D):
            h = self.pending_read.pop(hid, None) if hid is not None else None
            v = a[1:]
            if h is not None and self.names.get(h) == "status" and len(v) >= STATUS_BYTES:
                return f"{name}: status {status_blob(v)}", "att"
            if h is not None and self.names.get(h) == "basal" and len(v) >= 2:
                return f"{name}: basal {struct.unpack_from('<H', v)[0] / 1000:g} U/h", "att"
            return f"{name}: {self._hname(h) if h is not None else ''} {len(v)} bytes", "att"
        if op in (0x12, 0x52) and len(a) >= 3:
            h, v = a[1] | a[2] << 8, a[3:]
            hn = self.names.get(h, "")
            if hn.endswith("CCCD") and len(v) >= 2:
                on = v[0] | v[1] << 8
                what = {0: "off", 1: "notifications on", 2: "indications on"}.get(on, hex(on))
                return f"{name}: {hn}, {what}", "hist" if hn.startswith("history") and on else "att"
            if hn == "history control" and len(v) >= 5:
                arg = struct.unpack_from("<I", v, 1)[0]
                if v[0] == 0x02:
                    if c:
                        c["acked"] = arg
                    return f"{name}: history ack, every record below {arg}", "hist"
                if v[0] == 0x01:
                    return f"{name}: history, send from record {arg}", "hist"
            if hn in ("basal", "bolus") and len(v) >= 2:
                u = struct.unpack_from("<H", v)[0] / 1000
                return f"{name}: {hn} {u:g} {'U/h' if hn == 'basal' else 'U'}", "att"
            return f"{name}: {self._hname(h)} = {v.hex(' ')}", "att"
        if op in (0x1B, 0x1D) and len(a) >= 3:
            h, v = a[1] | a[2] << 8, a[3:]
            hn = self.names.get(h, "")
            if hn == "history data" and v:
                if v[0] == 0x00:
                    n = (len(v) - 1) // RECORD_BYTES
                    if c:
                        c["records"] += n
                    return f"{name}: history, {n} record{'s' if n != 1 else ''}", "hist"
                if v[0] == 0x01 and len(v) >= 9:
                    nxt, sent = struct.unpack_from("<II", v, 1)
                    if c:
                        c["ends"] += 1
                    return f"{name}: history end, {sent} sent, next {nxt}", "hist"
            if hn == "status" and len(v) >= STATUS_BYTES:
                return f"{name}: status {status_blob(v)}", "att"
            return f"{name}: {self._hname(h)}, {len(v)} bytes", "att"
        if op == 0x13:
            return name, "att"
        return f"{name}, {len(a) - 1} bytes", "att"

    # -- what the page reads --------------------------------------------------

    def _notice(self):
        """A neutral note for the page: nothing is broken, but nothing new will come."""
        st = self.session_state
        if st and st.lower() != "running":
            return {"what": f"Session {st.lower()}: no traffic until it runs",
                    "why": "press Go on the battery or delivery view, or run 'emerson ctl go'"}
        if not self.phone:
            return {"what": "No phone attached to the bridge",
                    "why": "packets flow only while one is: tools/ble_host/run.sh phone periodic "
                           "(or once, crash-loop, bolus). The pump's radio state still comes from the model."}
        return None

    def snapshot(self, since):
        with self.lock:
            self._expire_adv()
            new = [p for p in self.packets if p["n"] > since] if since >= 0 else list(self.packets)
            return {
                "feed": self.feed.report(self._notice()),
                "t0": time.time() - (time.monotonic() - self.t0),
                "now": self.now(),
                "packets": new[-5000:],
                "first": self.packets[0]["n"] if self.packets else 0,
                "conns": [{k: v for k, v in c.items() if k not in ("asked_mtu", "phone_dropped")}
                          for c in self.conns[-500:]],
                "nconns": len(self.conns),
                "open": [c["id"] for c in self.open.values()],
                # The pump's advertising: from its radio when the bridge reports
                # it, otherwise as the phone heard it.
                "adv": self.radio["state"] == "advertising" if self.radio else self.adv,
                "adv_spans": ([[s, e] for st, s, e in self.radio_spans if st == "advertising"][-500:]
                              if self.radio else self.adv_spans[-500:]),
                "radio": self.radio,
                "radio_since": self.radio_spans[-1][1] if self.radio_spans else None,
                "phone": self.phone,
                "marks": self.marks[-100:],
                "totals": self.totals,
                "handles": bool(self.names),
            }


def serve(tap, port, host):
    """Serve the page and /data on a background thread; returns the server."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/feed_watch.js"):
                send_js(self)
            elif self.path.startswith("/data"):
                since = int(self.path.partition("since=")[2] or -1)
                self._send(json.dumps(tap.snapshot(since)).encode(), "application/json")
            else:
                self._send(open(PAGE, "rb").read(), "text/html; charset=utf-8")   # read per request

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
