"""
The battery's edge cases, end to end: a phone (tools/ble_host/phone.py, on
Bumble) stays connected to the pump with status notifications on, as an app
left open would, while the test moves the battery and USB from the command
line (`emerson ctl --session <token> action ...`, Scenario.action). On
hardware each of these takes a bench supply and a long wait, or a cell
drained to the right point and caught there; here the cell jumps straight to
the charge a case needs.

What each test checks is what the phone sees, against the pump's own console:
the warning arriving in a status push, clearing again, and, at the cutoff, the
link dropping and the pump going off the air.

The firmware-only versions of the warning and the cutoff (no phone) are
test/test_smoke.py's.
"""

# Charges, from battery.c's OCV table (3.45 V, about 5 %, is the cutoff).
# 30 %: above the cutoff, but under two minutes left at 1.6 mA, so LOW_BATTERY.
LOW_SOC = 30
# 6 %: about 3.47 V, just above the cutoff; the cell drains through it in a
# few seconds. Not lower: the test cell holds 0.15 mAh, and at 3 % a pump with
# a fast connection interval (the vulnerable build's) can empty it in the 5 s
# between two battery samples, so the board browns out before the firmware
# ever reads a voltage under the cutoff.
NEARLY_FLAT_SOC = 6

# Wall seconds to wait for something that takes the pump one or two battery
# samples (5 s each), with room for a slow session.
SAMPLES = 60

# The app, left open: sync, acknowledge, subscribe to status, and stay
# connected until the pump drops the link (or 15 min).
APP_LEFT_OPEN = ("stay", "--for", "900", "--poll", "0", "--launches", "1")


def describe(sc):
    return f"logs in {sc.out}"


def connect_app(sc):
    """Start the app and wait until it is connected and has its first status
    push. Returns the phone process."""
    phone = sc.start_phone(*APP_LEFT_OPEN)
    sc.wait_until(lambda: sc.phone_saw("[phone] status push:"), SAMPLES + 60, "the app never got a status push")
    return phone


def pushes(sc):
    """The phone's `status push` lines: one each time the alarms changed."""
    return [l for l in sc.phone_lines() if "[phone] status push:" in l]


def assert_pump_went_quiet(sc, phone):
    """The pump dropped the app's link at the cutoff, and nothing can find it
    afterwards: shutdown stops advertising."""
    launches = sc.wait_phone(phone, timeout=SAMPLES)
    assert launches and launches[-1]["outcome"] == "dropped_by_pump", describe(sc)
    again = sc.run_phone("once", "--scan-timeout", "10", "--give-up", "0", timeout=SAMPLES)
    assert again[-1]["outcome"] == "not_found", describe(sc)


def wait_for_shutdown(sc):
    sc.wait_until(lambda: sc.saw("*** ALARM: BATTERY_CUTOFF ***"), SAMPLES, "no BATTERY_CUTOFF")
    sc.wait_until(sc.shut_down, SAMPLES, "no SHUTDOWN")
    assert sc.saw("[pump] SHUTDOWN: battery below the cutoff"), describe(sc)


def test_the_app_is_warned_then_loses_the_pump_at_cutoff(scenario, build):
    """Low battery, then flat, with the app open: the warning reaches the
    phone in a status push, and at the cutoff the pump stops, drops the link
    and stops advertising."""
    sc = scenario(build)
    phone = connect_app(sc)
    assert "alarms=none" in pushes(sc)[0], describe(sc)

    sc.set_soc(LOW_SOC)
    sc.wait_until(lambda: sc.saw("*** ALARM: LOW_BATTERY ***"), SAMPLES, "no LOW_BATTERY on the console")
    sc.wait_until(lambda: any("alarms=LOW_BATTERY" in l for l in pushes(sc)), SAMPLES,
                  "the app never saw LOW_BATTERY")
    warned = sc.statuses()[-1]
    assert warned["left_s"] < 120 and "BATTERY_CUTOFF" not in warned["alarms"], describe(sc)

    sc.set_soc(NEARLY_FLAT_SOC)
    wait_for_shutdown(sc)
    assert_pump_went_quiet(sc, phone)
    # The pump puts its radio down before it pushes another status: the last
    # thing the app heard was the warning, not the cutoff.
    assert not any("BATTERY_CUTOFF" in l for l in pushes(sc)), describe(sc)


def test_plugging_in_usb_clears_the_warning(scenario, build):
    """Low battery, then the charger: VSYS comes from USB, the pump reads it
    as full, and the warning clears for the app too."""
    sc = scenario(build)
    phone = connect_app(sc)

    sc.set_soc(LOW_SOC)
    sc.wait_until(lambda: any("alarms=LOW_BATTERY" in l for l in pushes(sc)), SAMPLES,
                  "the app never saw LOW_BATTERY")

    sc.plug_usb()
    sc.wait_until(lambda: sc.saw("--- cleared: LOW_BATTERY ---"), SAMPLES, "LOW_BATTERY never cleared")
    sc.wait_until(lambda: "alarms=none" in pushes(sc)[-1], SAMPLES, "the app never saw the warning clear")
    s = sc.statuses()[-1]
    assert s["percent"] == 100 and s["alarms"] == [], describe(sc)

    # Still connected, still delivering: nothing else happened.
    assert phone.poll() is None, describe(sc)
    assert not sc.shut_down(), describe(sc)
    sc.wait_phone(phone, stop_when=lambda sc: True, grace_s=0)

