"""
Fixtures for the Bluetooth tests. Each test gets its own sessions, bridges and
phones (test/ble/scenario.py), stopped when it ends, so the tests run in
parallel under `pytest -n`. Each xdist worker takes its bridge ports from a
range of its own, so two workers never race for one.
"""

import os

import pytest

from scenario import Scenario

BUILDS = ("vulnerable", "hardened")


@pytest.fixture(params=BUILDS)
def build(request):
    return request.param


@pytest.fixture
def scenario(tmp_path, worker_id):
    """Start a Scenario: `scenario(build, soc=None)`. Its logs are kept under
    the test's tmp_path; a failing test's message points there."""
    started = []
    worker = 0 if worker_id == "master" else int(worker_id.removeprefix("gw"))
    base = int(os.environ.get("PUMP_HCI_PORT", "9000")) + 20 * worker

    def start(build, soc=None):
        sc = Scenario(build, str(tmp_path / f"{build}-{len(started)}"), port_base=base + 10 * len(started), soc=soc)
        started.append(sc)
        sc.start()
        return sc

    yield start
    for sc in started:
        sc.close()
