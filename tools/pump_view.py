"""
A live view of the pump's delivery mechanism for an emulator session, in the browser.

    emerson run -p 8079 tools/pump_view.py      # then open http://localhost:8079

It attaches to the session `emerson start` recorded (or --session TOKEN) and,
four times a second, puts what the models say happened to the insulin next to
what the firmware says it did:

  - the models:   the plunger's displacement and the flow out of the syringe
                  (/world/syringe signals), the STEP pulses the DRV8825 counted
                  and the microsteps it lost to slip (/board/stepper), line
                  pressure (/MEM/adc/abp_pressure), the flow sensor's air flag
                  (/MEM/i2c0/slf3x)
  - the firmware: its status lines on tty0 (reservoir, basal rate, steps,
                  alarms), each burst's "N steps, M mU delivered, flow sensor
                  integrated X nL" line, bolus requests, alarms raised and cleared

The delivery chart has four cumulative lines, in units of insulin since the
view started: what was prescribed (basal rate x time, plus the boluses asked
for), the STEP pulses the firmware sent, how far the plunger actually moved,
and what the flow sensor measured. On a healthy pump the last three agree
(the sensor reads about 90 %). Step slip pulls the plunger under the pulses;
an alarm that stops delivery, or a shutdown, flattens all three while the
prescription keeps climbing.

Buttons inject the models' faults: occlude the line, break the pressure
sensor's output, put air in the line, latch a driver fault, make the lead
screw slip, corrupt the flow sensor's CRCs. Boluses arrive over Bluetooth, so
the page can't ask for one: run `tools/ble_host/run.sh phone bolus --bolus 2`
on a bridge (or tools/ble_scenario.sh with PUMP_VIEW set, which starts this
view on its own session).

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

SYRINGE = "/world/syringe"
STEPPER = "/board/stepper"
FLOW = "/MEM/i2c0/slf3x"
PRESSURE = "/MEM/adc/abp_pressure"
BATTERY = "/world/battery"   # only for guest time: its get_charge reports guest_seconds

# firmware/config.h
U_PER_STEP = 0.05            # PUMP_MU_PER_STEP 50 mU
U_PER_UL = 0.1               # U-100: 100 U/mL
VERIFY_MIN_STEPS = 8
VERIFY_PERCENT = 80

POLL_S = 0.25
KEEP = 8000                  # samples kept (about half an hour of wall time)

STATUS = re.compile(
    r"\[pump\] t=(?P<t>\d+)s batt=\S+ \d+% left=\d+s res=(?P<res>[\d.]+)U basal=(?P<basal>[\d.]+)U/h "
    r"steps=(?P<steps>\d+) alarms=(?P<alarms>\S+) ble=(?P<ble>\S+) .*?build=(?P<build>\S+)"
)
BANNER = re.compile(r"\[pump\] (?P<build>\w+) build: basal (?P<basal>\d+) mU/h every (?P<every>\d+)s"
                    r".*?reservoir (?P<res>\d+) mU")
BURST = re.compile(r"\[pump\] (?P<kind>basal|bolus): (?P<steps>\d+) steps, (?P<mu>\d+) mU delivered, "
                   r"flow sensor integrated (?P<nl>-?\d+) nL")
BOLUS_REQ = re.compile(r"\[pump\] bolus requested: (?P<mu>\d+) mU")
BASAL_SET = re.compile(r"\[pump\] basal rate set to (?P<mu>\d+) mU/h")
RAISED = re.compile(r"\*\*\* ALARM: (\w+) \*\*\*")
CLEARED = re.compile(r"--- cleared: (\w+) ---")
SHUTDOWN = re.compile(r"\[pump\] SHUTDOWN: (.*)")

COMMANDED = re.compile(r"\((\d+) microsteps commanded\)|\((\d+) of (\d+) commanded microsteps lost\)")
SLIP = re.compile(r"slipping 1 in (\d+)")
PSI = re.compile(r"(-?[\d.]+) psi \((0x[0-9a-f]+)\)")
GUEST = re.compile(r"guest_seconds=([\d.]+)")


class Sampler:
    def __init__(self, machine):
        self.m = machine
        self.feed = Feed("the emulator session")
        self.lock = threading.Lock()  # one attached Machine, shared by poller and HTTP threads
        self.dev = {p: machine.get_device(p) for p in (SYRINGE, STEPPER, FLOW, PRESSURE, BATTERY)}
        self.tty = machine.subscribe_broker("tty0")
        self.buf = ""
        self._clear()
        self._backfill()

    def _backfill(self):
        """The console from before the view attached, which the server keeps: the boot banner (the
        basal interval and reservoir size) and the last status line. Their times are unknown, so
        nothing from here goes on the charts or the event list."""
        try:
            text = self.m.get_broker_history("tty0").decode(errors="replace")
        except Exception:
            return
        for line in text.splitlines():
            if m := BANNER.search(line):
                self.fw.update(build=m["build"], every=int(m["every"]), res0=int(m["res"]) / 1000)
                self.basal_mu_h = float(m["basal"])
            elif STATUS.search(line):
                self._line(line, 0.0)
        self.spans, self.console = [], []

    def _clear(self):
        """Everything that belongs to one boot of the firmware."""
        self.samples = []
        self.events = []        # (guest_s, text)
        self.bursts = []        # one per burst line
        self.spans = []         # [alarm, start, end or None]
        self.console = []
        self.fw = {}            # last status line, parsed, plus the banner's constants
        self.basal_mu_h = None  # the basal rate the firmware is running
        self.sched_u = 0.0      # prescribed since the view started: basal x time + boluses asked
        self.meas_nl = 0        # the flow sensor's integrals, summed
        self.base = None        # (commanded steps, plunger uL) at the first sample
        self.shutdown = None    # (t, why)
        self.injected = {}      # faults set from this page that the models don't report back
        self.last_t = -1.0
        self.gen = getattr(self, "gen", -1) + 1

    # -- the firmware's console -------------------------------------------------

    def _open_span(self, name, t):
        if not any(s[0] == name and s[2] is None for s in self.spans):
            self.spans.append([name, t, None])

    def _close_span(self, name, t):
        for s in self.spans:
            if s[0] == name and s[2] is None:
                s[2] = t

    def _line(self, line, t):
        self.console = (self.console + [line])[-14:]
        if m := STATUS.search(line):
            d = m.groupdict()
            alarms = [] if d["alarms"] == "none" else d["alarms"].split(",")
            self.fw.update(t=int(d["t"]), res=float(d["res"]), basal=float(d["basal"]),
                           steps=int(d["steps"]), alarms=alarms, ble=d["ble"], build=d["build"])
            self.basal_mu_h = float(d["basal"]) * 1000
            # The status line is the authority on which alarms are up (the view may have
            # started after one was raised).
            for s in self.spans:
                if s[2] is None and s[0] not in alarms:
                    s[2] = t
            for a in alarms:
                self._open_span(a, t)
        elif m := BANNER.search(line):
            self.fw.update(build=m["build"], every=int(m["every"]), res0=int(m["res"]) / 1000)
            self.basal_mu_h = float(m["basal"])
            self.events.append((t, f"boot: {m['build']} build, basal {int(m['basal']) / 1000:.2f} U/h "
                                   f"every {m['every']} s"))
        elif m := BURST.search(line):
            steps, nl = int(m["steps"]), int(m["nl"])
            commanded_nl = steps * U_PER_STEP / U_PER_UL * 1000
            self.meas_nl += nl
            self.bursts.append({
                "t": t, "kind": m["kind"], "steps": steps, "u": int(m["mu"]) / 1000,
                "meas_u": nl / 1000 * U_PER_UL, "pct": round(100 * nl / commanded_nl) if commanded_nl else None,
                "verified": steps >= VERIFY_MIN_STEPS,
            })
            self.bursts = self.bursts[-200:]
            self.fw["last_burst"] = t
        elif m := BOLUS_REQ.search(line):
            u = int(m["mu"]) / 1000
            self.sched_u += u
            self.events.append((t, f"bolus requested: {u:.2f} U"))
        elif m := BASAL_SET.search(line):
            self.basal_mu_h = float(m["mu"])
            self.events.append((t, f"basal rate set to {int(m['mu']) / 1000:.2f} U/h"))
        elif m := RAISED.search(line):
            self._open_span(m[1], t)
            self.events.append((t, f"ALARM {m[1]}"))
        elif m := CLEARED.search(line):
            self._close_span(m[1], t)
            self.events.append((t, f"cleared {m[1]}"))
        elif m := SHUTDOWN.search(line):
            self.shutdown = (t, m[1])
            self.events.append((t, f"SHUTDOWN: {m[1]}"))
        self.events = self.events[-60:]

    def _console(self, t):
        data = self.tty.read(timeout=0.01)
        if not data:
            return
        self.buf += data.decode(errors="replace")
        *lines, self.buf = self.buf.split("\n")
        for line in lines:
            line = line.rstrip("\r")
            if line.strip():
                self._line(line, t)

    # -- the models ---------------------------------------------------------------

    def _models(self):
        disp = self.dev[SYRINGE].read_signal("displacement")[0]
        flow = self.dev[SYRINGE].read_signal("flow")[0]
        st = str(self.dev[STEPPER].invoke_action("get_status"))
        m = COMMANDED.search(st)
        if m and m[1] is not None:
            commanded, lost = int(m[1]), 0
        elif m:
            commanded, lost = int(m[3]), int(m[2])
        else:
            commanded, lost = None, None
        slip = SLIP.search(st)
        pr = str(self.dev[PRESSURE].invoke_action("get_pressure"))
        pm = PSI.search(pr)
        fl = str(self.dev[FLOW].invoke_action("get_flow"))
        out_fault = re.search(r"output (open|short)", pr)
        return {
            "disp": disp, "flow": flow, "commanded": commanded, "lost": lost,
            "faults": {
                "nfault": st.split(";")[0] if "asserted" in st else None,
                "slip": int(slip[1]) if slip else 0,
                "occluded": ", occluded" in pr,
                "pressure_out": out_fault[1] if out_fault else None,
                "air": "[air in line]" in fl,
                "crc": self.injected.get("crc", 0),
            },
            "psi": float(pm[1]) if pm else None,
            "code": int(pm[2], 16) if pm else None,
        }

    def poll(self):
        with self.lock:
            self._poll()

    def _poll(self):
        t = float(GUEST.search(str(self.dev[BATTERY].invoke_action("get_charge")))[1])
        if t + 1e-9 < self.last_t:  # time went backwards: a reset
            self._clear()
        self._console(t)
        state = self.m.state
        if t == self.last_t and self.samples:
            self.samples[-1]["state"] = state
            return
        md = self._models()
        if self.base is None:
            self.base = (md["commanded"] or 0, md["disp"])
        elif self.basal_mu_h is not None and self.last_t >= 0:
            self.sched_u += self.basal_mu_h / 1000 * (t - self.last_t) / 3600
        self.last_t = t
        s = {
            "t": t,
            "sched": self.sched_u,
            "cmd": ((md["commanded"] or 0) - self.base[0]) * U_PER_STEP,
            "plunger": (md["disp"] - self.base[1]) * U_PER_UL,
            "meas": self.meas_nl / 1000 * U_PER_UL,
            "flow": md["flow"],
            "psi": md["psi"],
            "state": state,
        }
        self.samples = (self.samples + [s])[-KEEP:]
        self.model = {
            "disp_ul": md["disp"], "commanded": md["commanded"], "lost": md["lost"],
            "code": md["code"], "faults": md["faults"],
        }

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
                "events": self.events[-40:],
                "bursts": self.bursts[-40:],
                "spans": self.spans,
                "fw": self.fw,
                "basal_u_h": self.basal_mu_h / 1000 if self.basal_mu_h is not None else None,
                "model": getattr(self, "model", {}),
                "shutdown": self.shutdown,
                "console": self.console,
                "state": self.samples[-1]["state"] if self.samples else "?",
            }
        finally:
            self.lock.release()

    # -- the buttons ----------------------------------------------------------------

    def command(self, cmd, arg):
        with self.lock:
            if cmd == "go":
                self.m.go()
                return "ok"
            if cmd == "pause":
                self.m.pause()
                return "ok"
            dev, verb, a = {
                "occlude":        (PRESSURE, "set_occluded", "true"),
                "unocclude":      (PRESSURE, "set_occluded", "false"),
                "pressure_fault": (PRESSURE, "set_output_fault", None),
                "air":            (FLOW, "set_air_in_line", "true"),
                "no_air":         (FLOW, "set_air_in_line", "false"),
                "crc":            (FLOW, "set_crc_error_period", None),
                "driver_fault":   (STEPPER, "inject_fault", None),
                "clear_fault":    (STEPPER, "clear_fault", ""),
                "slip":           (STEPPER, "set_step_slip", None),
            }[cmd]
            if a is None:  # the button's own argument
                a = str(int(arg)) if cmd in ("crc", "slip") else str(arg)
            if cmd == "crc":
                self.injected["crc"] = int(a)
            return str(self.dev[dev].invoke_action(verb, a) if a else self.dev[dev].invoke_action(verb))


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
            if failures >= 20:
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
                self._send(400, json.dumps({"ok": False, "out": f"{type(e).__name__}: {e}"}).encode(),
                           "application/json")

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8079)
    ap.add_argument("--session", default=None)
    args = ap.parse_args()

    page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pump_view.html")  # read per request
    with emerson.attach_session(session=args.session) as machine:
        sampler = Sampler(machine)
        threading.Thread(target=run_poller, args=(sampler,), daemon=True).start()
        bind = os.environ.get("EMERSON_BIND_HOST", "127.0.0.1")
        srv = ThreadingHTTPServer((bind, args.port), handler_for(sampler, page))
        print(f"pump view on http://localhost:{args.port}  (Ctrl+C to stop)", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            sampler.tty.close()


if __name__ == "__main__":
    main()
