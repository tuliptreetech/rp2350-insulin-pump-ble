# The Pico 2 W insulin pump firmware (sources in firmware/), in two builds from
# one source: pump_vulnerable and pump_hardened. They differ only through
# PUMP_HARDENED, which firmware/ble.c and firmware/battery.c branch on.
#
# Build with ./build.sh, which also works outside the VS Code extension's
# terminal. Tunables (firmware/config.h has the defaults) are compile
# definitions in the PUMP_DEFINES cache variable, e.g.
#   PUMP_DEFINES="PUMP_BASAL_INTERVAL_S=30;PUMP_CELL_UAH=100" ./build.sh

cmake_minimum_required(VERSION 3.13)

set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# == DO NOT EDIT THE FOLLOWING LINES for the Raspberry Pi Pico VS Code Extension to work ==
if(WIN32)
    set(USERHOME $ENV{USERPROFILE})
else()
    set(USERHOME $ENV{HOME})
endif()
set(sdkVersion 2.3.1)
set(toolchainVersion RISCV_PICO_2_3_1_0)
set(picotoolVersion 2.3.1)
set(picoVscode ${USERHOME}/.pico-sdk/cmake/pico-vscode.cmake)
if (EXISTS ${picoVscode})
    include(${picoVscode})
endif()
# ====================================================================================

# A Pico 2 W (the CYW43439 radio), running the RP2350's RISC-V cores: what the
# Emerson rp2350w image models.
set(PICO_BOARD pico2_w CACHE STRING "Board type")
set(PICO_PLATFORM rp2350-riscv CACHE STRING "Platform")

# Pull in Raspberry Pi Pico SDK (must be before project)
include(pico_sdk_import.cmake)

project(insulin_pump C CXX ASM)

pico_sdk_init()

set(PUMP_DEFINES "" CACHE STRING
    "extra compile definitions, e.g. PUMP_BASAL_INTERVAL_S=30;PUMP_CELL_UAH=100")

set(FW ${CMAKE_CURRENT_LIST_DIR}/firmware)

foreach(build vulnerable hardened)
    set(target pump_${build})
    add_executable(${target}
        ${FW}/main.c
        ${FW}/pump.c
        ${FW}/hw.c
        ${FW}/battery.c
        ${FW}/ble.c
    )
    target_link_libraries(${target}
        pico_stdlib
        pico_btstack_ble
        pico_btstack_cyw43
        pico_cyw43_arch_none
        hardware_adc
        hardware_i2c
        hardware_clocks
        hardware_pll
        hardware_xosc
    )
    # The firmware is warning-clean under these; the SDK is not, so they are
    # scoped to the target rather than set globally.
    target_compile_options(${target} PRIVATE -Wall -Wextra)
    # btstack_config.h (and the common half beside it) are firmware/'s.
    target_include_directories(${target} PRIVATE ${FW})
    if(build STREQUAL "hardened")
        target_compile_definitions(${target} PRIVATE PUMP_HARDENED=1)
    else()
        target_compile_definitions(${target} PRIVATE PUMP_HARDENED=0)
    endif()
    target_compile_definitions(${target} PRIVATE ${PUMP_DEFINES})
    pico_btstack_make_gatt_header(${target} PRIVATE "${FW}/pump_service.gatt")
    pico_set_program_name(${target} "${target}")
    pico_enable_stdio_uart(${target} 1)
    pico_enable_stdio_usb(${target} 0)
    pico_add_extra_outputs(${target})
endforeach()
