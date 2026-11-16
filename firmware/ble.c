/* The pump's Bluetooth LE peripheral: advertising, the GATT service (pump_service.gatt), the history
 * sync, and the connection policy -- the part where the two builds differ.
 *
 * Vulnerable: every connection is accepted at once; a short connection interval (7.5 to 30 ms) is
 * requested, latency 0; and the whole history log is sent on every connect.
 *
 * Hardened: connections are counted per time window and past PUMP_HARDEN_MAX_CONNECTIONS in
 * PUMP_HARDEN_WINDOW_S the next is disconnected at once, advertising stops for
 * PUMP_HARDEN_BACKOFF_S and an EXCESSIVE_CONNECTIONS alarm and log record say so; once the central
 * has acknowledged the history a long interval with peripheral latency is requested; and only the
 * records since the central's last acknowledged index are sent.
 *
 * History protocol (characteristics 0005 control point, 0006 data):
 *   data notification: 0x00, then n x 12-byte records (n = (ATT_MTU - 4) / 12)
 *   end marker:        0x01, u32 next record index, u32 records sent in this sync
 *   control point:     0x01 <u32 since>  stream the records with index >= since
 *                      0x02 <u32 next>   acknowledge every record below `next`
 *   Enabling notifications on the data characteristic also starts a sync: from index 0 in the
 *   vulnerable build, from the last acknowledged index in the hardened one. */
#include <stdio.h>
#include <string.h>

#include "btstack.h"
#include "pico/btstack_cyw43.h"
#include "pico/cyw43_arch.h"
#include "pico/stdlib.h"

#include "pump.h"
#include "pump_service.h" /* generated from pump_service.gatt */

extern uint8_t const profile_data[];

/* Handles, named after the pump_service.gatt UUIDs 7d1f00NN-5a2c-4e6b-9c3e-2b8a41c0de00. */
#define H(n, what) ATT_CHARACTERISTIC_7d1f00##n##_5a2c_4e6b_9c3e_2b8a41c0de00_01_##what
#define H_STATUS H(02, VALUE_HANDLE)
#define H_STATUS_CCC H(02, CLIENT_CONFIGURATION_HANDLE)
#define H_BASAL H(03, VALUE_HANDLE)
#define H_BOLUS H(04, VALUE_HANDLE)
#define H_CONTROL H(05, VALUE_HANDLE)
#define H_HISTORY H(06, VALUE_HANDLE)
#define H_HISTORY_CCC H(06, CLIENT_CONFIGURATION_HANDLE)

/* Flags byte of the status blob. */
#define STATUS_INHIBITED 0x01
#define STATUS_DELIVERING 0x02

static const uint8_t adv_data[] = {
    /* Flags: LE general discoverable, BR/EDR not supported. */
    0x02, BLUETOOTH_DATA_TYPE_FLAGS, 0x06,
    /* Complete local name. */
    0x09, BLUETOOTH_DATA_TYPE_COMPLETE_LOCAL_NAME, 'P', 'i', 'c', 'o', 'P', 'u', 'm', 'p',
    /* Complete list of 128-bit service UUIDs: the pump service, little-endian. */
    0x11, BLUETOOTH_DATA_TYPE_COMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS,
    0x00, 0xde, 0xc0, 0x41, 0x8a, 0x2b, 0x3e, 0x9c, 0x6b, 0x4e, 0x2c, 0x5a, 0x01, 0x00, 0x1f, 0x7d,
};

enum { ADV_OFF, ADV_ON, ADV_BACKOFF };
static int adv_state = ADV_OFF;
static bool connected;
static hci_con_handle_t con_handle;
static uint16_t conn_interval;
static uint32_t connections, refused;
static bool status_notify_en, status_pending;
static bool hist_notify_en, hist_active;
static uint32_t hist_next, hist_sent;
static uint32_t acked_next; /* the central's last acknowledgement; only the hardened build uses it */
static bool slow_requested;
static btstack_packet_callback_registration_t hci_cb;
static btstack_timer_source_t backoff_timer;
#if PUMP_HARDENED
static uint32_t accepted_s[PUMP_HARDEN_MAX_CONNECTIONS]; /* ring of accepted-connection times */
static unsigned accepted_n, accepted_head;
static uint32_t last_refusal_s;
#endif

const char *ble_state(void) {
    if (connected)
        return "connected";
    return adv_state == ADV_ON ? "advertising" : adv_state == ADV_BACKOFF ? "backoff" : "off";
}

uint32_t ble_connections(void) {
    return connections;
}

uint32_t ble_refused(void) {
    return refused;
}

uint32_t ble_interval_x125(void) {
    return connected ? conn_interval : 0;
}

static void le32(uint8_t *p, uint32_t v) {
    little_endian_store_32(p, 0, v);
}

/* The 18-byte status characteristic, little-endian:
 *   u16 battery mV, u8 battery %, u8 flags, u32 reservoir mU, u16 alarm bits, u16 basal mU/h,
 *   u32 next history index, u16 estimated seconds of battery left. */
static uint16_t status_blob(uint8_t *b) {
    uint32_t flags = (pump_inhibited() ? STATUS_INHIBITED : 0) | (pump_delivering() ? STATUS_DELIVERING : 0);
    little_endian_store_16(b, 0, battery_mv());
    b[2] = battery_percent();
    b[3] = (uint8_t)flags;
    le32(b + 4, pump_reservoir_mu());
    little_endian_store_16(b, 8, (uint16_t)pump_alarms());
    little_endian_store_16(b, 10, (uint16_t)pump_basal_mu_per_h());
    le32(b + 12, pump_log_next());
    little_endian_store_16(b, 16, battery_seconds_left());
    return 18;
}

static void start_advertising(void) {
    bd_addr_t null_addr;
    memset(null_addr, 0, 6);
    /* Connectable undirected, all channels (Core 5.4 Vol 4 Part E 7.8.5). */
    gap_advertisements_set_params(PUMP_ADV_INTERVAL, PUMP_ADV_INTERVAL, 0, 0, null_addr, 0x07, 0x00);
    gap_advertisements_set_data(sizeof adv_data, (uint8_t *)adv_data);
    gap_advertisements_enable(1);
    adv_state = ADV_ON;
}

static void request_send(void) {
    if (connected)
        att_server_request_can_send_now_event(con_handle);
}

void ble_notify_status(void) {
#if PUMP_HARDENED
    /* The alarm holds until a whole window has passed with no refusal. */
    if (((pump_alarms() >> ALARM_EXCESSIVE_CONNECTIONS) & 1u) && adv_state != ADV_BACKOFF &&
        pump_time_s() - last_refusal_s > PUMP_HARDEN_WINDOW_S)
        pump_alarm_set(ALARM_EXCESSIVE_CONNECTIONS, false);
#endif
    if (connected && status_notify_en) {
        status_pending = true;
        request_send();
    }
}

static void backoff_done(btstack_timer_source_t *ts) {
    (void)ts;
    if (pump_stopped())
        return;
    printf("[ble] back-off over, advertising again\n");
    start_advertising();
}

static void on_connect(hci_con_handle_t h, uint16_t interval) {
    connections++;
#if PUMP_HARDENED
    uint32_t now = pump_time_s();
    /* Accepted connections in the window: the ring holds the last MAX acceptances, so the oldest
     * of them being inside the window means MAX were. */
    if (accepted_n == PUMP_HARDEN_MAX_CONNECTIONS &&
        now - accepted_s[accepted_head] < PUMP_HARDEN_WINDOW_S) {
        refused++;
        last_refusal_s = now;
        printf("[ble] excessive connections: refusing #%u, advertising paused %us\n",
               (unsigned)connections, PUMP_HARDEN_BACKOFF_S);
        pump_log(REC_CONNECTION, 0, (uint16_t)connections);
        pump_alarm_set(ALARM_EXCESSIVE_CONNECTIONS, true);
        gap_advertisements_enable(0);
        adv_state = ADV_BACKOFF;
        gap_disconnect(h);
        btstack_run_loop_remove_timer(&backoff_timer);
        btstack_run_loop_set_timer(&backoff_timer, PUMP_HARDEN_BACKOFF_S * 1000u);
        btstack_run_loop_add_timer(&backoff_timer);
        return;
    }
    accepted_s[accepted_head] = now;
    accepted_head = (accepted_head + 1) % PUMP_HARDEN_MAX_CONNECTIONS;
    if (accepted_n < PUMP_HARDEN_MAX_CONNECTIONS)
        accepted_n++;
#endif
    pump_log(REC_CONNECTION, 1, (uint16_t)connections);
    connected = true;
    con_handle = h;
    conn_interval = interval;
    status_notify_en = hist_notify_en = hist_active = status_pending = false;
    slow_requested = false;
    printf("[ble] connected #%u, interval %u x 1.25 ms\n", (unsigned)connections, interval);
#if !PUMP_HARDENED
    gap_request_connection_parameter_update(h, PUMP_FAST_INTERVAL_MIN, PUMP_FAST_INTERVAL_MAX,
                                            PUMP_FAST_LATENCY, PUMP_SUPERVISION_TIMEOUT);
#endif
}

static void on_disconnect(hci_con_handle_t h) {
    if (!connected || h != con_handle)
        return;
    connected = false;
    status_notify_en = hist_notify_en = hist_active = status_pending = false;
    printf("[ble] disconnected\n");
    /* A connection takes the advertising with it; advertise again, unless backing off. */
    if (adv_state == ADV_ON && !pump_stopped())
        gap_advertisements_enable(1);
}

static void packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {
    (void)channel;
    (void)size;
    if (packet_type != HCI_EVENT_PACKET)
        return;
    switch (hci_event_packet_get_type(packet)) {
    case BTSTACK_EVENT_STATE:
        if (btstack_event_state_get_state(packet) == HCI_STATE_WORKING) {
            bd_addr_t addr;
            gap_local_bd_addr(addr);
            printf("[ble] up on %s\n", bd_addr_to_str(addr));
            start_advertising();
        }
        break;
    case HCI_EVENT_META_GAP:
        if (hci_event_gap_meta_get_subevent_code(packet) == GAP_SUBEVENT_LE_CONNECTION_COMPLETE &&
            gap_subevent_le_connection_complete_get_status(packet) == 0) {
            on_connect(gap_subevent_le_connection_complete_get_connection_handle(packet),
                       gap_subevent_le_connection_complete_get_conn_interval(packet));
        }
        break;
    case HCI_EVENT_LE_META:
        if (hci_event_le_meta_get_subevent_code(packet) == HCI_SUBEVENT_LE_CONNECTION_UPDATE_COMPLETE &&
            hci_subevent_le_connection_update_complete_get_status(packet) == 0) {
            conn_interval = hci_subevent_le_connection_update_complete_get_conn_interval(packet);
            printf("[ble] connection interval now %u x 1.25 ms, latency %u\n", conn_interval,
                   hci_subevent_le_connection_update_complete_get_conn_latency(packet));
        }
        break;
    case HCI_EVENT_DISCONNECTION_COMPLETE:
        on_disconnect(hci_event_disconnection_complete_get_connection_handle(packet));
        break;
    default:
        break;
    }
}

static void send_history_packet(void) {
    uint8_t buf[1 + 12 * 20];
    uint16_t room = att_server_get_mtu(con_handle) - 3;
    unsigned max_records = (room - 1) / PUMP_RECORD_BYTES;
    if (max_records > 20)
        max_records = 20;
    unsigned n = 0;
    while (n < max_records && hist_next < pump_log_next()) {
        if (pump_log_get(hist_next, &buf[1 + n * PUMP_RECORD_BYTES]))
            n++;
        hist_next++;
        if (n == 0 && hist_next >= pump_log_next())
            break;
    }
    if (n > 0) {
        buf[0] = 0x00;
        hist_sent += n;
        att_server_notify(con_handle, H_HISTORY, buf, 1 + n * PUMP_RECORD_BYTES);
    } else {
        buf[0] = 0x01;
        le32(buf + 1, pump_log_next());
        le32(buf + 5, hist_sent);
        att_server_notify(con_handle, H_HISTORY, buf, 9);
        hist_active = false;
        printf("[ble] history sync done: %u records\n", (unsigned)hist_sent);
    }
}

static void start_sync(uint32_t since) {
    hist_next = since;
    hist_sent = 0;
    hist_active = true;
    printf("[ble] history sync from %u (next is %u)\n", (unsigned)since, (unsigned)pump_log_next());
    request_send();
}

static void att_packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {
    (void)channel;
    (void)size;
    if (packet_type != HCI_EVENT_PACKET || hci_event_packet_get_type(packet) != ATT_EVENT_CAN_SEND_NOW)
        return;
    if (!connected)
        return;
    if (status_pending) {
        uint8_t b[18];
        att_server_notify(con_handle, H_STATUS, b, status_blob(b));
        status_pending = false;
    } else if (hist_active) {
        send_history_packet();
    }
    if (status_pending || hist_active)
        request_send();
}

static uint16_t att_read_callback(hci_con_handle_t h, uint16_t att_handle, uint16_t offset, uint8_t *buffer,
                                  uint16_t buffer_size) {
    (void)h;
    uint8_t b[18];
    if (att_handle == H_STATUS)
        return att_read_callback_handle_blob(b, status_blob(b), offset, buffer, buffer_size);
    if (att_handle == H_BASAL) {
        little_endian_store_16(b, 0, (uint16_t)pump_basal_mu_per_h());
        return att_read_callback_handle_blob(b, 2, offset, buffer, buffer_size);
    }
    return 0;
}

static int att_write_callback(hci_con_handle_t h, uint16_t att_handle, uint16_t transaction_mode,
                              uint16_t offset, uint8_t *buffer, uint16_t buffer_size) {
    (void)transaction_mode;
    (void)offset;
    if (att_handle == H_STATUS_CCC) {
        status_notify_en = little_endian_read_16(buffer, 0) == GATT_CLIENT_CHARACTERISTICS_CONFIGURATION_NOTIFICATION;
        return 0;
    }
    if (att_handle == H_HISTORY_CCC) {
        hist_notify_en = little_endian_read_16(buffer, 0) == GATT_CLIENT_CHARACTERISTICS_CONFIGURATION_NOTIFICATION;
        if (hist_notify_en) {
            /* Vulnerable: the whole log, whatever the central already has. */
            uint32_t from = PUMP_HARDENED ? acked_next : 0;
            start_sync(from);
        }
        return 0;
    }
    if (att_handle == H_BASAL) {
        if (buffer_size != 2 || !pump_set_basal(little_endian_read_16(buffer, 0)))
            return ATT_ERROR_VALUE_NOT_ALLOWED;
        return 0;
    }
    if (att_handle == H_BOLUS) {
        if (buffer_size != 2)
            return ATT_ERROR_VALUE_NOT_ALLOWED;
        return pump_request_bolus(little_endian_read_16(buffer, 0));
    }
    if (att_handle == H_CONTROL) {
        if (buffer_size == 5 && buffer[0] == 0x01) {
            start_sync(little_endian_read_32(buffer, 1));
            return 0;
        }
        if (buffer_size == 5 && buffer[0] == 0x02) {
            uint32_t next = little_endian_read_32(buffer, 1);
            if (next > acked_next && next <= pump_log_next())
                acked_next = next;
#if PUMP_HARDENED
            /* Synced: a long interval with peripheral latency is all the traffic that is left. */
            if (!slow_requested) {
                slow_requested = true;
                gap_request_connection_parameter_update(h, PUMP_SLOW_INTERVAL_MIN, PUMP_SLOW_INTERVAL_MAX,
                                                        PUMP_SLOW_LATENCY, PUMP_SUPERVISION_TIMEOUT);
            }
#else
            (void)h;
#endif
            return 0;
        }
        return ATT_ERROR_VALUE_NOT_ALLOWED;
    }
    return 0;
}

void ble_init(void) {
    l2cap_init();
    sm_init();
    att_server_init(profile_data, att_read_callback, att_write_callback);
    hci_cb.callback = &packet_handler;
    hci_add_event_handler(&hci_cb);
    att_server_register_packet_handler(att_packet_handler);
    backoff_timer.process = backoff_done;
    hci_power_control(HCI_POWER_ON);
}

void ble_shutdown(void) {
    gap_advertisements_enable(0);
    adv_state = ADV_OFF;
    if (connected)
        gap_disconnect(con_handle);
    btstack_run_loop_remove_timer(&backoff_timer);
    hci_power_control(HCI_POWER_OFF);
}
