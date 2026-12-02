#include <iterator>
#include <string_view>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#if SMARTHEAT_RELAY_AUTO
#include "driver/gpio.h"
#endif

#include "heat_control.h"
#include "local_config.h"

namespace {
constexpr char tag[] = "heat_control";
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
        case HeatReason::minimum_off: return "minimum_off";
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

HeatSnapshot update_heat_settings(const HeatSettings &settings)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    current.settings = settings;
    refresh_control();
    const auto snapshot = current;
    xSemaphoreGive(control_mutex);
    return snapshot;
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
    // После сброса неизвестно, когда завершился предыдущий физический запрос.
    state.minimum_off_until_us = esp_timer_get_time() + heat_minimum_off_us;
#endif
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
