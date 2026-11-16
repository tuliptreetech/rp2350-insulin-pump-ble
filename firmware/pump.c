/* Delivery, alarms and the history log.
 *
 * Basal is a burst of steps every PUMP_BASAL_INTERVAL_S; a bolus is a longer burst on request. A
 * "job" runs on a PUMP_TICK_MS timer (one step and one sensor sample per tick) and the CPU sleeps
 * in between jobs: the run loop is the async context's (main.c), which waits in a wfi.
 *
 * Alarm logic is rp2350-pico2-infusion-pump-demo/firmware/main.c's, adapted to a duty cycle: that
 * firmware steps and samples continuously, so its under-delivery check compares the flow to the
 * commanded rate; a basal burst here is a few steps, shorter than the sensor's 50 ms response, so
 * the flow is integrated over the burst and its 300 ms tail and compared to the volume commanded.
 * Only a burst of at least PUMP_VERIFY_MIN_STEPS steps (0.4 U) is verified: a one- or two-step
 * burst leaves the sensor's reading too small and too brief to tell a healthy dose from a short
 * one, so at the default basal (two steps a minute) only boluses and long basal bursts are. */
#include <stdio.h>
#include <string.h>

#include "btstack.h"
#include "pico/stdlib.h"

#include "pump.h"

#define INHIBIT_MASK                                                                         \
    ((1u << ALARM_OCCLUSION) | (1u << ALARM_PRESSURE_SENSOR) | (1u << ALARM_DRIVER_FAULT) | \
     (1u << ALARM_AIR_IN_LINE) | (1u << ALARM_EMPTY_RESERVOIR) | (1u << ALARM_BATTERY_CUTOFF))

static const char *const ALARM_NAMES[ALARM_COUNT] = {
    "OCCLUSION",      "PRESSURE_SENSOR_FAULT", "FLOW_SENSOR_LOST", "FLOW_CRC",
    "AIR_IN_LINE",    "HIGH_FLOW",             "DRIVER_FAULT",     "UNDER_DELIVERY",
    "LOW_BATTERY",    "BATTERY_CUTOFF",        "LOW_RESERVOIR",    "EMPTY_RESERVOIR",
    "EXCESSIVE_CONNECTIONS",
};

/* ---- History log: a ring of PUMP_LOG_RECORDS records, indexed by an ever-increasing seq. */
static uint8_t log_ring[PUMP_LOG_RECORDS][PUMP_RECORD_BYTES];
static uint32_t log_seq;

uint32_t pump_time_s(void) {
    return to_ms_since_boot(get_absolute_time()) / 1000u;
}

static void put_le32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

void pump_log(uint8_t type, uint8_t aux, uint16_t value) {
    uint8_t *r = log_ring[log_seq % PUMP_LOG_RECORDS];
    put_le32(&r[0], log_seq);
    put_le32(&r[4], pump_time_s());
    r[8] = type;
    r[9] = aux;
    r[10] = (uint8_t)value;
    r[11] = (uint8_t)(value >> 8);
    log_seq++;
}

uint32_t pump_log_next(void) {
    return log_seq;
}

uint32_t pump_log_first(void) {
    return log_seq > PUMP_LOG_RECORDS ? log_seq - PUMP_LOG_RECORDS : 0;
}

bool pump_log_get(uint32_t index, uint8_t out[PUMP_RECORD_BYTES]) {
    if (index < pump_log_first() || index >= log_seq)
        return false;
    memcpy(out, log_ring[index % PUMP_LOG_RECORDS], PUMP_RECORD_BYTES);
    return true;
}

/* ---- Alarms. */
static uint32_t alarms;

uint32_t pump_alarms(void) {
    return alarms;
}

void pump_alarm_set(unsigned bit, bool on) {
    bool was = (alarms >> bit) & 1u;
    if (was == on)
        return;
    if (on)
        alarms |= 1u << bit;
    else
        alarms &= ~(1u << bit);
    printf(on ? "*** ALARM: %s ***\n" : "--- cleared: %s ---\n", ALARM_NAMES[bit]);
    pump_log(on ? REC_ALARM_RAISED : REC_ALARM_CLEARED, 0, (uint16_t)bit);
}

bool pump_inhibited(void) {
    return (alarms & INHIBIT_MASK) != 0;
}

/* Debounce: `raised` only flips once PUMP_ALARM_DEBOUNCE consecutive samples agree. */
static bool debounce(bool condition, bool raised, uint32_t *count) {
    if (condition == raised) {
        *count = 0;
        return raised;
    }
    if (++*count >= PUMP_ALARM_DEBOUNCE) {
        *count = 0;
        return condition;
    }
    return raised;
}

/* ---- State. */
static uint32_t reservoir_mu = PUMP_RESERVOIR_MU;
static uint32_t basal_mu_per_h = PUMP_BASAL_DEFAULT_MU_PER_H;
static uint64_t basal_acc; /* mU x seconds / hour, carried between bursts */
static uint32_t steps_total;
static bool stopped;
static bool flow_started;

uint32_t pump_reservoir_mu(void) {
    return reservoir_mu;
}

uint32_t pump_basal_mu_per_h(void) {
    return basal_mu_per_h;
}

bool pump_stopped(void) {
    return stopped;
}

bool pump_set_basal(uint32_t mu_per_h) {
    if (mu_per_h > PUMP_BASAL_MAX_MU_PER_H)
        return false;
    basal_mu_per_h = mu_per_h;
    pump_log(REC_BASAL_RATE, 0, (uint16_t)mu_per_h);
    printf("[pump] basal rate set to %u mU/h\n", (unsigned)mu_per_h);
    return true;
}

/* ---- Jobs. */
enum { JOB_NONE, JOB_BASAL, JOB_BOLUS, JOB_CHECK };
static struct {
    int kind;
    uint32_t steps_left, steps_done;
    uint32_t tail;
    int64_t measured_nl;
    bool cut_short;
    uint32_t last_sample_us;
} job;

static btstack_timer_source_t tick_timer;
static uint32_t next_basal_ms, next_batt_ms;
static uint32_t bolus_steps_pending;

/* Sensor debounce state. */
static uint32_t occlusion_count, pressure_hw_count, driver_count, lost_count, crc_count;

bool pump_delivering(void) {
    return job.kind == JOB_BASAL || job.kind == JOB_BOLUS;
}

static void sample_sensors(void) {
    uint32_t now_us = time_us_32();
    uint32_t dt_us = job.last_sample_us ? now_us - job.last_sample_us : PUMP_TICK_MS * 1000u;
    job.last_sample_us = now_us;

    /* DRV8825's one output pin (nFAULT). */
    bool fault = hw_driver_faulted();
    pump_alarm_set(ALARM_DRIVER_FAULT,
                   debounce(fault, (alarms >> ALARM_DRIVER_FAULT) & 1u, &driver_count));

    /* SLF3S-1300F: presence, checksum, then the flags word. */
    int32_t flow = 0;
    uint16_t flags = 0;
    int status = hw_flow_read(&flow, &flags);
    if (status == FLOW_ABSENT) {
        if (++lost_count >= PUMP_ALARM_DEBOUNCE)
            pump_alarm_set(ALARM_FLOW_SENSOR_LOST, true);
        flow_started = false;
    } else {
        lost_count = 0;
        pump_alarm_set(ALARM_FLOW_SENSOR_LOST, false);
        if (status == FLOW_IDLE)
            flow_started = hw_flow_start(); /* power-cycled: told to measure again */
    }
    if (status == FLOW_CRC) {
        if (++crc_count >= PUMP_ALARM_DEBOUNCE)
            pump_alarm_set(ALARM_FLOW_CRC, true);
    } else if (status == FLOW_OK) {
        crc_count = 0;
        pump_alarm_set(ALARM_FLOW_CRC, false);
        pump_alarm_set(ALARM_AIR_IN_LINE, flags & (1u << 0));
        pump_alarm_set(ALARM_HIGH_FLOW, flags & (1u << 1));
        /* uL/min x us / 60e6 us/min = uL; x 1000 = nL. */
        if (pump_delivering())
            job.measured_nl += (int64_t)flow * dt_us / 60000;
    }

    /* ABP pressure: is it a pressure at all, then is it over the occlusion threshold. */
    uint32_t code = hw_pressure_code();
    bool hw_fault = code < PUMP_ABP_VALID_MIN || code > PUMP_ABP_VALID_MAX;
    pump_alarm_set(ALARM_PRESSURE_SENSOR,
                   debounce(hw_fault, (alarms >> ALARM_PRESSURE_SENSOR) & 1u, &pressure_hw_count));
    if (!hw_fault) {
        bool raised = (alarms >> ALARM_OCCLUSION) & 1u;
        bool occluded = raised ? code >= PUMP_ABP_CLEAR_CODE : code >= PUMP_ABP_ALARM_CODE;
        pump_alarm_set(ALARM_OCCLUSION, debounce(occluded, raised, &occlusion_count));
    }
}

static void job_start(int kind, uint32_t steps) {
    memset(&job, 0, sizeof job);
    job.kind = kind;
    job.steps_left = steps;
    job.tail = steps ? PUMP_TAIL_TICKS : PUMP_ALARM_DEBOUNCE - 1;
}

static void job_finish(void) {
    uint32_t mu = job.steps_done * PUMP_MU_PER_STEP;
    if (job.kind == JOB_BASAL && job.steps_done)
        pump_log(REC_BASAL, (uint8_t)job.steps_done, (uint16_t)mu);
    if (job.kind == JOB_BOLUS)
        pump_log(REC_BOLUS, job.cut_short, (uint16_t)mu);
    if (job.steps_done) {
        printf("[pump] %s: %u steps, %u mU delivered, flow sensor integrated %d nL\n",
               job.kind == JOB_BOLUS ? "bolus" : "basal", (unsigned)job.steps_done, (unsigned)mu,
               (int)job.measured_nl);
        /* Verify a burst long enough to measure (see the file comment): a healthy one reads about
         * 90 % of what was commanded, and a plunger dropping one step in four 75 % of that. A
         * burst cut short, or read by a sensor known to be absent or garbled, proves nothing. */
        if (job.steps_done >= PUMP_VERIFY_MIN_STEPS && !job.cut_short &&
            !((alarms >> ALARM_FLOW_SENSOR_LOST) & 1u) && !((alarms >> ALARM_FLOW_CRC) & 1u)) {
            int64_t commanded_nl = (int64_t)job.steps_done * PUMP_NL_PER_STEP;
            pump_alarm_set(ALARM_UNDER_DELIVERY, job.measured_nl * 100 < commanded_nl * PUMP_VERIFY_PERCENT);
        }
    }
    job.kind = JOB_NONE;
}

static void job_tick(void) {
    if (job.steps_left && !pump_inhibited() && reservoir_mu >= PUMP_MU_PER_STEP) {
        hw_step();
        job.steps_left--;
        job.steps_done++;
        steps_total++;
        reservoir_mu -= PUMP_MU_PER_STEP;
        if (reservoir_mu < PUMP_LOW_RESERVOIR_MU)
            pump_alarm_set(ALARM_LOW_RESERVOIR, true);
        if (reservoir_mu < PUMP_MU_PER_STEP)
            pump_alarm_set(ALARM_EMPTY_RESERVOIR, true);
    } else if (job.steps_left) {
        /* An alarm that stops delivery arrived mid-burst, or the cartridge ran dry. */
        job.steps_left = 0;
        job.cut_short = true;
    }
    sample_sensors();
    if (job.steps_left == 0) {
        if (job.tail > 0)
            job.tail--;
        else
            job_finish();
    }
}

/* The next basal burst's steps: the rate times the interval, in whole steps, the remainder carried.
 * Not made up while delivery is inhibited. */
static uint32_t basal_steps_due(void) {
    if (pump_inhibited()) {
        basal_acc = 0;
        return 0;
    }
    basal_acc += (uint64_t)basal_mu_per_h * PUMP_BASAL_INTERVAL_S;
    uint64_t per_step = (uint64_t)PUMP_MU_PER_STEP * 3600u;
    uint32_t steps = (uint32_t)(basal_acc / per_step);
    basal_acc -= (uint64_t)steps * per_step;
    return steps;
}

int pump_request_bolus(uint32_t mu) {
    if (stopped || pump_inhibited())
        return 0x80; /* not delivering */
    if (bolus_steps_pending || job.kind == JOB_BOLUS)
        return 0x81; /* one bolus at a time */
    uint32_t steps = mu / PUMP_MU_PER_STEP;
    if (steps == 0 || mu > PUMP_BOLUS_MAX_MU)
        return 0x82;
    if (steps * PUMP_MU_PER_STEP > reservoir_mu)
        return 0x83;
    bolus_steps_pending = steps;
    printf("[pump] bolus requested: %u mU (%u steps)\n", (unsigned)(steps * PUMP_MU_PER_STEP),
           (unsigned)steps);
    btstack_run_loop_remove_timer(&tick_timer);
    btstack_run_loop_set_timer(&tick_timer, 1);
    btstack_run_loop_add_timer(&tick_timer);
    return 0;
}

static const char *alarm_list(char *buf, size_t len) {
    size_t n = 0;
    buf[0] = '\0';
    for (unsigned bit = 0; bit < ALARM_COUNT; bit++) {
        if (alarms & (1u << bit))
            n += snprintf(buf + n, len - n, "%s%s", n ? "," : "", ALARM_NAMES[bit]);
    }
    if (!n)
        snprintf(buf, len, "none");
    return buf;
}

/* The console line: the infusion demo's `[pump]` line, with battery, alarms and BLE state. */
void pump_status_line(void) {
    char list[160];
    uint32_t mv = battery_mv();
    printf("[pump] t=%us batt=%u.%03uV %u%% left=%us res=%u.%02uU basal=%u.%02uU/h steps=%u "
           "alarms=%s ble=%s conns=%u refused=%u build=%s\n",
           (unsigned)pump_time_s(), (unsigned)(mv / 1000), (unsigned)(mv % 1000),
           battery_percent(), battery_seconds_left(), (unsigned)(reservoir_mu / 1000),
           (unsigned)(reservoir_mu % 1000 / 10), (unsigned)(basal_mu_per_h / 1000),
           (unsigned)(basal_mu_per_h % 1000 / 10), (unsigned)steps_total,
           alarm_list(list, sizeof list), ble_state(), (unsigned)ble_connections(),
           (unsigned)ble_refused(), PUMP_HARDENED ? "hardened" : "vulnerable");
}

void pump_stop(void) {
    stopped = true;
    btstack_run_loop_remove_timer(&tick_timer);
    job.kind = JOB_NONE;
    bolus_steps_pending = 0;
}

static void tick(btstack_timer_source_t *ts) {
    if (stopped)
        return;
    uint32_t now = btstack_run_loop_get_time_ms();
    uint32_t wait;
    if (job.kind != JOB_NONE) {
        job_tick();
        wait = PUMP_TICK_MS;
    } else {
        if ((int32_t)(now - next_batt_ms) >= 0) {
            next_batt_ms += PUMP_BATT_PERIOD_S * 1000u;
            battery_sample();
            if (stopped)
                return;
            pump_log(REC_STATUS, battery_percent(), (uint16_t)battery_mv());
            pump_log(REC_RESERVOIR, 0, (uint16_t)(reservoir_mu / 100u));
            pump_status_line();
            ble_notify_status();
        }
        if (bolus_steps_pending && !pump_inhibited()) {
            job_start(JOB_BOLUS, bolus_steps_pending);
            bolus_steps_pending = 0;
        } else if ((int32_t)(now - next_basal_ms) >= 0) {
            next_basal_ms += PUMP_BASAL_INTERVAL_S * 1000u;
            uint32_t steps = basal_steps_due();
            job_start(steps ? JOB_BASAL : JOB_CHECK, steps);
        }
        if (job.kind != JOB_NONE) {
            wait = 1;
        } else {
            int32_t to_batt = (int32_t)(next_batt_ms - now);
            int32_t to_basal = (int32_t)(next_basal_ms - now);
            int32_t next = to_batt < to_basal ? to_batt : to_basal;
            wait = next > 1 ? (uint32_t)next : 1u;
        }
    }
    btstack_run_loop_set_timer(ts, wait);
    btstack_run_loop_add_timer(ts);
}

void pump_init(void) {
    flow_started = hw_flow_start();
    uint32_t now = btstack_run_loop_get_time_ms();
    next_basal_ms = now + PUMP_BASAL_INTERVAL_S * 1000u;
    next_batt_ms = now + 1000u;
    tick_timer.process = tick;
    btstack_run_loop_set_timer(&tick_timer, 100);
    btstack_run_loop_add_timer(&tick_timer);
    printf("[pump] %s build: basal %u mU/h every %us (%u mU per step), reservoir %u mU, flow sensor %s\n",
           PUMP_HARDENED ? "hardened" : "vulnerable", (unsigned)basal_mu_per_h,
           (unsigned)PUMP_BASAL_INTERVAL_S, (unsigned)PUMP_MU_PER_STEP, (unsigned)reservoir_mu,
           flow_started ? "started" : "absent");
}
