cmake_minimum_required(VERSION 3.21)

project(smartheat_satellite LANGUAGES C CXX ASM)

file(TO_CMAKE_PATH "$ENV{SMARTHEAT_CH592_SDK}/EVT/EXAM" CH592_EXAM)
set(CH592_SRC "${CH592_EXAM}/SRC")
set(CH592_DRIVER "${CH592_SRC}/StdPeriphDriver")
set(CH592_BLE "${CH592_EXAM}/BLE")
set(CH592_LINKER_SCRIPT "${CH592_SRC}/Ld/Link.ld")
if(NOT EXISTS "${CH592_LINKER_SCRIPT}")
    message(FATAL_ERROR "Set SMARTHEAT_CH592_SDK to the WCH CH592 SDK checkout")
endif()

add_executable(smartheat_satellite
    main.c
    sht40.c
    "${CH592_SRC}/Startup/startup_CH592.S"
    "${CH592_BLE}/HAL/MCU.c"
    "${CH592_BLE}/HAL/RTC.c"
    "${CH592_BLE}/HAL/SLEEP.c"
    "${CH592_BLE}/LIB/ble_task_scheduler.S"
    "${CH592_DRIVER}/CH59x_adc.c"
    "${CH592_DRIVER}/CH59x_clk.c"
    "${CH592_DRIVER}/CH59x_gpio.c"
    "${CH592_DRIVER}/CH59x_i2c.c"
    "${CH592_DRIVER}/CH59x_pwr.c"
    "${CH592_DRIVER}/CH59x_sys.c"
    "${CH592_DRIVER}/CH59x_uart0.c"
)
set_target_properties(smartheat_satellite PROPERTIES SUFFIX ".elf")
target_include_directories(smartheat_satellite PRIVATE
    ../common "${CH592_SRC}/RVMSIS" "${CH592_DRIVER}/inc"
    "${CH592_BLE}/HAL/include" "${CH592_BLE}/LIB"
)
target_compile_definitions(smartheat_satellite PRIVATE BLE_SNV=0 CLK_OSC32K=0 HAL_SLEEP=1)
target_compile_features(smartheat_satellite PRIVATE c_std_11 cxx_std_17)
target_compile_options(smartheat_satellite PRIVATE
    -g -Os -ffunction-sections -fdata-sections -fsigned-char
    $<$<COMPILE_LANGUAGE:CXX>:-fno-exceptions;-fno-rtti>
)
target_link_options(smartheat_satellite PRIVATE
    -nostartfiles --specs=nano.specs --specs=nosys.specs
    "-T${CH592_LINKER_SCRIPT}" -Wl,--gc-sections,-Map=smartheat_satellite.map
)
set_property(TARGET smartheat_satellite APPEND PROPERTY LINK_DEPENDS "${CH592_LINKER_SCRIPT}")
target_link_libraries(smartheat_satellite PRIVATE
    "${CH592_BLE}/LIB/LIBCH59xBLE.a"
    "${CH592_DRIVER}/libISP592.a"
)

add_custom_command(TARGET smartheat_satellite POST_BUILD
    COMMAND "${CMAKE_OBJCOPY}" -O ihex $<TARGET_FILE:smartheat_satellite> smartheat_satellite.hex
    BYPRODUCTS smartheat_satellite.hex
    VERBATIM
)
