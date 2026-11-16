# Pico 2 W insulin pump

Firmware for a syringe-driver insulin pump on a Raspberry Pi Pico 2 W
(RP2350 + CYW43439), with a Bluetooth LE service a phone app talks to. It runs
in the [Emerson](.claude/skills/emerson) SoC emulator against models of the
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
- **Bolus** runs at 100 steps/s (0.5 U/s), up to 25 U, one at a time.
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

**Bluetooth needs a controller.** The emulated CYW43439 hands the stack's HCI
traffic to the `hci` broker, and nothing answers there yet. The patch
downloads, but the stack never comes up and the status line shows `ble=off`.
Driving the pump from a central, whether a scripted one or a real phone
through a USB dongle, means attaching a controller to that broker. That's the
next piece of work, and it's what the recall scenario needs.

Emerson runs this firmware at about 0.6× real time, so a scenario's "60
seconds" takes about 100 on the wall clock.

## Tests

```sh
test/run_tests.sh               # both builds, 4 sessions in parallel
test/run_tests.sh -k cutoff     # anything after goes to pytest
```

The suite runs under `emerson run`, and each test gets a fresh session of
its own. A test boots either build by writing that build's image into flash
before the core starts, so `files.yaml` doesn't need editing. Each test stops
only the session it started.

[test/test_smoke.py](test/test_smoke.py) covers, for both builds:

- boot and the first status line
- the first basal burst, checked against the stepper and syringe models
- the battery reading against the cell
- the low-battery warning
- shutdown at the cutoff

Nothing over Bluetooth is tested yet, so neither is the behaviour where the
two builds differ.
