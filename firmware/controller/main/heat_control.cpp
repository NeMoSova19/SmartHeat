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
#include "local_config.h"

namespace {
constexpr char tag[] = "heat_control";
constexpr char nvs_namespace[] = "heating";
constexpr char nvs_timings_key[] = "timings_v1";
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
HeatSnapshot current{
    {!automatic_relay && heat_room_node_id[0] != '\0', heat_setpoint_centi_c, 0},
    {},
    false,
};

void load_timings()
{
    nvs_handle_t storage{};
    auto result = nvs_open(nvs_namespace, NVS_READONLY, &storage);
    HeatTimings timings{};
    std::size_t size = sizeof(timings);
    if (result == ESP_OK) {
        result = nvs_get_blob(storage, nvs_timings_key, &timings, &size);
        nvs_close(storage);
    }
    if (result == ESP_OK && size == sizeof(timings) && valid_heat_delay(timings.startup_delay_s) &&
        valid_heat_delay(timings.minimum_off_s) && valid_heat_delay(timings.minimum_on_s)) {
        current.settings.timings = timings;
    } else if (result != ESP_ERR_NVS_NOT_FOUND) {
        ESP_LOGW(tag, "Using default timings: invalid or unreadable NVS record (%s)", esp_err_to_name(result));
    }
}

bool save_timings(const HeatTimings &timings)
{
    const auto &previous = current.settings.timings;
    if (timings.startup_delay_s == previous.startup_delay_s && timings.minimum_off_s == previous.minimum_off_s &&
        timings.minimum_on_s == previous.minimum_on_s) {
        return true;
    }
    nvs_handle_t storage{};
    auto result = nvs_open(nvs_namespace, NVS_READWRITE, &storage);
    if (result == ESP_OK) {
        result = nvs_set_blob(storage, nvs_timings_key, &timings, sizeof(timings));
        if (result == ESP_OK) {
            result = nvs_commit(storage);
        }
        nvs_close(storage);
    }
    if (result != ESP_OK) {
        ESP_LOGE(tag, "Could not save timings: %s", esp_err_to_name(result));
    }
    return result == ESP_OK;
}

// Вызывается под мьютексом, чтобы команда реле и снимок API менялись вместе.
void refresh_control()
{
    if (heat_room_node_id[0] == '\0') {
        return;
    }
    const auto previous = current.decision;
    const auto reading = satellite_reading(room_index);
    const auto next = evaluate_heat(state, reading, current.settings, esp_timer_get_time());
#if SMARTHEAT_RELAY_AUTO
    if (current.relay_commanded != next.requested) {
        ESP_ERROR_CHECK(gpio_set_level(relay_pin, next.requested));
        current.relay_commanded = next.requested;
    }
#endif
    current.decision = next;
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

bool update_heat_settings(const HeatSettingsUpdate &update, HeatSnapshot &snapshot)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    const bool saved = !update.includes_timings || save_timings(update.settings.timings);
    if (saved) {
        const auto timings = update.includes_timings ? update.settings.timings : current.settings.timings;
        current.settings = update.settings;
        current.settings.timings = timings;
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
    load_timings();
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
