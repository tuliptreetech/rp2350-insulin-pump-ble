/* Insulin pump demo firmware for the Raspberry Pi Pico 2 W: pico-sdk + BTstack, PICO_BOARD
 * pico2_w, built for the RP2350's RISC-V cores. See pump.h for the modules and
 * ../README.md for what it does and how the two builds (vulnerable / hardened,
 * PUMP_HARDENED) differ. */
#include <stdio.h>

#include "btstack.h"
#include "hardware/clocks.h"
#include "hardware/pll.h"
#include "hardware/xosc.h"
#include "pico/async_context.h"
#include "pico/btstack_cyw43.h"
#include "pico/cyw43_arch.h"
#include "pico/stdlib.h"

#include "pump.h"

/* clk_sys from the 12 MHz crystal, PLL_SYS off. The SDK's runtime brings clk_sys up at 150 MHz,
 * where the chip draws most of its current whether it computes or sleeps (RP2350 datasheet
 * §14.9.7: the peripheral clocks keep running in `wfi`, and its current follows clk_sys), and a
 * pump that does a few milliseconds of work a minute has no use for 150 MHz. clk_peri follows
 * clk_sys, so it is re-declared at the new rate before the UART's baud divisor is computed. The
 * timers' 1 us tick comes from clk_ref (the same crystal), so time is unaffected. */
static void low_power_clocks(void) {
    clock_configure_undivided(clk_sys, CLOCKS_CLK_SYS_CTRL_SRC_VALUE_CLKSRC_CLK_SYS_AUX,
                              CLOCKS_CLK_SYS_CTRL_AUXSRC_VALUE_XOSC_CLKSRC, XOSC_HZ);
    clock_configure_undivided(clk_peri, 0, CLOCKS_CLK_PERI_CTRL_AUXSRC_VALUE_CLK_SYS, XOSC_HZ);
    pll_deinit(pll_sys);
}

/* Battery cutoff or any other end of service: stop delivering, say so, put the radio down. */
void pump_shutdown(const char *why) {
    if (pump_stopped())
        return;
    printf("[pump] SHUTDOWN: %s. Delivery stopped.\n", why);
    pump_log(REC_SHUTDOWN, 0, battery_mv());
    pump_stop();
    ble_shutdown();
    pump_status_line();
}

int main(void) {
    low_power_clocks();
    stdio_init_all();
    printf("\nPico 2 W insulin pump demo (%s build)\n", PUMP_HARDENED ? "hardened" : "vulnerable");

    if (cyw43_arch_init()) {
        printf("failed to initialise cyw43_arch\n");
        return -1;
    }
    hw_init();
    battery_init();
    battery_sample();
    pump_init();
    ble_init();

    /* Everything else happens in async-context callbacks (BTstack's run loop, the pump's timer);
     * between them the core waits for work, which is a wfi. */
    for (;;) {
        async_context_poll(cyw43_arch_async_context());
        async_context_wait_for_work_until(cyw43_arch_async_context(), at_the_end_of_time);
    }
}
