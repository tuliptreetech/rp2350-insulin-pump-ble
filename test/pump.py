"""
Driving the pump firmware in an Emerson session, from a script `emerson run`
starts (see run_tests.sh).

The firmware's only output a test can read is its console on uart0 (broker
`tty0`): a banner, then a `[pump] t=...` status line every
PUMP_BATT_PERIOD_S (5 s), plus `*** ALARM: X ***` and `[pump] SHUTDOWN: ...`
lines as they happen. It takes no console input; commands arrive over
Bluetooth from a phone. The radio model's own controller brings Bluetooth up
at boot, and test/ble attaches a phone, from the host, through the model's
`ble_central` broker.

Everything the firmware *claims* is checked where possible against what the
models report: steps against the DRV8825's own count, volume against the
syringe's displacement, the battery reading against the cell.
"""

import re
import time
from collections import deque

STEPPER = "/board/stepper"
SYRINGE = "/world/syringe"
BATTERY = "/world/battery"
FLASH = "/MEM/flash"

BUILDS = ("vulnerable", "hardened")

# firmware/config.h
BASAL_INTERVAL_S = 60
BATT_PERIOD_S = 5
NL_PER_STEP = 500
CUTOFF_MV = 3450

# Wall seconds allowed per second of firmware time. Emerson paces the guest to
# the wall clock, but sessions running side by side under xdist fall behind it,
# and a stall reads exactly like a firmware that never did the thing waited
# for. Generous on purpose.
WALL_PER_FIRMWARE_SECOND = 4
STARTUP_SLACK_S = 30


def wall(firmware_seconds):
    return firmware_seconds * WALL_PER_FIRMWARE_SECOND + STARTUP_SLACK_S


class Timeout(AssertionError):
    pass


_STATUS = re.compile(
    r"\[pump\] t=(?P<t>\d+)s batt=(?P<v>\d+)\.(?P<mv>\d{3})V (?P<pct>\d+)% left=(?P<left>\d+)s "
    r"res=(?P<res>[\d.]+)U basal=(?P<basal>[\d.]+)U/h steps=(?P<steps>\d+) alarms=(?P<alarms>\S+) "
    r"ble=(?P<ble>\S+) conns=(?P<conns>\d+) refused=(?P<refused>\d+) build=(?P<build>\S+)"
)


def parse_status(line):
    m = _STATUS.search(line)
    if not m:
        return None
    d = m.groupdict()
    return {
        "t": int(d["t"]),
        "mv": int(d["v"]) * 1000 + int(d["mv"]),
        "percent": int(d["pct"]),
        "left_s": int(d["left"]),
        "reservoir_u": float(d["res"]),
        "basal_u_per_h": float(d["basal"]),
        "steps": int(d["steps"]),
        "alarms": [] if d["alarms"] == "none" else d["alarms"].split(","),
        "ble": d["ble"],
        "conns": int(d["conns"]),
        "refused": int(d["refused"]),
        "build": d["build"],
    }


class Pump:
    def __init__(self, machine, build):
        self.machine = machine
        self.build = build
        self._tty = None
        self._buf = ""
        self._unread = deque()  # read off the broker, not yet handed to a waiter
        self.lines = []         # everything the console printed, for failure messages

    def boot(self):
        """Load this build into flash and start the core.

        A session boots the firmware .emerson/files.yaml names. Writing the
        other build into flash before the first go() runs that one instead,
        so one project config serves both builds (a reset() would reload the
        file, so this only works on a fresh session).
        """
        image = open(f"build/pump_{self.build}.bin", "rb").read()
        self.machine.get_device(FLASH).set_memory(0, image)
        self._tty = self.machine.subscribe_broker("tty0")
        self.machine.go()
        self.wait_for_line(lambda l: f"{self.build} build:" in l, firmware_s=5)

    def close(self):
        if self._tty:
            self._tty.close()

    def _read(self, timeout):
        """Move whatever the broker has into the unread queue."""
        data = self._tty.read(timeout=timeout)
        if not data:
            return
        self._buf += data.decode(errors="replace")
        *done, self._buf = self._buf.split("\n")
        for line in done:
            line = line.rstrip("\r")
            self.lines.append(line)
            self._unread.append(line)

    def new_lines(self, timeout):
        """Lines not yet consumed, reading the broker if there are none."""
        if not self._unread:
            self._read(timeout)
        out = list(self._unread)
        self._unread.clear()
        return out

    def wait_for_line(self, pred, firmware_s):
        """The first unconsumed console line matching `pred`.

        Lines are consumed in order up to and including the match; anything
        printed after it stays queued for the next wait, since one read off the
        broker often carries several lines (an alarm, the shutdown, a status).
        """
        end = time.monotonic() + wall(firmware_s)
        while time.monotonic() < end:
            if not self._unread:
                self._read(0.25)
            while self._unread:
                line = self._unread.popleft()
                if pred(line):
                    return line
        raise Timeout(f"no matching console line within {firmware_s} firmware s; "
                      f"last lines:\n" + "\n".join(self.lines[-8:]))

    def next_status(self, firmware_s=2 * BATT_PERIOD_S):
        return parse_status(self.wait_for_line(lambda l: parse_status(l) is not None, firmware_s))

    def wait_for_status(self, pred, firmware_s):
        """The first status line from here on for which `pred(status)` holds."""
        line = self.wait_for_line(lambda l: (s := parse_status(l)) is not None and pred(s), firmware_s)
        return parse_status(line)

    def action(self, path, verb, args=""):
        return self.machine.get_device(path).invoke_action(verb, args)

    def stepper_microsteps(self):
        """Microsteps the DRV8825 model counted, not what the firmware says."""
        out = str(self.action(SYRINGE, "get_status"))
        return int(re.search(r"plunger at (-?\d+) microsteps", out).group(1))

    def displaced_ul(self):
        out = str(self.action(SYRINGE, "get_status"))
        return float(re.search(r"\(([\d.]+) uL displaced", out).group(1))
