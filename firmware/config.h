/* Build configuration of the insulin-pump firmware. Every value is overridable on the compiler
 * command line (CMake passes the PUMP_* cache variables through), so a test can shorten a clock
 * without editing the source. The two builds (vulnerable / hardened) differ only through
 * PUMP_HARDENED, which `ble.c` and `battery.c` branch on. */
#ifndef PUMP_CONFIG_H
#define PUMP_CONFIG_H

/* 0: the vulnerable build, 1: the hardened one. */
#ifndef PUMP_HARDENED
#define PUMP_HARDENED 0
#endif

/* ---- Insulin units.
 * U-100 insulin is 100 units per millilitre (the standard U-100 concentration), so one microlitre
 * is 0.1 U = 100 mU. Every dose in this firmware is an integer number of milli-units (mU). */
#define PUMP_MU_PER_UL 100u

/* One DRV8825 microstep pushes the plunger this many nanolitres: peripherals.yaml's
 * `ul_per_microstep: 0.5` (a 10 mL barrel's 198.5 mm^2 x an 8 mm lead screw / (200 steps x 16
 * microsteps)). At U-100 that is 50 mU, 0.05 U: the smallest bolus increment pumps advertise. */
#define PUMP_NL_PER_STEP 500u
#define PUMP_MU_PER_STEP (PUMP_NL_PER_STEP * PUMP_MU_PER_UL / 1000u)

/* ---- Delivery. */
/* Basal is delivered as a short burst of steps every interval, and the CPU sleeps in between. Real
 * pumps deliver every few minutes; this demo's default is one minute so a scaled cell sees several. */
#ifndef PUMP_BASAL_INTERVAL_S
#define PUMP_BASAL_INTERVAL_S 60u
#endif
/* The basal rate at boot, mU per hour (6 U/h: 0.1 U = 2 steps a minute). A central can write it. */
#ifndef PUMP_BASAL_DEFAULT_MU_PER_H
#define PUMP_BASAL_DEFAULT_MU_PER_H 6000u
#endif
#define PUMP_BASAL_MAX_MU_PER_H 10000u
#define PUMP_BOLUS_MAX_MU 25000u
/* A 3 mL cartridge, in mU (300 U at U-100). */
#ifndef PUMP_RESERVOIR_MU
#define PUMP_RESERVOIR_MU 300000u
#endif
#define PUMP_LOW_RESERVOIR_MU 20000u
/* One step every PUMP_TICK_MS while a job runs: 100 steps/s, 50 mU x 100 = 5 U/s. */
#define PUMP_TICK_MS 10u
/* After the last step, keep sampling this many ticks: the flow sensor's reading follows the
 * plunger with a ~50 ms response time (peripherals.yaml's syringe), so its tail is still volume. */
#define PUMP_TAIL_TICKS 30u

/* ---- Sensing (ported from rp2350-pico2-infusion-pump-demo/firmware/main.c). */
#define PUMP_ALARM_DEBOUNCE 3u
/* ABP 0-15 psi gage: code = (0.8 P / 15 + 0.10) x 4095. 8 psi raises, 7 psi clears. */
#define PUMP_ABP_ALARM_CODE 2157u
#define PUMP_ABP_CLEAR_CODE 1938u
/* The ABP's own diagnostic band: 2.5 % to 97.5 % of full scale. */
#define PUMP_ABP_VALID_MIN 102u
#define PUMP_ABP_VALID_MAX 3993u
/* A burst of at least this many steps is verified against the flow sensor's integral, and found
 * short below this share of what was commanded. A healthy burst integrates to about 90 % (the
 * 10 ms poll misses the rise just after each step; the sensor's tail is cut after two response
 * times), a plunger dropping one step in four to 70 %: 80 % sits between. */
#define PUMP_VERIFY_MIN_STEPS 8u
#define PUMP_VERIFY_PERCENT 80u

/* ---- Battery. */
/* The pack's rated capacity in microamp-hours: emerson.yaml's `capacity_mah: 0.15`. */
#ifndef PUMP_CELL_UAH
#define PUMP_CELL_UAH 150u
#endif
#ifndef PUMP_BATT_PERIOD_S
#define PUMP_BATT_PERIOD_S 5u
#endif
/* Shut down when VSYS falls below this (about 5 % on the Li-ion curve), debounced. */
#ifndef PUMP_CUTOFF_MV
#define PUMP_CUTOFF_MV 3450u
#endif
/* Warn when the estimated time to the cutoff drops below this many seconds. */
#ifndef PUMP_LOW_BATT_WARN_S
#define PUMP_LOW_BATT_WARN_S 120u
#endif
/* The vulnerable build's fixed assumption of the pump's average current, microamps: the idle
 * (advertising, asleep between jobs) battery current measured on this board. */
#ifndef PUMP_NOMINAL_UA
#define PUMP_NOMINAL_UA 1600u
#endif
/* The hardened build measures the drain over this many seconds of samples (at least). */
#ifndef PUMP_DRAIN_WINDOW_S
#define PUMP_DRAIN_WINDOW_S 30u
#endif

/* ---- History log. */
#define PUMP_LOG_RECORDS 256u
#define PUMP_RECORD_BYTES 12u

/* ---- Bluetooth. */
/* Advertising interval, 0.625 ms units: 800 = 500 ms, as the stock example. */
#define PUMP_ADV_INTERVAL 800u
/* Connection parameters, 1.25 ms units (Core 5.4 Vol 4 Part E 7.8.12). Vulnerable: 7.5-30 ms,
 * latency 0, 6 s supervision. Hardened, once synced: 100-200 ms, latency 4. */
#define PUMP_FAST_INTERVAL_MIN 6u
#define PUMP_FAST_INTERVAL_MAX 24u
#define PUMP_FAST_LATENCY 0u
#define PUMP_SLOW_INTERVAL_MIN 80u
#define PUMP_SLOW_INTERVAL_MAX 160u
#define PUMP_SLOW_LATENCY 4u
#define PUMP_SUPERVISION_TIMEOUT 600u
/* Hardened: more than this many connections inside the window is excessive; advertising stops for
 * the back-off, and the alarm holds until a window passes quietly. */
#ifndef PUMP_HARDEN_MAX_CONNECTIONS
#define PUMP_HARDEN_MAX_CONNECTIONS 3u
#endif
#ifndef PUMP_HARDEN_WINDOW_S
#define PUMP_HARDEN_WINDOW_S 60u
#endif
#ifndef PUMP_HARDEN_BACKOFF_S
#define PUMP_HARDEN_BACKOFF_S 30u
#endif

#endif
