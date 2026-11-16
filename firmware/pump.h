/* The pump's modules: hw.c (the three parts and VSYS), pump.c (delivery, alarms, history log),
 * battery.c (the gauge and the low-battery estimate), ble.c (the GATT service and connection
 * policy), main.c (clocks, console, the run loop). */
#ifndef PUMP_H
#define PUMP_H

#include <stdbool.h>
#include <stdint.h>

#include "config.h"

/* ---- Alarms: one bit each. The first eight are rp2350-pico2-infusion-pump-demo's, in its order. */
enum {
    ALARM_OCCLUSION = 0,
    ALARM_PRESSURE_SENSOR,
    ALARM_FLOW_SENSOR_LOST,
    ALARM_FLOW_CRC,
    ALARM_AIR_IN_LINE,
    ALARM_HIGH_FLOW,
    ALARM_DRIVER_FAULT,
    ALARM_UNDER_DELIVERY,
    ALARM_LOW_BATTERY,
    ALARM_BATTERY_CUTOFF,
    ALARM_LOW_RESERVOIR,
    ALARM_EMPTY_RESERVOIR,
    ALARM_EXCESSIVE_CONNECTIONS,
    ALARM_COUNT
};

/* ---- History records, 12 bytes each, little-endian on the wire:
 *   u32 seq, u32 t_s (seconds since boot), u8 type, u8 aux, u16 value. */
enum {
    REC_BASAL = 1,       /* value: mU delivered this interval; aux: steps */
    REC_BOLUS = 2,       /* value: mU delivered; aux: 1 if cut short */
    REC_ALARM_RAISED = 3, /* value: the alarm's bit */
    REC_ALARM_CLEARED = 4,
    REC_STATUS = 5,      /* value: battery mV; aux: battery % */
    REC_RESERVOIR = 6,   /* value: reservoir in 0.1 U */
    REC_BASAL_RATE = 7,  /* value: the new rate, mU/h */
    REC_CONNECTION = 8,  /* value: connections so far; aux: 1 accepted, 0 refused */
    REC_SHUTDOWN = 9,
};

/* ---- hw.c */
void hw_init(void);
void hw_step(void);
bool hw_driver_faulted(void);
#define FLOW_OK 0
#define FLOW_ABSENT 1 /* NACK or bus timeout: the part is gone */
#define FLOW_CRC 2    /* answered, but the checksum says do not trust it */
#define FLOW_IDLE 3   /* answering, not measuring: needs restarting */
int hw_flow_read(int32_t *ul_per_min, uint16_t *flags);
bool hw_flow_start(void);
uint32_t hw_pressure_code(void);
uint32_t hw_vsys_mv(void);

/* ---- pump.c */
void pump_init(void);
void pump_alarm_set(unsigned bit, bool on);
uint32_t pump_alarms(void);
void pump_log(uint8_t type, uint8_t aux, uint16_t value);
uint32_t pump_log_next(void);   /* the index the next record will take */
uint32_t pump_log_first(void);  /* the oldest index still held */
bool pump_log_get(uint32_t index, uint8_t out[PUMP_RECORD_BYTES]);
uint32_t pump_time_s(void);
uint32_t pump_reservoir_mu(void);
uint32_t pump_basal_mu_per_h(void);
bool pump_set_basal(uint32_t mu_per_h);
/* Returns 0 on success, else an ATT application error. */
int pump_request_bolus(uint32_t mu);
bool pump_delivering(void);
bool pump_inhibited(void);
void pump_stop(void);  /* shutdown: no more jobs */
bool pump_stopped(void);
void pump_status_line(void);

/* ---- battery.c */
void battery_init(void);
void battery_sample(void);  /* one reading + estimate; may raise or clear the alarms, may shut down */
uint16_t battery_mv(void);
uint8_t battery_percent(void);
uint16_t battery_seconds_left(void); /* saturates at 65535 */
bool battery_cutoff(void);

/* ---- ble.c */
void ble_init(void);
void ble_notify_status(void);
void ble_shutdown(void);
const char *ble_state(void);
uint32_t ble_connections(void);
uint32_t ble_refused(void);
uint32_t ble_interval_x125(void);  /* current connection interval, 1.25 ms units, 0 if none */

/* ---- main.c */
void pump_shutdown(const char *why);

#endif
