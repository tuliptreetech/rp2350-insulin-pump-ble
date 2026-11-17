"""Start or stop an emulator session of the pump, for scripts that need one
of their own (tools/ble_scenario.sh). Runs under `emerson run`:

    emerson run tools/session.py start vulnerable   # prints the session token
    emerson run tools/session.py stop <token>

`start` boots the named build the way the tests do (test/pump.py), leaves the
session running and prints its token on the last line. Stop only sessions you
started: others may be someone's interactive session.
"""

import argparse
import os
import sys

from emerson import EmulatorController, default_host

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "test"))
from pump import BUILDS, Pump  # noqa: E402

PROJECT = os.environ.get("EMERSON_PROJECT", "rp2350w")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("build", choices=BUILDS)
    s = sub.add_parser("stop")
    s.add_argument("token", nargs="+")
    args = ap.parse_args()

    with EmulatorController(default_host()).connect() as conn:
        if args.cmd == "start":
            token = conn.run_project(PROJECT)
            try:
                with conn.attach(token) as machine:
                    Pump(machine, args.build).boot()
            except BaseException:
                conn.stop_project(token)
                raise
            print(token)
        else:
            for token in args.token:
                conn.stop_project(token)
                print(f"stopped {token}")


if __name__ == "__main__":
    main()
