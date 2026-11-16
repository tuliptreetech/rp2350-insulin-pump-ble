/* The battery monitor: VSYS through ADC3 (hw.c), a voltage-to-charge table, and the low-battery
 * warning. This is where the two builds differ in their estimate of the time left:
 *
 *   vulnerable: remaining capacity (charge above the cutoff, from the table) divided by a fixed
 *               nominal current, PUMP_NOMINAL_UA. The quotient is right only while the pump draws
 *               what the designer assumed; at a higher draw (a radio that is connecting over and
 *               over) the time left is shorter than the warning said.
 *   hardened:   the drain rate measured from the charge slope over PUMP_DRAIN_WINDOW_S of samples,
 *               so the time left follows the draw the pump actually has. */
#include <stdio.h>

#include "pico/stdlib.h"

#include "pump.h"

/* Open-circuit voltage against state of charge for a graphite / LCO-NMC lithium-ion cell, the
 * cell chemistry the board's cell is (3.0 V empty to 4.2 V full): the rest-voltage curve every
 * Li-ion fuel-gauge note shows, as crates/emerson-components/power/src/battery.rs's LI_ION_OCV,
 * whose doc cites it. (permille, mV) */
static const uint16_t OCV[][2] = {
    {0, 3000},   {50, 3450},  {100, 3550}, {200, 3650}, {300, 3700}, {400, 3750},
    {500, 3790}, {600, 3850}, {700, 3920}, {800, 4000}, {900, 4080}, {1000, 4200},
};
#define OCV_POINTS (sizeof OCV / sizeof OCV[0])

static uint16_t soc_permille(uint32_t mv) {
    if (mv <= OCV[0][1])
        return 0;
    for (unsigned i = 1; i < OCV_POINTS; i++) {
        if (mv <= OCV[i][1]) {
            uint32_t dv = OCV[i][1] - OCV[i - 1][1];
            uint32_t ds = OCV[i][0] - OCV[i - 1][0];
            return (uint16_t)(OCV[i - 1][0] + (mv - OCV[i - 1][1]) * ds / dv);
        }
    }
    return 1000;
}

#define HISTORY 40u
static struct {
    uint32_t t_s;
    uint16_t soc;
} hist[HISTORY];
static unsigned hist_n;

static uint16_t last_mv;
static uint16_t last_soc;
static uint32_t seconds_left = 65535;
static bool cutoff_reached;
static uint32_t low_count;

uint16_t battery_mv(void) {
    return last_mv;
}

uint8_t battery_percent(void) {
    return (uint8_t)(last_soc / 10);
}

uint16_t battery_seconds_left(void) {
    return seconds_left > 65535 ? 65535 : (uint16_t)seconds_left;
}

bool battery_cutoff(void) {
    return cutoff_reached;
}

/* Time to the cutoff at the nominal current. */
static uint32_t left_at_nominal(uint32_t above_permille) {
    uint64_t uah = (uint64_t)above_permille * PUMP_CELL_UAH / 1000u;
    return (uint32_t)(uah * 3600u / PUMP_NOMINAL_UA);
}

#if PUMP_HARDENED /* only the hardened build measures the drain */
/* Time to the cutoff at the drain measured over the window, or 0 if there is no usable window. */
static uint32_t left_at_measured(uint32_t above_permille, uint32_t now_s) {
    /* The newest sample at least PUMP_DRAIN_WINDOW_S old. */
    for (int i = (int)hist_n - 1; i >= 0; i--) {
        uint32_t age = now_s - hist[i].t_s;
        if (age < PUMP_DRAIN_WINDOW_S)
            continue;
        if (hist[i].soc <= last_soc)
            return 0; /* not draining by the table's resolution */
        uint64_t drop = hist[i].soc - last_soc;
        return (uint32_t)((uint64_t)above_permille * age / drop);
    }
    return 0;
}
#endif

void battery_init(void) {
    hist_n = 0;
}

void battery_sample(void) {
    uint32_t mv = hw_vsys_mv();
    uint32_t now_s = pump_time_s();
    last_mv = (uint16_t)mv;
    last_soc = soc_permille(mv);

    /* The cutoff: a second reading must agree, so one bad conversion cannot stop the pump. */
    if (mv < PUMP_CUTOFF_MV && hw_vsys_mv() < PUMP_CUTOFF_MV) {
        cutoff_reached = true;
        pump_alarm_set(ALARM_BATTERY_CUTOFF, true);
        pump_shutdown("battery below the cutoff");
        return;
    }

    uint16_t cut = soc_permille(PUMP_CUTOFF_MV);
    uint32_t above = last_soc > cut ? last_soc - cut : 0;
    uint32_t nominal = left_at_nominal(above);
#if PUMP_HARDENED
    uint32_t measured = left_at_measured(above, now_s);
    seconds_left = measured ? measured : nominal;
#else
    seconds_left = nominal;
#endif

    if (hist_n == HISTORY) {
        for (unsigned i = 1; i < HISTORY; i++)
            hist[i - 1] = hist[i];
        hist_n--;
    }
    hist[hist_n].t_s = now_s;
    hist[hist_n].soc = last_soc;
    hist_n++;

    /* Warn once the estimate is under the threshold on two samples running; clear it with
     * hysteresis (25 % over). */
    bool raised = (pump_alarms() >> ALARM_LOW_BATTERY) & 1u;
    if (!raised && seconds_left < PUMP_LOW_BATT_WARN_S) {
        if (++low_count >= 2)
            pump_alarm_set(ALARM_LOW_BATTERY, true);
    } else {
        low_count = 0;
        if (raised && seconds_left > PUMP_LOW_BATT_WARN_S * 5 / 4)
            pump_alarm_set(ALARM_LOW_BATTERY, false);
    }
}
