#include <iterator>
#include <string_view>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"
#if SMARTHEAT_RELAY_AUTO
#include "driver/gpio.h"
#endif

#include "heat_control.h"
#include "heat_log.h"
#include "local_config.h"

namespace {
constexpr char tag[] = "heat_control";
constexpr char nvs_namespace[] = "heating";
constexpr char nvs_timings_key[] = "timings_v1";
constexpr char nvs_settings_key[] = "settings_v1";
struct StoredHeatSettings {
    int32_t setpoint_centi_c{};
    int32_t hysteresis_centi_c{};
    HeatTimings timings{};
};

constexpr bool automatic_relay =
#if SMARTHEAT_RELAY_AUTO
    true;
constexpr auto relay_pin = GPIO_NUM_21;
#else
    false;
#endif
TaskHandle_t control_task{};
std::size_t room_index{};
StaticSemaphore_t control_mutex_storage{};
SemaphoreHandle_t control_mutex{};
HeatState state{};
HeatTransitionLog transitions;
bool settings_stored{};
HeatSnapshot current{
    {!automatic_relay && heat_room_node_id[0] != '\0', heat_setpoint_centi_c, 0},
    {},
    false,
};

template <typename Record>
esp_err_t load_record(nvs_handle_t storage, const char *key, Record &record)
{
    std::size_t size = sizeof(record);
    const auto result = nvs_get_blob(storage, key, &record, &size);
    return result == ESP_OK && size != sizeof(record) ? ESP_ERR_NVS_INVALID_LENGTH : result;
}

bool valid_timings(const HeatTimings &timings)
{
    return valid_heat_delay(timings.startup_delay_s) && valid_heat_delay(timings.minimum_off_s) &&
           valid_heat_delay(timings.minimum_on_s);
}

void load_settings()
{
    nvs_handle_t storage{};
    const auto opened = nvs_open(nvs_namespace, NVS_READONLY, &storage);
    if (opened != ESP_OK) {
        if (opened != ESP_ERR_NVS_NOT_FOUND) {
            ESP_LOGW(tag, "Could not open stored settings: %s", esp_err_to_name(opened));
        }
        return;
    }

    StoredHeatSettings saved{};
    const auto result = load_record(storage, nvs_settings_key, saved);
    if (result == ESP_OK && valid_heat_setpoint(saved.setpoint_centi_c) &&
        valid_heat_hysteresis(saved.hysteresis_centi_c) && valid_timings(saved.timings)) {
        current.settings.setpoint_centi_c = saved.setpoint_centi_c;
        current.settings.hysteresis_centi_c = saved.hysteresis_centi_c;
        current.settings.timings = saved.timings;
        settings_stored = true;
    } else {
        if (result != ESP_ERR_NVS_NOT_FOUND) {
            ESP_LOGW(tag, "Stored heating settings are invalid or unreadable (%s)", esp_err_to_name(result));
        }
        HeatTimings legacy{};
        const auto legacy_result = load_record(storage, nvs_timings_key, legacy);
        if (legacy_result == ESP_OK && valid_timings(legacy)) {
            current.settings.timings = legacy;
        } else if (legacy_result != ESP_ERR_NVS_NOT_FOUND) {
            ESP_LOGW(tag, "Stored legacy timings are invalid or unreadable (%s)", esp_err_to_name(legacy_result));
        }
    }
    nvs_close(storage);
}

bool save_settings(const HeatSettings &settings)
{
    const auto &previous = current.settings;
    const auto &timings = settings.timings;
    if (settings_stored && settings.setpoint_centi_c == previous.setpoint_centi_c &&
        settings.hysteresis_centi_c == previous.hysteresis_centi_c &&
        timings.startup_delay_s == previous.timings.startup_delay_s &&
        timings.minimum_off_s == previous.timings.minimum_off_s && timings.minimum_on_s == previous.timings.minimum_on_s) {
        return true;
    }
    const StoredHeatSettings record{settings.setpoint_centi_c, settings.hysteresis_centi_c, timings};
    nvs_handle_t storage{};
    auto result = nvs_open(nvs_namespace, NVS_READWRITE, &storage);
    if (result == ESP_OK) {
        result = nvs_set_blob(storage, nvs_settings_key, &record, sizeof(record));
        if (result == ESP_OK) {
            result = nvs_commit(storage);
        }
        nvs_close(storage);
    }
    if (result != ESP_OK) {
        ESP_LOGE(tag, "Could not save heating settings: %s", esp_err_to_name(result));
        return false;
    }
    settings_stored = true;
    return true;
}

// Вызывается под мьютексом, чтобы команда реле и снимок API менялись вместе.
void refresh_control()
{
    if (heat_room_node_id[0] == '\0') {
        return;
    }
    const auto previous = current.decision;
    const auto reading = satellite_reading(room_index);
    const auto now_us = esp_timer_get_time();
    const auto next = evaluate_heat(state, reading, current.settings, now_us);
#if SMARTHEAT_RELAY_AUTO
    if (current.relay_commanded != next.requested) {
        ESP_ERROR_CHECK(gpio_set_level(relay_pin, next.requested));
        current.relay_commanded = next.requested;
    }
#endif
    current.decision = next;
    transitions.record(previous, next, reading, now_us);
    if (previous.reason != next.reason || previous.requested != next.requested) {
        ESP_LOGI(tag, "mode=%s requested=%s reason=%s",
                 heat_mode_name(), next.requested ? "ON" : "OFF", heat_reason_name(next.reason));
    }
}

void run_control(void *)
{
    for (;;) {
        xSemaphoreTake(control_mutex, portMAX_DELAY);
        refresh_control();
        xSemaphoreGive(control_mutex);
        // Ошибка и новый замер будят задачу, таймаут проверяет возраст даже без пакетов.
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
    }
}
}

const char *heat_reason_name(HeatReason reason)
{
    switch (reason) {
        case HeatReason::unconfigured: return "unconfigured";
        case HeatReason::disabled: return "disabled";
        case HeatReason::waiting_for_sample: return "waiting_for_sample";
        case HeatReason::sensor_error: return "sensor_error";
        case HeatReason::stale: return "stale";
        case HeatReason::setpoint_met: return "setpoint_met";
        case HeatReason::hysteresis: return "hysteresis";
        case HeatReason::startup_delay: return "startup_delay";
        case HeatReason::minimum_off: return "minimum_off";
        case HeatReason::minimum_on: return "minimum_on";
        case HeatReason::below_setpoint: return "below_setpoint";
    }
    return "unconfigured";
}

const char *heat_mode_name()
{
    return automatic_relay ? "relay_auto" : "simulation";
}

HeatSnapshot heat_snapshot()
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    const auto snapshot = current;
    xSemaphoreGive(control_mutex);
    return snapshot;
}

int64_t read_heat_transitions(HeatTransitionLog &log)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    log = transitions;
    const auto uptime_ms = esp_timer_get_time() / 1000;
    xSemaphoreGive(control_mutex);
    return uptime_ms;
}

bool update_heat_settings(const HeatSettingsUpdate &update, HeatSnapshot &snapshot)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    auto settings = update.settings;
    if (!update.includes_timings) {
        settings.timings = current.settings.timings;
    }
    if (!settings.enabled && current.settings.enabled) {
        current.settings.enabled = false;
        refresh_control();
    }
    const bool saved = save_settings(settings);
    if (saved) {
        current.settings = settings;
        refresh_control();
        snapshot = current;
    }
    xSemaphoreGive(control_mutex);
    return saved;
}

void notify_heat_control(std::size_t index)
{
    if (control_task && index == room_index) {
        xTaskNotifyGive(control_task);
    }
}

void start_heat_control()
{
#if SMARTHEAT_RELAY_AUTO
    ESP_ERROR_CHECK(gpio_set_level(relay_pin, 0));
    gpio_config_t config{};
    config.pin_bit_mask = 1ULL << relay_pin;
    config.mode = GPIO_MODE_OUTPUT;
    config.pull_down_en = GPIO_PULLDOWN_ENABLE;
    ESP_ERROR_CHECK(gpio_config(&config));
#endif
    load_settings();
    if (automatic_relay) {
        state.startup_until_us = esp_timer_get_time() + current.settings.timings.startup_delay_s * heat_second_us;
    }
    control_mutex = xSemaphoreCreateMutexStatic(&control_mutex_storage);
    configASSERT(control_mutex);
    for (std::size_t i = 1; i < std::size(satellite_ids); ++i) {
        if (std::string_view(satellite_ids[i]) == heat_room_node_id) {
            room_index = i - 1;
            refresh_control();
            if (xTaskCreate(run_control, "heat_control", 3072, nullptr, 5, &control_task) != pdPASS) {
                ESP_ERROR_CHECK(ESP_ERR_NO_MEM);
            }
            return;
        }
    }
}
