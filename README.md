# Pico 2 W insulin pump

Firmware for a syringe-driver insulin pump on a Raspberry Pi Pico 2 W
(RP2350 + CYW43439), with a Bluetooth LE service a phone app talks to. It runs
in the [Emerson](.claude/skills/emerson-init) SoC emulator against models of the
pump's parts and its battery, so its behaviour can be tested without a bench.

The firmware exists to model one failure: FDA Class I recall
[Z-1609-2024](https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfRES/res.cfm?id=206914).
In that recall a pump's companion app crashed and was relaunched by the phone's
OS over and over. Each relaunch reconnected over Bluetooth, the radio traffic
drained the pump's battery, and the pump shut down, and stopped delivering
insulin, sooner than its battery indicator had led the user to expect.

So the firmware comes in two builds from one source:

| Build | Battery estimate | Connection policy |
| --- | --- | --- |
| `pump_vulnerable` | Time left = remaining charge ÷ a fixed **assumed** current (1.6 mA). Wrong as soon as the real draw is higher. | Accepts every connection, asks for a fast 7.5–30 ms interval, resends the **whole** history log on every connect. |
| `pump_hardened` | Time left from the drain **measured** over the last 30 s. | More than 3 connections in 60 s raises `EXCESSIVE_CONNECTIONS`, refuses the next and stops advertising for 30 s. Sends only history the phone hasn't acknowledged, then drops to a slow 100–200 ms interval with latency 4. |

They differ only through `PUMP_HARDENED`, in [firmware/ble.c](firmware/ble.c)
and [firmware/battery.c](firmware/battery.c).

## Hardware

| Part | Role | Interface |
| --- | --- | --- |
| TI DRV8825 | microstepping driver for the syringe lead screw | STEP `GP2`, DIR `GP3`, nFAULT `GP6` |
| Sensirion SLF3S-1300F | inline liquid flow sensor, the independent delivery check | I2C0 `0x08`, `GP4`/`GP5`, 100 kHz |
| Honeywell ABP (0–15 psi gauge) | line pressure, for occlusion detection | ADC1 / `GP27` |
| Infineon CYW43439 | Bluetooth LE (the Pico 2 W's on-board radio) | gSPI on `GP23`/`24`/`25`/`29` |
| Li-ion cell + USB | power, diode-ORed onto VSYS | VSYS/3 on ADC3 / `GP29` |

`GP29` is both the radio's SPI clock and the VSYS sense input, so
[firmware/hw.c](firmware/hw.c) reads VSYS inside `cyw43_thread_enter()`, the
way pico-examples' `power_status.c` does.

`clk_sys` runs from the 12 MHz crystal with the system PLL off
(`low_power_clocks()` in [firmware/main.c](firmware/main.c)). The pump does a
few milliseconds of work a minute, and the RP2350's current follows `clk_sys`
even while it sleeps.

The pin map lives in [firmware/hw.c](firmware/hw.c) and the mechanism and
battery constants in [firmware/config.h](firmware/config.h).
[.emerson/peripherals.yaml](.emerson/peripherals.yaml) describes the same
board to the emulator. Change one and change the other.

## Delivery

One microstep moves 0.5 µL, which is 50 mU of U-100 insulin. Every dose is a
whole number of steps.

- **Basal** is a burst of steps every 60 s, with the CPU asleep in between. The
  remainder that doesn't make a whole step carries to the next burst. At the
  default 6 U/h that's two steps a minute.
- **Bolus** runs at 100 steps/s (5 U/s), up to 25 U, one at a time.
- **Limits:** basal up to 10 U/h; a 300 U reservoir, with a warning under 20 U.
- **Verification:** a burst of at least 8 steps is checked against the flow
  sensor's integral, and `UNDER_DELIVERY` is raised below 80 % of what was
  commanded. Shorter bursts are too small for the sensor to resolve.

## Alarms

| Alarm | Raised by | Stops delivery |
| --- | --- | --- |
| `OCCLUSION` | line pressure ≥ 8 psi (clears at 7), 3 samples | yes |
| `PRESSURE_SENSOR_FAULT` | ABP output outside its 2.5–97.5 % diagnostic band | yes |
| `FLOW_SENSOR_LOST` | SLF3x NACK or bus timeout, 3 samples | no |
| `FLOW_CRC` | SLF3x checksum failures, 3 samples | no |
| `AIR_IN_LINE` | SLF3x air-in-line flag | yes |
| `HIGH_FLOW` | SLF3x high-flow flag | no |
| `DRIVER_FAULT` | DRV8825 nFAULT, 3 samples | yes |
| `UNDER_DELIVERY` | burst measured under 80 % of commanded | no |
| `LOW_BATTERY` | estimated time to cutoff under 120 s, 2 samples | no |
| `BATTERY_CUTOFF` | VSYS under 3.45 V on two readings: **shuts the pump down** | yes |
| `LOW_RESERVOIR` | under 20 U left | no |
| `EMPTY_RESERVOIR` | less than one step left | yes |
| `EXCESSIVE_CONNECTIONS` | hardened build only: connection storm | no |

Sensors are sampled while a burst runs (every 10 ms), not between bursts.

## Battery

[firmware/battery.c](firmware/battery.c) reads VSYS every 5 s and converts
it to a state of charge with a Li-ion open-circuit-voltage table (3.0 V empty,
4.2 V full). Below 3.45 V, about 5 %, the pump shuts down. It stops delivery,
logs it, and turns the radio off.

The cell in the emulator is deliberately tiny: 0.15 mAh (`PUMP_CELL_UAH`), so
a drain plays out in minutes instead of days. At the idle draw of about 1.4 mA
a full cell lasts about six minutes.

## Bluetooth service

The pump advertises as `PicoPump`, with one custom service defined in
[firmware/pump_service.gatt](firmware/pump_service.gatt). Its base UUID is
`7d1f0000-5a2c-4e6b-9c3e-2b8a41c0de00`:

| UUID suffix | Characteristic | Access |
| --- | --- | --- |
| `0002` | status: battery mV and %, flags, reservoir, alarms, basal rate, next log index, seconds of battery left (18 bytes) | read, notify |
| `0003` | basal rate, u16 mU/h | read, write |
| `0004` | bolus request, u16 mU | write |
| `0005` | history control point: `01 <u32 since>` sends records from `since`; `02 <u32 next>` acknowledges everything below `next` | write |
| `0006` | history data: 12-byte log records, then an end marker | notify |

Enabling notifications on `0006` starts a history sync. The vulnerable build
starts from record 0; the hardened build starts from the last acknowledged
record. The record format is in [firmware/pump.h](firmware/pump.h) and the
sync protocol is at the top of [firmware/ble.c](firmware/ble.c).

## Building

```sh
./build.sh            # both builds -> build/pump_vulnerable.bin, build/pump_hardened.bin
./build.sh --clean    # start over
./build.sh --debug    # -O0 with symbols
PUMP_DEFINES="PUMP_BASAL_INTERVAL_S=30;PUMP_CELL_UAH=100" ./build.sh   # override config.h
```

`build.sh` uses the SDK (2.3.1), RISC-V toolchain and CMake that the Raspberry
Pi Pico VS Code extension installs under `~/.pico-sdk`, so it works from any
shell. `PUMP_DEFINES` is a CMake cache variable, so an override sticks until
you pass it again.

## Running it in Emerson

```sh
emerson load          # once, if the emulator isn't up
emerson start         # after every rebuild
emerson ctl go
emerson ctl broker tty0        # the firmware's console
```

[.emerson/files.yaml](.emerson/files.yaml) picks which build a session boots
(`build/pump_vulnerable.bin` by default). The firmware has no console input.
It prints a status line every 5 s:

```
[pump] t=12s batt=4.162V 96% left=308s res=300.00U basal=6.00U/h steps=0 alarms=none ble=off conns=0 refused=0 build=vulnerable
```

The battery and USB are parts under `/world`:

```sh
emerson ctl action /world/battery get_status     # voltage, charge, current
emerson ctl action /world/battery set_soc 30     # jump to 30 %
emerson ctl action /world/battery get_consumption
emerson ctl action /board/3v3 get_consumption    # per consumer, including /board/cyw43439
emerson ctl action /world/usb restore            # plug USB in (outage to unplug)
```

Emerson runs this firmware at about real time (measured: 35 s of pump time in
36 s of wall clock), so a
scenario's "60 seconds" takes about a minute. Pump time is what counts; the
phone and the traffic view keep wall-clock time.

## Bluetooth in the emulator

The emulated CYW43439 has the pump's Bluetooth LE controller inside it, as
the chip does: BTstack brings it up at boot and the pump is advertising a
moment later, with nothing attached. On the same simulated air, on guest time,
the model also has a phone's controller with no host of its own. Its HCI is
the `ble_central` broker, as an H4 stream. The phone's host stack runs on the
host machine as [Bumble](https://github.com/google/bumble):

```
firmware (BTstack) ─gSPI─ CYW43439 model: pump controller ~ air ~ phone controller
   (in the emulator)                                                   │ ble_central broker
                                    tools/hci_bridge.py (emerson run) ─TCP 9000─ Bumble host: scripted phone (host)
```

- [tools/hci_bridge.py](tools/hci_bridge.py) runs under `emerson run` with only
  the standard library. It relays whole H4 packets between the broker and one
  TCP client.
- [tools/ble_host/](tools/ble_host) is a uv project pinned to Bumble 0.0.236.
  `run.sh` creates its venv on first use, which needs `uv` and Python 3.11 or
  later. [phone.py](tools/ble_host/phone.py) is the companion app: Bumble's
  host on the phone's controller. A phone may attach and detach as often as
  you like. Each one resets the phone's controller when it attaches, and the
  pump keeps advertising throughout.

### The scripted app

Each **launch** of the app does what a relaunch does on the phone: scan for
PicoPump, connect, ask for a 185-byte ATT MTU as iOS does, discover the
service, read status, and subscribe to history, which starts a sync. Then it
does one of four things:

- **Well-behaved launch:** waits for the end marker, acknowledges, and
  disconnects.
- **Crashing launch:** never acknowledges. It drops the link once the sync
  ends, or `--hold` seconds after that, as the OS does when it tears down a
  dead app's connection.
- **Staying launch:** the app left open on screen. It syncs and acknowledges,
  subscribes to status (the pump pushes it every battery sample, 5 s of pump
  time), reads it every `--poll` seconds, and hangs up `--for` seconds after
  connecting. `--basal U/h` sets the basal rate and `--bolus U` requests a
  bolus on each launch. A bolus really runs the stepper: it uses reservoir,
  logs history and draws motor current.
- **Bolus launch:** syncs and acknowledges, asks for one bolus of `--bolus`
  units (default 1), and stays connected until a status push shows the
  reservoir down by that much, or `--timeout` passes. It ends as
  `bolus_delivered`, `bolus_short` (an alarm cut it off) or `bolus_refused`
  (the pump's ATT error, such as `0x80`, not delivering). The amount it
  reports is the pump's own count, so a slipping lead screw still reads as
  delivered. The [delivery view](#watching-delivery) shows what really moved.

| Mode | What it is |
| --- | --- |
| `once` | one well-behaved launch |
| `periodic --every S` | a well-behaved app syncing every S seconds |
| `crash-loop --relaunch S` | the recall: a crashing launch, relaunched S seconds later, over and over |
| `stay --for S --poll P` | an app left open: connected S seconds a launch, polling status every P; `--every` repeats it |
| `bolus --bolus U` | one bolus of U units; `--launches N --every S` for more |

Every launch prints one line, for example
`launch 25 crash crashed connected 0.64s, 54 record(s) of 54 | batt 3978 mV 77% left=243s`.
A refused launch ends as `dropped_by_pump`. The run stops after `--launches`,
after `--duration`, or once the pump hasn't been seen for `--give-up` seconds.
The phone's times are wall-clock times, which run close to pump time.

[tools/ble_scenario.sh](tools/ble_scenario.sh) runs one scenario from start
to finish. It boots the build on a session of its own
([tools/session.py](tools/session.py)) and starts the bridge with `--console`.
It then runs the phone and shows the firmware's status lines alongside the
phone's launches. When the run ends, it stops the session:

```sh
tools/ble_scenario.sh vulnerable crash-loop --relaunch 3     # the recall
tools/ble_scenario.sh hardened   crash-loop --relaunch 3
tools/ble_scenario.sh vulnerable periodic --every 30         # a well-behaved app
tools/ble_scenario.sh hardened   stay --for 60 --poll 10 --basal 6.5   # an app left open
```

Logs go to `build/scenario/<time>-<build>/`:
- `bridge.log`: the whole firmware console
- `phone.log`
- `phone.jsonl`: one object per launch

The bridge takes the first free localhost port from `$PUMP_HCI_PORT` (default
9000) up. It skips busy ports because VS Code forwards ports on localhost, and
on one machine it held 9001–9005. A phone connecting to one of those reaches
VS Code instead of the pump. Start concurrent runs a few seconds apart, or give
each its own `PUMP_HCI_PORT`.

To drive the pieces by hand, use a freshly started session:

```sh
emerson ctl go
emerson run -p 9000 tools/hci_bridge.py --console    # terminal 1; -v logs every packet
tools/ble_host/run.sh phone crash-loop               # terminal 2
```

### A real phone

The emulated pump's air is simulated, so a real phone can't hear it.
[tools/ble_host/relay.py](tools/ble_host/relay.py) stands in between. It
advertises as `PicoPump` with the pump's service on the Mac's own Bluetooth,
through CoreBluetooth. It passes each read, write and subscription from the
phone on to the emulated pump, over the bridge, the way the scripted phone
talks to it. The pump's answers, ATT errors and notifications come back to the
phone. One command boots the pump and starts the bridge and the relay, until
Ctrl-C:

```sh
tools/ble_scenario.sh vulnerable relay      # logs: build/scenario/<time>-vulnerable/relay.log
```

It plugs in USB power first, because the cell would shut the pump down within
about six minutes. Set `PUMP_ON_BATTERY=1` to keep it on the cell. On the
phone, a generic Bluetooth app such as nRF Connect or LightBlue connects to
`PicoPump`. Values are little-endian, under service `7d1f0001-…`:

| To | Write to | Example |
| --- | --- | --- |
| set basal 6.5 U/h (6500 mU/h) | `…0003` | `64 19` |
| bolus 1 U (1000 mU) | `…0004` | `E8 03` |
| watch status | `…0002` | enable notifications |

The relay prints a line for each thing the phone does, such as
`phone wrote bolus 1.00 U: ok` or `refused 0x81 (one bolus at a time)`.

- CoreBluetooth doesn't tell a peripheral when a phone connects or
  disconnects. So the relay connects to the pump on the phone's first request,
  and hangs up `--idle` seconds (10) after the last one, once the phone has no
  subscriptions.
- If the pump drops the link, the phone stays connected to the Mac. Its next
  request reconnects and restores its subscriptions.
- The pump sees the relay's connection, not the phone's. Its radio draws the
  emulated link's current, whatever the phone's connection does.
- History records are split across notifications to fit the phone's ATT MTU.
- The terminal needs Bluetooth permission (System Settings › Privacy &
  Security › Bluetooth).

### Watching the traffic

`--view PORT` makes the bridge serve a live page of every packet it relays, in
both directions ([tools/ble_view.py](tools/ble_view.py)). That is the phone's
side of the link: its HCI commands and events, and the pump's data as the
phone sends and receives it. The pump's own radio isn't on the bridge, so the
bridge also asks the radio model for its state twice a second
(`get_radio_power`): the Link tile and the advertising lane show what the
pump's radio is doing, and what it draws, even with no phone attached. The page decodes HCI,
L2CAP signaling and ATT, and names the pump's characteristics from the
generated GATT header, so a history sync reads as "Notification: history, 12
records". It shows a timeline (advertising, each connection, packets each way,
bytes per second), one row per connection (interval, MTU, history records sent,
and which side hung up), and a filterable packet log. Click a connection to see
only its packets.

`tools/ble_scenario.sh` always serves it, on the first free localhost port
from 8078, and prints `traffic view on http://localhost:<port>`, in relay runs
too. `PUMP_BLE_VIEW=<port>` picks the port. It also makes the scenario wait for
Enter after the phone is done, so the page stays up. `PUMP_BLE_VIEW=off` runs
without the page.

```sh
tools/ble_scenario.sh vulnerable crash-loop --relaunch 3                       # then open the address it prints
PUMP_BLE_VIEW=8078 tools/ble_scenario.sh vulnerable crash-loop --relaunch 3    # on 8078, kept up at the end
emerson run -p 9000 -p 8078 tools/hci_bridge.py --console --view 8078          # by hand
```

Apart from the radio's state, the view only sees what
crosses the bridge, so its times are the bridge's wall clock (close to pump
time), and the current the radio draws is in the battery view.

The radio model takes its current from the HCI: about 0.16 mA idle, 0.34 mA
advertising at 500 ms, and 2.3 mA connected at 30 ms.
`emerson ctl action /board/cyw43439 get_radio_power` shows it.

Between GATT operations a connection crosses no HCI at all: the controllers
keep the link alive with an empty packet every connection interval by
themselves. The view shows a connection bar with no ticks, while the radio
still draws its connected current.

### Watching the battery

[.emerson/views/battery.html](.emerson/views/battery.html) is an Emerson view:
Franklin (`http://localhost:10314`) lists it as *Pump Battery* under the open
session's views and runs it against that session, with nothing else to start.
Twice a second it reads the cell (`/world/battery`: voltage, open-circuit
voltage, current, state of charge), USB, VSYS and the charger's status, and
puts them next to what the firmware's `[pump]` status lines on tty0 say it
thinks: its VSYS reading, its % and its `left=`. The gap between the two `left`
curves is the recall. The charts show the last minute of pump time, marked with
alarms, Bluetooth connections and boluses. Its buttons set the
state of charge, plug and unplug USB, and set the charger's current.
To open it on a session that Franklin isn't showing (one `ble_scenario.sh`
started), go to
`http://localhost:10314/views/rp2350w/<token>/workspace/battery.html`.

### Watching delivery

[.emerson/views/pump.html](.emerson/views/pump.html) is the Emerson view of the
delivery mechanism, the way the battery view is for the cell: Franklin lists it
as *Pump Delivery*. Four times a second it
reads the models: the plunger's displacement and flow (`/world/syringe`), the
STEP pulses the DRV8825 counted and the microsteps it lost to slip, line
pressure, and the flow sensor's air flag. It puts them next to what the
firmware's console says: reservoir, basal rate, each burst's flow-sensor
integral, bolus requests, and alarms. The charts show the last minute of pump
time, the same minute as the battery view's.

The two views are meant to be open together, so neither repeats the other. The
wall and pump clocks, the build, the Bluetooth link state, active alarms, the
event list and the console are only on this one. The pump clock is the
emulated pump's time, the seconds on every chart. The wall clock is the real
seconds the session has spent running, pauses left out, so the gap between the
two is how far the emulator is from real time. Emerson keeps no record of
pauses, so a view opened part-way starts its wall clock from the pump clock and
marks it `~`, a few seconds low because booting runs slower than real time. Open
the view before the session first runs to count from zero, to within about a
second per pause.

- **Mechanism:** the syringe drawn at the model's plunger position, with the
  faults in force (clamp, bubble, nFAULT, slip) marked on it.
- **Insulin delivered, cumulative:** what was prescribed (basal rate × time,
  plus boluses asked for), the STEP pulses the firmware sent, how far the
  plunger moved, and what the flow sensor measured. Slip pulls the plunger
  under the pulses. An alarm that stops delivery, or a shutdown, flattens all
  three while the prescription keeps climbing.
- **Line pressure** against the 8 psi alarm and 7 psi clear thresholds, the
  model's **flow**, an **alarm** timeline, and a **burst table**: commanded vs
  measured, with the ≥ 8-step, 80 % check the firmware applies.
- **Fault buttons:** occlude the line, open or short the pressure sensor's
  output, add air, latch a driver fault, slip the lead screw, corrupt the flow
  sensor's CRCs.

Boluses come over Bluetooth, so run it with a scenario. `PUMP_VIEW=1` prints
the view's address on the scenario's session and waits for Enter before the
phone runs:

```sh
PUMP_VIEW=1 tools/ble_scenario.sh vulnerable bolus --bolus 3 --launches 4 --every 20
# open the address it prints, press Enter; before a launch, press "1 in 4" (slip) or "Occlude"
```

At 4× a second the view misses a basal burst's flow (2 steps, about 20 ms), so
the delivery chart is cumulative and the burst table comes from the firmware's
console. The occluded line holds its pressure between boluses: a 2 U bolus
into it reaches about 4 psi, under the 8 psi threshold, and the next one trips
`OCCLUSION` part-way and is cut short.

### When a view's data stops

All three pages (battery, traffic and delivery) say so when their data stops
arriving, instead of freezing on the last picture. A red banner, a dimmed
page and a ⚠ in the tab title mean one of two things:

- **The viewer isn't answering.** Its process was stopped, or it exited
  because its session went away. The battery and delivery viewers exit about
  5 s after losing the session, and the bridge exits at once. The banner gives
  the command that starts that viewer again. The page reconnects by itself
  once it's back, so there's no need to reload it.
- **The viewer is up, but its reads of the emulator have stopped.** The
  banner shows the error.

A grey banner is a note, not a failure: the session is paused, or (on the
traffic view) no phone is attached to the bridge. The pages load the banner
from [tools/feed_watch.js](tools/feed_watch.js). Each server reports how
fresh its data is through [tools/feed_watch.py](tools/feed_watch.py).

## Tests

There are two suites. The firmware suite runs in the emulator's container. The
Bluetooth suite runs on the host, where Bumble is:

```sh
test/run_tests.sh               # firmware: both builds, 4 sessions in parallel
test/run_tests.sh -k cutoff     # anything after goes to pytest
test/ble/run_tests.sh           # Bluetooth: about 5 minutes, 4 workers
```

Each test in either suite gets fresh sessions of its own and stops only the
sessions it started.

### Firmware suite

It runs under `emerson run`. A test boots either build by writing that build's
image into flash before the core starts, so `files.yaml` doesn't need editing.

[test/test_smoke.py](test/test_smoke.py) covers, for both builds:

- boot and the first status line
- the first basal burst, checked against the stepper and syringe models
- the battery reading against the cell
- the low-battery warning
- shutdown at the cutoff

### Bluetooth suite

[test/ble/scenario.py](test/ble/scenario.py) assembles the same pieces as
`tools/ble_scenario.sh` for each test:
- a session, optionally with the cell part-charged (`tools/session.py start --soc`)
- the HCI bridge with the firmware's console
- the scripted phone, run to completion or in the background while the test acts

A test can also move the battery, USB and charger mid-run with
`Scenario.action`, which runs `emerson ctl --session <token> action ...` on
the test's own session (`set_soc`, `plug_usb` and `unplug_usb` wrap the
common ones).

It keeps `bridge.log`, `phone.log` and `phone.jsonl` under the test's
`tmp_path`, and a failing assertion names that directory. Each pytest-xdist
worker takes bridge ports from a range of its own, starting at
`$PUMP_HCI_PORT` (default 9000).

[test/ble/test_recall.py](test/ble/test_recall.py) uses the pump's claim when
it raises `LOW_BATTERY` (`left=`) as the measure of "sooner than expected". It
compares that claim with the time the pump actually ran from there to its
cutoff.

| Test | Build | Checks |
| --- | --- | --- |
| `test_well_behaved_app` | both | Three syncs, no alarms, no refusals. Vulnerable resends the whole log at a ≤30 ms interval with no latency. Hardened sends only unacknowledged records, then moves to 200 ms with latency 4. |
| `..._drains_the_vulnerable_pump_sooner_than_it_warns` | vulnerable | The recall. A crash loop from 60 % charge, each launch connected 2 s past its sync (`--hold 2`): every relaunch is accepted and sent the whole log. The pump shuts down, and its claim at `LOW_BATTERY` is at least 1.3× the time it actually had. |
| `..._is_throttled_and_the_hardened_warning_holds` | hardened | The same loop gets refused, raises `EXCESSIVE_CONNECTIONS`, and the pump pauses advertising. Its claim at `LOW_BATTERY` is within 20 % of the truth. |
| `test_low_battery_warning_is_honest_during_a_crash_loop` | `$PUMP_FIRMWARE` | The requirement alone, against the build that variable names: under the same loop, the claim at `LOW_BATTERY` is no more than 20 % over the truth. It fails on vulnerable and passes on hardened. Skipped when `PUMP_FIRMWARE` is unset. Run it with `PUMP_FIRMWARE=vulnerable test/ble/run_tests.sh -k honest`. |

[test/ble/test_battery_edges.py](test/ble/test_battery_edges.py) keeps a phone
connected with status notifications on (`phone.py stay`, which prints a
`[phone] status push:` line whenever the alarms change) while the test moves
the battery. Both tests run against both builds:

| Test | Checks |
| --- | --- |
| `test_the_app_is_warned_then_loses_the_pump_at_cutoff` | At 30 % the phone gets `LOW_BATTERY` in a status push. At 6 % the cell drains through the cutoff: the pump shuts down, drops the link and stops advertising, so a fresh scan finds nothing. The phone never gets a push with `BATTERY_CUTOFF`. |
| `test_plugging_in_usb_clears_the_warning` | At 30 % the phone gets `LOW_BATTERY`. Plugging USB in clears it on the console and in the next push, with the phone still connected. |

The cutoff test starts at 6 %, just above the cutoff, not below it. At 3 % the
vulnerable build's fast connection interval empties the 0.15 mAh cell between
two battery samples, and the board browns out before the firmware reads a
voltage under the cutoff.

For reference, the measured ratios of claim to truth, over four runs each:
- vulnerable, this crash loop: 1.66–1.69× (claimed 108–110 s, ran 65 s)
- hardened, the same loop: 0.87× (claimed 109 s, ran 125 s)

With the hold, each launch stays connected about 2.8 s, and the crash loop
gets through about 17 launches from 60 % to the cutoff.
