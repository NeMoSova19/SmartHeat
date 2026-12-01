#include <iterator>
#include <string_view>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "heat_control.h"
#include "local_config.h"

namespace {
constexpr char tag[] = "heat_control";
TaskHandle_t control_task{};
std::size_t room_index{};
HeatDecision current;
portMUX_TYPE control_lock = portMUX_INITIALIZER_UNLOCKED;

void run_control(void *)
{
    HeatState state{};
    for (;;) {
        const auto previous = state.decision;
        const auto reading = satellite_reading(room_index);
        const auto next = evaluate_heat(state, reading, heat_setpoint_centi_c, esp_timer_get_time());
        portENTER_CRITICAL(&control_lock);
        current = next;
        portEXIT_CRITICAL(&control_lock);
        if (previous.reason != next.reason || previous.requested != next.requested) {
            ESP_LOGI(tag, "simulation=%s reason=%s",
                     next.requested ? "ON" : "OFF", heat_reason_name(next.reason));
        }
        // Ошибка и новый замер будят задачу, таймаут проверяет возраст даже без пакетов.
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
    }
}
}

const char *heat_reason_name(HeatReason reason)
{
    switch (reason) {
        case HeatReason::unconfigured: return "unconfigured";
        case HeatReason::waiting_for_sample: return "waiting_for_sample";
        case HeatReason::sensor_error: return "sensor_error";
        case HeatReason::stale: return "stale";
        case HeatReason::setpoint_met: return "setpoint_met";
        case HeatReason::minimum_off: return "minimum_off";
        case HeatReason::below_setpoint: return "below_setpoint";
    }
    return "unconfigured";
}

HeatDecision heat_decision()
{
    portENTER_CRITICAL(&control_lock);
    const auto decision = current;
    portEXIT_CRITICAL(&control_lock);
    return decision;
}

void notify_heat_control(std::size_t index)
{
    if (control_task && index == room_index) {
        xTaskNotifyGive(control_task);
    }
}

void start_heat_control()
{
    for (std::size_t i = 1; i < std::size(satellite_ids); ++i) {
        if (std::string_view(satellite_ids[i]) == heat_room_node_id) {
            room_index = i - 1;
            if (xTaskCreate(run_control, "heat_control", 3072, nullptr, 5, &control_task) != pdPASS) {
                ESP_LOGE(tag, "Unable to start heat simulation");
            }
            return;
        }
    }
}
