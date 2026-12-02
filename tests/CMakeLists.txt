cmake_minimum_required(VERSION 3.16)
project(smartheat_tests LANGUAGES C CXX)

set(CJSON_SOURCE_DIR "" CACHE PATH "Каталог cJSON из ESP-IDF")
if(NOT EXISTS "${CJSON_SOURCE_DIR}/cJSON.c")
    message(FATAL_ERROR "Укажите CJSON_SOURCE_DIR с файлом cJSON.c из ESP-IDF")
endif()

enable_testing()
set(controller_main "../firmware/controller/main")
add_executable(heat_control_test heat_control_test.cpp)
target_compile_features(heat_control_test PRIVATE cxx_std_17)
target_include_directories(heat_control_test PRIVATE "${controller_main}")
add_test(NAME heat_control COMMAND heat_control_test)

add_executable(heat_settings_json_test heat_settings_json_test.cpp
    "${controller_main}/heat_settings_json.cpp" "${CJSON_SOURCE_DIR}/cJSON.c")
target_compile_features(heat_settings_json_test PRIVATE cxx_std_17)
target_include_directories(heat_settings_json_test PRIVATE "${controller_main}" "${CJSON_SOURCE_DIR}")
add_test(NAME heat_settings_json COMMAND heat_settings_json_test)
