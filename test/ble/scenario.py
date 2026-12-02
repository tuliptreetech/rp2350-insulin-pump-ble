"""
The pump with a scripted phone, for tests: the same pieces as
tools/ble_scenario.sh, driven from Python on the host.

A Scenario boots a build on an emulator session of its own (tools/session.py,
under `emerson run`), optionally with the cell at a given charge; runs
tools/hci_bridge.py --console, which carries the emulated phone's HCI (the
radio model's `ble_central` broker) to a TCP port and prints the firmware's
console; and runs tools/ble_host/phone.py, Bumble's host for that phone,
against that port. Close it (it's a context manager) to stop the bridge and
the session.

Everything is kept for a failing test to show: the console in bridge.log, the
phone's output in phone.log, and each launch in phone.jsonl, under `out`.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PHONE = os.path.join(ROOT, "tools", "ble_host", "phone.py")

sys.path.insert(0, os.path.join(ROOT, "test"))
from pump import parse_status  # noqa: E402  (no emerson import: safe on the host)


def port_free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def free_port(base, span=10):
    """The first free localhost port in [base, base + span). Something else
    listening on one (VS Code forwards ports on localhost) would take the
    phone's connection instead of the bridge."""
    for port in range(base, base + span):
        if port_free(port):
            return port
    raise RuntimeError(f"no free localhost port in {base}..{base + span - 1}")


def emerson(*args, timeout=300):
    """Run `emerson ...` in the project root; its stdout's last line."""
    r = subprocess.run(["emerson", *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"emerson {' '.join(args)} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""


class Scenario:
    def __init__(self, build, out, port_base=9000, soc=None):
        self.build = build
        self.out = out
        self.soc = soc
        self.port = free_port(port_base)
        self.session = None
        self.bridge = None
        self.console = []          # the firmware's console lines, as the bridge printed them
        self._lock = threading.Lock()
        os.makedirs(out, exist_ok=True)
        self.jsonl = os.path.join(out, "phone.jsonl")

    # -- lifecycle -------------------------------------------------------

    def __enter__(self):
        try:
            self.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc):
        self.close()

    def start(self, timeout=180):
        args = ["run", "tools/session.py", "start", self.build]
        if self.soc is not None:
            args += ["--soc", str(self.soc)]
        self.session = emerson(*args)
        self.bridge = subprocess.Popen(
            ["emerson", "run", "-p", str(self.port), "--session", self.session,
             "tools/hci_bridge.py", "--port", str(self.port), "--console"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=self._pump_console, daemon=True).start()
        end = time.monotonic() + timeout
        while not self.saw("[hci_bridge] listening on"):
            if self.bridge.poll() is not None:
                raise RuntimeError("the HCI bridge exited:\n" + "\n".join(self.lines()[-20:]))
            if time.monotonic() > end:
                raise TimeoutError("the HCI bridge didn't start")
            time.sleep(0.2)

    def close(self):
        if self.bridge and self.bridge.poll() is None:
            self.bridge.terminate()
            try:
                self.bridge.wait(30)
            except subprocess.TimeoutExpired:
                self.bridge.kill()
        if self.session:
            try:
                emerson("run", "tools/session.py", "stop", self.session)
            except Exception as e:  # noqa: BLE001 - don't hide the test's own failure
                print(f"stopping session {self.session}: {e}", file=sys.stderr)
            self.session = None

    def _pump_console(self):
        with open(os.path.join(self.out, "bridge.log"), "w") as log:
            for line in self.bridge.stdout:
                line = line.rstrip("\n")
                log.write(line + "\n")
                log.flush()
                with self._lock:
                    self.console.append(line)

    # -- the phone -------------------------------------------------------

    def start_phone(self, *args):
        """Start phone.py with `args` in the background; finish it with
        `wait_phone`. One phone at a time: the emulated phone has one
        controller."""
        cmd = [sys.executable, PHONE, *args,
               "--bridge", f"tcp-client:127.0.0.1:{self.port}", "--jsonl", self.jsonl]
        with open(os.path.join(self.out, "phone.log"), "a") as log:
            return subprocess.Popen(cmd, cwd=os.path.dirname(PHONE), stdout=log, stderr=subprocess.STDOUT)

    def wait_phone(self, proc, stop_when=None, grace_s=5.0, timeout=900):
        """Wait for a phone from `start_phone` to exit, or until `stop_when(self)`
        holds (then give it `grace_s` more and stop it). Returns its launches."""
        end = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if stop_when and stop_when(self):
                    time.sleep(grace_s)
                    break
                if time.monotonic() > end:
                    raise TimeoutError(f"phone still running after {timeout}s")
                time.sleep(0.5)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if proc.returncode not in (0, -15):
            raise RuntimeError(f"phone exited {proc.returncode}; see {self.out}/phone.log")
        return self.launches()

    def run_phone(self, *args, **kw):
        """Run phone.py with `args` until it exits (see `wait_phone`). Returns its launches."""
        return self.wait_phone(self.start_phone(*args), **kw)

    def phone_lines(self):
        path = os.path.join(self.out, "phone.log")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [l.rstrip("\n") for l in f]

    def phone_saw(self, text):
        return any(text in l for l in self.phone_lines())

    def launches(self):
        if not os.path.exists(self.jsonl):
            return []
        with open(self.jsonl) as f:
            return [json.loads(l) for l in f if l.strip()]

    # -- the world -------------------------------------------------------

    def action(self, path, verb, *args):
        """A device action on this scenario's session, from the command line:
        `emerson ctl --session <token> action <path> <verb> <args...>`, as you
        would type it. Returns what the device printed."""
        r = subprocess.run(["emerson", "ctl", "--session", self.session, "action", path, verb, *map(str, args)],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"emerson ctl action {path} {verb} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
        return r.stdout.strip()

    def set_soc(self, percent):
        """Jump the cell to `percent` charge, as if it had drained there."""
        return self.action("/world/battery", "set_soc", f"{percent:g}")

    def plug_usb(self):
        return self.action("/world/usb", "restore")

    def unplug_usb(self):
        return self.action("/world/usb", "outage")

    def wait_until(self, pred, timeout, what):
        """Poll `pred()` until it holds; fail with `what` after `timeout` s."""
        end = time.monotonic() + timeout
        while not pred():
            if time.monotonic() > end:
                raise AssertionError(f"{what} within {timeout:.0f}s; logs in {self.out}\n"
                                     + "\n".join(self.lines()[-8:]))
            time.sleep(0.25)

    # -- the console -----------------------------------------------------

    def lines(self):
        with self._lock:
            return list(self.console)

    def saw(self, text):
        return any(text in l for l in self.lines())

    def statuses(self):
        return [s for s in map(parse_status, self.lines()) if s]

    def next_status(self, timeout=15.0):
        """The first status line the pump prints from now on (one every 5 s
        of pump time), or None after `timeout` seconds."""
        seen = len(self.statuses())
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.statuses()
            if len(st) > seen:
                return st[seen]
            time.sleep(0.2)
        return None

    def shut_down(self):
        return self.saw("[pump] SHUTDOWN")
