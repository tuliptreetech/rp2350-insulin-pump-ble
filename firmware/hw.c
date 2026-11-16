/* The pump's hardware: the DRV8825 stepper driver, the SLF3S-1300F flow sensor on I2C0, the
 * Honeywell ABP pressure sensor on ADC1, and VSYS on ADC3. Ported from
 * projects/rp2350-pico2-infusion-pump-demo/firmware/main.c (which is bare-metal MMIO) onto the
 * pico-sdk's hardware_* APIs. */
#include "hardware/adc.h"
#include "hardware/gpio.h"
#include "hardware/i2c.h"
#include "pico/cyw43_arch.h"
#include "pico/stdlib.h"

#include "pump.h"

/* DRV8825 on ordinary GPIO: STEP GP2, DIR GP3, nFAULT GP6 (open-drain, active low; DRV8825 data
 * sheet SLVSA73F §8.3.7). One microstep per rising STEP edge (§8.3.5), minimum pulse 1.9 us. */
#define STEP_PIN 2
#define DIR_PIN 3
#define FAULT_PIN 6
/* SLF3S-1300F: I2C0, GP4 SDA, GP5 SCL, address 0x08. */
#define SDA_PIN 4
#define SCL_PIN 5
#define SLF3X_ADDR 0x08
#define I2C_TIMEOUT_US 2000
/* ABP 0-15 psi gage: ADC1 = GP27. */
#define ABP_ADC_INPUT 1
#define ABP_PIN 27
/* VSYS/3 on ADC3 = GP29, shared with the CYW43439's gSPI clock (pico2_w.h: PICO_VSYS_PIN 29,
 * CYW43_USES_VSYS_PIN 1). */
#define VSYS_ADC_INPUT 3

void hw_init(void) {
    gpio_init(STEP_PIN);
    gpio_set_dir(STEP_PIN, GPIO_OUT);
    gpio_put(STEP_PIN, 0);
    gpio_init(DIR_PIN);
    gpio_set_dir(DIR_PIN, GPIO_OUT);
    gpio_put(DIR_PIN, 1); /* forward: infuse only */
    gpio_init(FAULT_PIN);
    gpio_set_dir(FAULT_PIN, GPIO_IN);
    gpio_pull_up(FAULT_PIN);

    i2c_init(i2c0, 100 * 1000);
    gpio_set_function(SDA_PIN, GPIO_FUNC_I2C);
    gpio_set_function(SCL_PIN, GPIO_FUNC_I2C);
    gpio_pull_up(SDA_PIN);
    gpio_pull_up(SCL_PIN);

    adc_init();
    adc_gpio_init(ABP_PIN);
}

void hw_step(void) {
    gpio_put(STEP_PIN, 1);
    busy_wait_us_32(5);
    gpio_put(STEP_PIN, 0);
}

/* nFAULT is active low: the DRV8825 pulls it down while a fault is latched. */
bool hw_driver_faulted(void) {
    return !gpio_get(FAULT_PIN);
}

/* Same CRC-8 as the SLF3x: polynomial 0x31, init 0xFF (SLF3S-1300F data sheet §4.3.1). */
static uint8_t crc8(const uint8_t *data, unsigned len) {
    uint8_t crc = 0xff;
    for (unsigned i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++)
            crc = (crc & 0x80) ? (uint8_t)((crc << 1) ^ 0x31) : (uint8_t)(crc << 1);
    }
    return crc;
}

/* Start continuous measurement, water calibration (command 0x3608, §4.3.1). Called again whenever
 * the sensor is found idle: a part that was unplugged and replugged has forgotten it was told. */
bool hw_flow_start(void) {
    const uint8_t cmd[2] = {0x36, 0x08};
    return i2c_write_timeout_us(i2c0, SLF3X_ADDR, cmd, 2, false, I2C_TIMEOUT_US) == 2;
}

/* The 9-byte flow / temperature / flags burst (§4.3.1, Table 8), each word's CRC checked.
 * Flow is returned in uL/min: counts / 500 mL/min per count scale (§4.5.1) x 1000. */
int hw_flow_read(int32_t *ul_per_min, uint16_t *flags) {
    uint8_t b[9];
    if (i2c_read_timeout_us(i2c0, SLF3X_ADDR, b, 9, false, I2C_TIMEOUT_US) != 9)
        return FLOW_ABSENT;
    bool all_ones = true;
    for (unsigned i = 0; i < 9; i++)
        all_ones &= (b[i] == 0xff);
    if (all_ones)
        return FLOW_IDLE;
    if (crc8(&b[0], 2) != b[2] || crc8(&b[3], 2) != b[5] || crc8(&b[6], 2) != b[8])
        return FLOW_CRC;
    int16_t counts = (int16_t)(((uint16_t)b[0] << 8) | b[1]);
    *ul_per_min = ((int32_t)counts * 1000) / 500;
    *flags = (uint16_t)(((uint16_t)b[6] << 8) | b[7]);
    return FLOW_OK;
}

uint32_t hw_pressure_code(void) {
    adc_select_input(ABP_ADC_INPUT);
    return adc_read();
}

/* VSYS in millivolts, the way pico-examples' adc/read_vsys/power_status.c reads it: GPIO29 is
 * also the CYW43439's gSPI clock, so the read is wrapped in cyw43_thread_enter()/exit() (the
 * driver is not using the bus then) and begins with a cyw43 GPIO read, which wakes the radio's
 * bus and leaves WL_CS high -- the board gates VSYS/3 onto ADC3 only while it is (Pico 2 W
 * datasheet §3.4, VSYS/3 on ADC3, shared with the radio's gSPI pins). The first readings come out low
 * (power_status.c: "We seem to read low values initially"), so a few are dropped. The
 * divider is 3:1 into a 3.3 V, 12-bit converter: mV = code x 3 x 3300 / 4096. */
uint32_t hw_vsys_mv(void) {
    cyw43_thread_enter();
    (void)cyw43_arch_gpio_get(CYW43_WL_GPIO_VBUS_PIN);
    adc_gpio_init(PICO_VSYS_PIN);
    adc_select_input(VSYS_ADC_INPUT);
    for (int i = 0; i < 3; i++)
        (void)adc_read();
    uint32_t sum = 0;
    for (int i = 0; i < 3; i++)
        sum += adc_read();
    cyw43_thread_exit();
    return (sum / 3) * 3u * 3300u / 4096u;
}
