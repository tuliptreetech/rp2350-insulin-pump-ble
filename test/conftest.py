"""
Fixtures: every test gets its own freshly booted emulator session, so tests
are isolated and safe to run in parallel under `pytest -n`.

Each fixture stops only the session it created. Nothing here clears other
sessions on the server: they may be someone's interactive session, or a
sibling worker's.
"""

import os

import pytest
from emerson import EmulatorController, default_host

from pump import BUILDS, Pump

PROJECT = os.environ.get("EMERSON_PROJECT", "rp2350w")

# test/ble runs on the host, with Bumble as the phone's host stack
# (test/ble/run_tests.sh), not in this container.
collect_ignore = ["ble"]


@pytest.fixture(params=BUILDS)
def build(request):
    return request.param


@pytest.fixture
def pump(build):
    """A freshly booted pump running `build`, on an emulator session of its own."""
    with EmulatorController(default_host()).connect() as conn:
        session_id = conn.start_session(PROJECT)
        try:
            with conn.attach(session_id) as machine:
                p = Pump(machine, build)
                try:
                    p.boot()
                    yield p
                finally:
                    p.close()
        finally:
            try:
                conn.stop_session(session_id)
            except RuntimeError:
                # A failure inside attach() can leave this Connection unusable;
                # the session still has to go, or it stalls the next one.
                with EmulatorController(default_host()).connect() as rescue:
                    rescue.stop_session(session_id)
