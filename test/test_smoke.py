"""
Smoke tests for the pump firmware, run against both builds.

These check the firmware's own behaviour from its console, cross-checked
against the models: boot, basal delivery, the battery reading, the low-battery
warning and the cutoff shutdown. Nothing answers the `hci` broker here, so
Bluetooth never comes up; it, and the connection-storm behaviour where the two
builds differ, are test/ble's, which runs on the host with a Bumble controller.
"""

import re
import time

import pytest

from pump import BASAL_INTERVAL_S, BATT_PERIOD_S, BATTERY, CUTOFF_MV, NL_PER_STEP, wall


def cell_volts(pump):
    out = str(pump.action(BATTERY, "get_status"))
    return float(re.match(r"battery ([\d.]+) V", out).group(1))


def test_boots_and_reports_status(pump):
    s = pump.next_status()
    assert s["build"] == pump.build
    assert s["alarms"] == []
    assert s["reservoir_u"] == 300.0
    assert s["basal_u_per_h"] == 6.0
    assert s["steps"] == 0
    # A full Li-ion cell: about 4.2 V, which battery.c's table calls 99-100 %.
    assert 4100 <= s["mv"] <= 4210
    assert s["percent"] >= 95
    # No Bluetooth controller is attached to the emulator's hci broker in this
    # suite (test/ble attaches one), so the stack never reaches
    # HCI_STATE_WORKING and never advertises.
    assert s["ble"] == "off"


def test_basal_delivers_and_the_mechanism_agrees(pump):
    # 6 U/h for 60 s is 0.1 U: two 50 mU steps, in the first basal burst.
    s = pump.wait_for_status(lambda s: s["steps"] > 0, firmware_s=BASAL_INTERVAL_S + 2 * BATT_PERIOD_S)
    assert s["steps"] == 2
    assert s["reservoir_u"] == pytest.approx(299.90)
    assert s["alarms"] == []
    # The firmware's count against the DRV8825 model's, and the volume the
    # syringe actually moved.
    assert pump.stepper_microsteps() == 2
    assert pump.displaced_ul() == pytest.approx(2 * NL_PER_STEP / 1000)


def test_battery_reading_tracks_the_cell(pump):
    pump.next_status()
    pump.action(BATTERY, "set_soc", "50")
    pump.next_status()  # may straddle the change
    s = pump.next_status()
    # VSYS/3 on ADC3, on battery VSYS is the cell itself (the diode-OR's other
    # side is USB, absent). 12-bit ADC x 3 divider: about 2.4 mV per code.
    assert s["mv"] == pytest.approx(cell_volts(pump) * 1000, abs=40)
    # battery.c's OCV table puts 3.79 V at 50 %.
    assert 45 <= s["percent"] <= 55


def test_low_battery_warning_before_cutoff(pump):
    # At 30 % the time left above the 3.45 V cutoff, at the nominal 1.6 mA,
    # is under PUMP_LOW_BATT_WARN_S (120 s), so two samples raise the warning.
    pump.next_status()
    pump.action(BATTERY, "set_soc", "30")
    pump.wait_for_line(lambda l: "*** ALARM: LOW_BATTERY ***" in l, firmware_s=4 * BATT_PERIOD_S)
    s = pump.next_status()
    assert "LOW_BATTERY" in s["alarms"]
    assert "BATTERY_CUTOFF" not in s["alarms"]
    assert s["mv"] > CUTOFF_MV


def test_cutoff_shuts_the_pump_down(pump):
    pump.next_status()
    pump.action(BATTERY, "set_soc", "7")  # about 3.49 V, a little above the cutoff
    pump.wait_for_line(lambda l: "*** ALARM: BATTERY_CUTOFF ***" in l, firmware_s=6 * BATT_PERIOD_S)
    pump.wait_for_line(lambda l: "[pump] SHUTDOWN: battery below the cutoff" in l, firmware_s=BATT_PERIOD_S)
    final = pump.next_status(firmware_s=BATT_PERIOD_S)
    assert "BATTERY_CUTOFF" in final["alarms"]
    # pump_stop() removes the pump's timer: no more status lines, no more
    # delivery.
    steps = pump.stepper_microsteps()
    end = time.monotonic() + wall(3 * BATT_PERIOD_S)
    while time.monotonic() < end:
        for line in pump.new_lines(0.5):
            assert not line.startswith("[pump] t="), f"status after shutdown: {line}"
    assert pump.stepper_microsteps() == steps
