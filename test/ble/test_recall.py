"""
FDA recall Z-1609-2024, over Bluetooth: a companion app that crashes and is
relaunched over and over reconnects each time, the traffic drains the pump's
battery, and the pump shuts down, stopping insulin delivery, sooner than its
battery indicator said it would.

The phone is tools/ble_host/phone.py. Its times are wall-clock seconds; the
pump's (`t=` in its status lines) run at about the same rate.

The measure of "sooner than it said" is the pump's own claim when it raises
LOW_BATTERY (`left=` on that status line) against the time it actually ran
to its cutoff from there. Measured: the vulnerable build's claim was about
1.2x the truth with a well-behaved app (from a full cell), and about 1.55x
under this file's crash loop (from 60 %); the hardened build's, under the same
loop, about 0.9-0.95x.
"""

import os
import re

import pytest

# How far the vulnerable build's claim must overshoot under the crash loop,
# and how close the hardened build's must stay. Status lines come every 5 s,
# so the measured time to cutoff is good to about +-5 s of some 80-110.
RECALL_OVERSHOOT = 1.3
HONEST_WITHIN = 0.2

# Crash-loop runs start the cell part-charged, to finish in minutes: the
# warning comes at about 40 %, so 60 % leaves the loop some time to run first.
CRASH_LOOP_SOC = 60

# Each launch lingers 1 s after its ack, long enough for the hardened build's
# slow-interval request to take effect on the emulated link (it runs on guest
# time, a few connection events).
WELL_BEHAVED = ("periodic", "--every", "5", "--launches", "3", "--linger", "1")
# Each launch stays connected 2 s after its sync before it crashes. With the
# link held only for the sync itself (about 0.5 s on Bumble's instant virtual
# link, before the radio model had controllers), the vulnerable build's
# overshoot from 60 % was about 1.27, too close to a well-behaved app's 1.2 to
# tell the two apart reliably.
CRASH_LOOP = ("crash-loop", "--relaunch", "3", "--hold", "2", "--give-up", "0")


def describe(sc):
    return f"logs in {sc.out}"


def warning_vs_truth(sc):
    """(claimed, actual): the seconds left the pump claimed on the first status
    line with LOW_BATTERY up, and the seconds it actually ran from there to
    its cutoff (the first status line with BATTERY_CUTOFF)."""
    st = sc.statuses()
    warned = next((s for s in st if "LOW_BATTERY" in s["alarms"]), None)
    cut = next((s for s in st if "BATTERY_CUTOFF" in s["alarms"]), None)
    assert warned, f"LOW_BATTERY never raised; {describe(sc)}"
    assert cut, f"no status line after the cutoff; {describe(sc)}"
    return warned["left_s"], cut["t"] - warned["t"]


def before_shutdown(sc, launches):
    """The launches, less a last one the pump's shutdown cut off: at the
    cutoff the pump drops its link, and a launch that connected just before
    can lose it before it has read anything, which looks like a refusal."""
    if not (launches and sc.shut_down() and launches[-1]["outcome"] == "dropped_by_pump"):
        return launches
    # Which side ended it is the pump's to say: its last connection was
    # accepted (the shutdown dropped it) or refused (a refusal, kept).
    events = [l for l in sc.lines() if "[ble] connected #" in l or "[ble] excessive connections: refusing" in l]
    # The phone may have been stopped before it recorded that last connection (a
    # shutdown mid-sync leaves it waiting out the supervision timeout); then its
    # last recorded launch is an earlier one, to keep.
    recorded = sum("connected_s" in l for l in launches)
    if events and "[ble] connected #" in events[-1] and recorded == len(events):
        return launches[:-1]
    return launches


def connection_updates(sc):
    """(interval in 1.25 ms units, latency) for each update the console logged."""
    pat = re.compile(r"\[ble\] connection interval now (\d+) x 1\.25 ms, latency (\d+)")
    return [(int(m[1]), int(m[2])) for l in sc.lines() if (m := pat.search(l))]


def test_well_behaved_app(scenario, build):
    """Three syncs a few seconds apart: no alarms, no refusals, and each build's
    history and connection policy as designed."""
    sc = scenario(build)
    launches = sc.run_phone(*WELL_BEHAVED)

    assert [l["outcome"] for l in launches] == ["synced"] * 3, describe(sc)
    for prev, cur in zip([None] + launches, launches):
        assert cur["records"] == cur["sent"], f"records lost in launch {cur['launch']}; {describe(sc)}"
        if build == "vulnerable" or prev is None:
            # The whole log, every time (vulnerable), or on first contact.
            assert cur["sent"] == cur["next_record"], describe(sc)
        else:
            # Hardened: only what the last acknowledgement didn't cover.
            assert cur["sent"] == cur["next_record"] - prev["next_record"], describe(sc)

    updates = connection_updates(sc)
    if build == "vulnerable":
        # A fast interval (7.5-30 ms asked) with no latency, on every connect.
        assert updates and all(i <= 24 and lat == 0 for i, lat in updates), updates
    else:
        # Once synced: 100-200 ms with latency 4.
        assert updates and all(i >= 80 and lat == 4 for i, lat in updates), updates

    assert not sc.saw("excessive connections"), describe(sc)
    # Once the app has gone, the pump advertises again, with nothing raised.
    after = sc.next_status()
    assert after, f"no status line after the app left; {describe(sc)}"
    assert after["alarms"] == [], describe(sc)
    assert after["ble"] == "advertising", describe(sc)


def test_crash_loop_drains_the_vulnerable_pump_sooner_than_it_warns(scenario):
    """The recall: every relaunch is accepted and sent the whole history log,
    and the battery runs out well before the pump's warning said it would."""
    sc = scenario("vulnerable", soc=CRASH_LOOP_SOC)
    launches = sc.run_phone(*CRASH_LOOP, stop_when=lambda sc: sc.shut_down())

    assert sc.shut_down(), describe(sc)
    assert sc.saw("*** ALARM: BATTERY_CUTOFF ***"), describe(sc)
    launches = before_shutdown(sc, launches)
    crashed = [l for l in launches if l["outcome"] == "crashed"]
    # The loop ran: from 60 % a launch every ~6 s gives about 17 before the cutoff.
    assert len(crashed) >= 12, f"only {len(crashed)} crashed launches; {describe(sc)}"
    assert not [l for l in launches if l["outcome"] == "dropped_by_pump"], describe(sc)
    # Every relaunch got the whole log again.
    assert all(l["sent"] == l["next_record"] for l in crashed if "sent" in l), describe(sc)
    assert all(s["refused"] == 0 for s in sc.statuses())

    claimed, actual = warning_vs_truth(sc)
    assert claimed >= RECALL_OVERSHOOT * actual, (
        f"warned {claimed} s left, ran {actual} s: the overshoot the recall is about "
        f"is missing; {describe(sc)}")


def test_crash_loop_is_throttled_and_the_hardened_warning_holds(scenario):
    """The same crash loop against the hardened build: past three connections
    a minute it refuses, raises EXCESSIVE_CONNECTIONS and stops advertising
    for a while; and its warning, from the drain it measures, tells the truth."""
    sc = scenario("hardened", soc=CRASH_LOOP_SOC)
    launches = sc.run_phone(*CRASH_LOOP, stop_when=lambda sc: sc.shut_down())

    assert sc.saw("[ble] excessive connections: refusing"), describe(sc)
    assert sc.saw("*** ALARM: EXCESSIVE_CONNECTIONS ***"), describe(sc)
    assert sc.saw("[ble] back-off over, advertising again"), describe(sc)
    # A refusal drops the link before the phone has read anything. A launch
    # dropped after reading status was cut off by something else: the pump
    # shutting its radio down at the cutoff (before_shutdown takes out one cut
    # off before it read status).
    refused = [l for l in before_shutdown(sc, launches)
               if l["outcome"] == "dropped_by_pump" and "status" not in l]
    assert refused, f"no launch was refused; {describe(sc)}"
    pump_refusals = sum("[ble] excessive connections: refusing" in l for l in sc.lines())
    assert len(refused) == pump_refusals, describe(sc)
    assert max(s["refused"] for s in sc.statuses()) == pump_refusals, describe(sc)

    assert sc.shut_down(), describe(sc)
    claimed, actual = warning_vs_truth(sc)
    assert claimed == pytest.approx(actual, rel=HONEST_WITHIN), (
        f"warned {claimed} s left, ran {actual} s; {describe(sc)}")


def test_low_battery_warning_is_honest_during_a_crash_loop(scenario):
    """The requirement the recall broke, against whichever build PUMP_FIRMWARE
    names: with an app crash-looping, the time left the pump claims when it
    raises LOW_BATTERY is no more than 20 % over the time it actually runs.
    Fails on the vulnerable build, passes on the hardened one. Skipped unless
    PUMP_FIRMWARE is set, so the suite stays green:

        PUMP_FIRMWARE=vulnerable test/ble/run_tests.sh -k honest   # fails
        PUMP_FIRMWARE=hardened   test/ble/run_tests.sh -k honest   # passes
    """
    build = os.environ.get("PUMP_FIRMWARE")
    if not build:
        pytest.skip("set PUMP_FIRMWARE=vulnerable or hardened")
    sc = scenario(build, soc=CRASH_LOOP_SOC)
    sc.run_phone(*CRASH_LOOP, stop_when=lambda sc: sc.shut_down())

    claimed, actual = warning_vs_truth(sc)
    assert claimed <= (1 + HONEST_WITHIN) * actual, (
        f"the pump warned {claimed} s of battery left, then ran {actual} s to its cutoff; "
        f"{describe(sc)}")
