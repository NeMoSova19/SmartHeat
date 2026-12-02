cmake_minimum_required(VERSION 3.16)

set(IDF_TARGET esp32s3 CACHE STRING "SmartHeat controller chip")
if(SMARTHEAT_RELAY_BENCH)
    set(SMARTHEAT_PROFILE bench)
elseif(SMARTHEAT_RELAY_AUTO)
    set(SMARTHEAT_PROFILE auto)
else()
    set(SMARTHEAT_PROFILE sim)
endif()
execute_process(COMMAND git rev-parse --short=12 HEAD
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" OUTPUT_VARIABLE source_revision
    OUTPUT_STRIP_TRAILING_WHITESPACE ERROR_QUIET)
set(PROJECT_VER "${SMARTHEAT_PROFILE}-${source_revision}")
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(smartheat_controller)
if(NOT CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE OR NOT CONFIG_PARTITION_TABLE_CUSTOM OR
   NOT CONFIG_PARTITION_TABLE_CUSTOM_FILENAME STREQUAL "partitions.csv" OR NOT CONFIG_ESPTOOLPY_FLASHSIZE_16MB)
    message(FATAL_ERROR "SmartHeat requires rollback and its 16 MiB partition table. Recreate sdkconfig from defaults.")
endif()
if(NOT CONFIG_ESP_HTTPS_SERVER_ENABLE OR NOT CONFIG_ESP_TASK_WDT_EN OR
   NOT CONFIG_ESP_TASK_WDT_INIT OR NOT CONFIG_ESP_TASK_WDT_PANIC)
    message(FATAL_ERROR "SmartHeat requires HTTPS and the task watchdog with panic enabled.")
endif()
