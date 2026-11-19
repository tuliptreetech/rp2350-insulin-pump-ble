"""
A live battery view for the pump's emulator session, in the browser.

    emerson run -p 8077 tools/battery_view.py      # then open http://localhost:8077

It attaches to the session `emerson start` recorded (or --session TOKEN) and,
twice a second, samples what the battery model says, next to what the firmware
says it thinks:

  - the cell:     terminal voltage, open-circuit voltage, current, state of charge
                  (/world/battery: its `rail`/`current` signals, get_status, get_charge)
  - the firmware: its VSYS reading, its %, its "seconds left" estimate and alarms,
                  parsed from the `[pump] t=...` status lines on tty0

plotted against guest (firmware) time. The gap between the two is the recall:
the vulnerable build's "left=" comes from an assumed current, not the measured
one. Buttons drive the session: go/pause, set the state of charge, plug or
unplug USB, and set the bq25890's charge current (it powers up at 2 A, which
fills this 0.15 mAh cell in about a second; 64 mA, its lowest step, takes
about ten).

Stdlib only; the page draws its own charts, so it works offline.
"""

import argparse
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import emerson
from feed_watch import Feed, send_js

BATTERY = "/world/battery"
USB = "/world/usb"
CHARGER = "/MEM/i2c0/bq25890"
CHRG_STAT = ("not charging", "pre-charge", "fast charge", "charge done")
POLL_S = 0.5
KEEP = 4000  # samples kept (about half an hour of wall time)

STATUS = re.compile(
    r"\[pump\] t=(?P<t>\d+)s batt=(?P<v>\d+)\.(?P<mv>\d{3})V (?P<pct>\d+)% left=(?P<left>\d+)s .*?"
    r"steps=(?P<steps>\d+) alarms=(?P<alarms>\S+) ble=(?P<ble>\S+) .*?build=(?P<build>\S+)"
)
OCV = re.compile(r"open circuit ([\d.]+) V")
KV = re.compile(r"(\w+)=([-\d.]+)")


class Sampler:
    def __init__(self, machine):
        self.m = machine
        self.feed = Feed("the emulator session")
        self.lock = threading.Lock()  # one attached Machine, shared by poller and HTTP threads
        self.samples = []
        self.events = []      # (guest_s, text) for alarms / shutdown
        self.fw = {}          # the firmware's last status line, parsed
        self.console = []     # last console lines
        self.gen = 0          # bumps when the session is reset, so the page clears
        self.batt = self.m.get_device(BATTERY)
        self.tty = self.m.subscribe_broker("tty0")
        self.buf = ""
        self.last_t = -1.0

    def _console(self):
        data = self.tty.read(timeout=0.01)
        if not data:
            return
        self.buf += data.decode(errors="replace")
        *lines, self.buf = self.buf.split("\n")
        for line in lines:
            line = line.rstrip("\r")
            if not line:
                continue
            self.console = (self.console + [line])[-12:]
            m = STATUS.search(line)
            if m:
                d = m.groupdict()
                self.fw = {
                    "t": int(d["t"]),
                    "mv": int(d["v"]) * 1000 + int(d["mv"]),
                    "pct": int(d["pct"]),
                    "left": int(d["left"]),
                    "steps": int(d["steps"]),
                    "alarms": d["alarms"],
                    "ble": d["ble"],
                    "build": d["build"],
                }
            elif "ALARM" in line or "SHUTDOWN" in line:
                self.events.append((self.last_t, line.strip("* ").strip()))

    def poll(self):
        with self.lock:
            self._poll()

    def _poll(self):
        self._console()
        charge = dict(KV.findall(str(self.batt.invoke_action("get_charge"))))
        status = str(self.batt.invoke_action("get_status"))
        volts = self.batt.read_signal("rail")[0]
        amps = self.batt.read_signal("current")[0]
        state = self.m.state
        usb = "(present)" in str(self.m.get_device(USB).invoke_action("get_rail"))
        vsys = self.m.get_device("/board/vsys").read_signal("rail")[0]
        try:  # REG0B CHRG_STAT, bits 4:3; None if no charger is fitted
            chg = CHRG_STAT[(self.m.get_device(CHARGER).get_register("REG0B_SysStatus").value >> 3) & 3]
        except Exception:
            chg = None
        t = float(charge.get("guest_seconds", 0))
        if t + 1e-9 < self.last_t:  # time went backwards: a reset
            self.samples, self.events, self.fw = [], [], {}
            self.gen += 1
        if t == self.last_t and self.samples:
            self.samples[-1]["state"] = state
            return
        self.last_t = t
        ocv = OCV.search(status)
        cap = float(charge.get("remaining_mah", 0))
        s = {
            "t": t,
            "v": volts,
            "ocv": float(ocv.group(1)) if ocv else None,
            "ma": amps * 1000,  # signal is signed; negative = discharging
            "soc": float(charge.get("soc", 0)) * 100,
            "mah": cap,
            # what's actually left at today's draw, for comparison with the
            # firmware's estimate (to empty, not to the 3.45 V cutoff: an upper bound)
            "true_left": cap / (-amps * 1000) * 3600 if amps < -1e-7 else None,
            "fw_mv": self.fw.get("mv"),
            "fw_pct": self.fw.get("pct"),
            "fw_left": self.fw.get("left"),
            "state": state,
            "usb": usb,
            "vsys": vsys,
            "chg": chg,
        }
        self.samples = (self.samples + [s])[-KEEP:]

    def notice(self):
        state = self.samples[-1]["state"] if self.samples else None
        if state and state.lower() != "running":
            return {"what": f"Session {state.lower()}: nothing new until it runs",
                    "why": "press Go, or run 'emerson ctl go'"}
        return None

    def snapshot(self, since):
        if not self.lock.acquire(timeout=1):   # the poller is stuck in a call to the emulator
            return {"gen": self.gen, "busy": True, "feed": self.feed.report()}
        try:
            return {
                "feed": self.feed.report(self.notice()),
                "gen": self.gen,
                "samples": [s for s in self.samples if s["t"] > since],
                "events": self.events[-30:],
                "fw": self.fw,
                "console": self.console,
                "state": self.samples[-1]["state"] if self.samples else "?",
            }
        finally:
            self.lock.release()

    def command(self, cmd, arg):
        with self.lock:
            if cmd == "go":
                self.m.go()
            elif cmd == "pause":
                self.m.pause()
            elif cmd == "soc":
                return str(self.batt.invoke_action("set_soc", str(float(arg))))
            elif cmd in ("outage", "restore"):
                return str(self.m.get_device(USB).invoke_action(cmd))
            elif cmd == "ichg":
                return str(self.m.get_device(CHARGER).invoke_action("set_ichg", str(int(arg))))
            elif cmd in ("remove", "insert"):
                return str(self.batt.invoke_action(cmd))
            else:
                raise ValueError(cmd)
        return "ok"


def run_poller(sampler):
    failures = 0
    while True:
        try:
            sampler.poll()
            sampler.feed.ok()
            failures = 0
        except Exception as e:  # ride out a hiccup, but not a session that's gone
            failures += 1
            sampler.feed.failed(e)
            print("poll:", e, flush=True)
            if failures >= 10:
                print("The session went away (stopped, replaced, or the emulator restarted). "
                      "Start the viewer again on the new session.", flush=True)
                os._exit(1)
        time.sleep(POLL_S)


def handler_for(sampler, page):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/feed_watch.js"):
                send_js(self)
            elif self.path.startswith("/data"):
                since = float(self.path.partition("since=")[2] or -1)
                self._send(200, json.dumps(sampler.snapshot(since)).encode(), "application/json")
            else:
                self._send(200, open(page, "rb").read(), "text/html; charset=utf-8")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                out = sampler.command(body.get("cmd"), body.get("arg"))
                self._send(200, json.dumps({"ok": True, "out": out}).encode(), "application/json")
            except Exception as e:
                self._send(400, json.dumps({"ok": False, "out": str(e)}).encode(), "application/json")

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8077)
    ap.add_argument("--session", default=None)
    args = ap.parse_args()

    page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "battery_view.html")  # read per request
    with emerson.attach_session(session=args.session) as machine:
        sampler = Sampler(machine)
        threading.Thread(target=run_poller, args=(sampler,), daemon=True).start()
        bind = os.environ.get("EMERSON_BIND_HOST", "127.0.0.1")
        srv = ThreadingHTTPServer((bind, args.port), handler_for(sampler, page))
        print(f"battery view on http://localhost:{args.port}  (Ctrl+C to stop)", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            sampler.tty.close()


if __name__ == "__main__":
    main()
