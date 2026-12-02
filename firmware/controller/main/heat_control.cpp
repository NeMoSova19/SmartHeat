#include <algorithm>
#include <sys/time.h>
#include <atomic>
#include <cstring>
#include <iterator>

#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"

#include "heat_control.h"
#include "heat_log.h"
#include "history.h"
#include "local_config.h"
#include "network_time.h"
#include "regulation.h"
#include "settings_store.h"

namespace {
constexpr char tag[] = "heat_control";
constexpr char nvs_namespace[] = "heating";
constexpr char nvs_timings_key[] = "timings_v1";
constexpr char nvs_settings_key[] = "settings_v2";
constexpr char nvs_settings_legacy_key[] = "settings_v1";
struct StoredHeatSettings {
    int32_t setpoint_centi_c{};
    int32_t hysteresis_centi_c{};
    HeatTimings timings{};
    int32_t freshness_s{default_freshness_s};
};
struct StoredHeatTimingsLegacy {
    int32_t startup_delay_s{};
    int32_t minimum_off_s{};
    int32_t minimum_on_s{};

    HeatTimings timings() const { return {startup_delay_s, minimum_off_s, minimum_on_s}; }
};
struct StoredHeatSettingsLegacy {
    int32_t setpoint_centi_c{};
    int32_t hysteresis_centi_c{};
    StoredHeatTimingsLegacy timings{};
};

constexpr auto relay_pin = GPIO_NUM_21;
TaskHandle_t control_task{};
std::atomic<uint32_t> control_cycles{};
bool maintenance{};
constexpr int room_count = std::size(satellite_ids) - 1;
StaticSemaphore_t control_mutex_storage{};
SemaphoreHandle_t control_mutex{};
struct HeatRun {
    HeatState state;
    HeatTransitionLog transitions;
};
HeatRun relay_run{};
HeatRun simulation_run{};
PidState pid;
RegulationSnapshot regulation;
bool observed_feedback{};
bool feedback_available{};
uint32_t previous_sources{};
int previous_coldest{-1};
struct StoredRegulation {
    RegulationSnapshot snapshot{};
    char selected_node[18]{};
};
bool settings_stored{};
HeatSnapshot current{{false, heat_setpoint_centi_c, 0}, {}, false};

HeatRun &active_run()
{
    return current.mode == HeatMode::relay_auto ? relay_run : simulation_run;
}

template <typename Record>
esp_err_t load_record(nvs_handle_t storage, const char *key, Record &record)
{
    std::size_t size = sizeof(record);
    const auto result = nvs_get_blob(storage, key, &record, &size);
    return result == ESP_OK && size != sizeof(record) ? ESP_ERR_NVS_INVALID_LENGTH : result;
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
        valid_heat_hysteresis(saved.hysteresis_centi_c) && valid_heat_timings(saved.timings) &&
        valid_heat_freshness(saved.freshness_s)) {
        current.settings.setpoint_centi_c = saved.setpoint_centi_c;
        current.settings.hysteresis_centi_c = saved.hysteresis_centi_c;
        current.settings.timings = saved.timings;
        current.settings.freshness_s = saved.freshness_s;
        settings_stored = true;
    } else {
        StoredHeatSettingsLegacy legacy_settings{};
        const auto legacy_settings_result = load_record(storage, nvs_settings_legacy_key, legacy_settings);
        const auto converted_timings = legacy_settings.timings.timings();
        if (legacy_settings_result == ESP_OK && valid_heat_setpoint(legacy_settings.setpoint_centi_c) &&
            valid_heat_hysteresis(legacy_settings.hysteresis_centi_c) && valid_heat_timings(converted_timings)) {
            current.settings.setpoint_centi_c = legacy_settings.setpoint_centi_c;
            current.settings.hysteresis_centi_c = legacy_settings.hysteresis_centi_c;
            current.settings.timings = converted_timings;
        } else {
            if (result != ESP_ERR_NVS_NOT_FOUND || legacy_settings_result != ESP_ERR_NVS_NOT_FOUND) {
                ESP_LOGW(tag, "Stored heating settings are invalid or unreadable");
            }
            StoredHeatTimingsLegacy legacy{};
            const auto legacy_result = load_record(storage, nvs_timings_key, legacy);
            if (legacy_result == ESP_OK && valid_heat_timings(legacy.timings())) {
                current.settings.timings = legacy.timings();
            } else if (legacy_result != ESP_ERR_NVS_NOT_FOUND) {
                ESP_LOGW(tag, "Stored legacy timings are invalid or unreadable");
            }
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
        timings.minimum_off_s == previous.timings.minimum_off_s && timings.minimum_on_s == previous.timings.minimum_on_s &&
        timings.maximum_on_s == previous.timings.maximum_on_s && settings.freshness_s == previous.freshness_s) {
        return true;
    }
    const StoredHeatSettings record{settings.setpoint_centi_c, settings.hysteresis_centi_c, timings, settings.freshness_s};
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

int node_index(const char *node_id)
{
    for (int index = 0; index < room_count; ++index) {
        if (std::strcmp(satellite_ids[index + 1], node_id) == 0) {
            return index;
        }
    }
    return -1;
}

bool save_regulation(const RegulationSnapshot &snapshot)
{
    StoredRegulation record{snapshot};
    if (snapshot.settings.room_index >= 0) {
        std::strcpy(record.selected_node, satellite_ids[snapshot.settings.room_index + 1]);
    }
    return write_setting(nvs_namespace, "regulation_v1", record);
}

struct Feedback {
    SatelliteReading reading{};
    int node{-1};
    uint32_t sources{};
};

Feedback control_feedback(const Regulation &settings, int64_t now_us, int freshness_s)
{
    Feedback result{};
    if (settings.strategy == RoomStrategy::single_room) {
        const auto index = settings.room_index;
        if (index >= 0 && satellite_config(index).room) {
            result = {satellite_reading(index), index, uint32_t{1} << (index % 32)};
        }
        return result;
    }
    int sum{};
    int total_weight{};
    for (int index = 0; index < room_count; ++index) {
        const auto config = satellite_config(index);
        if (!config.room || (settings.strategy == RoomStrategy::weighted_average && config.weight == 0)) {
            continue;
        }
        const auto reading = satellite_reading(index);
        if (reading_status(reading, now_us, freshness_s) != ReadingStatus::fresh) {
            continue;
        }
        if (!result.sources || reading.temperature_centi_c < result.reading.temperature_centi_c) {
            result.reading = reading;
            result.node = index;
        }
        result.sources |= uint32_t{1} << (index % 32);
        sum += config.weight * reading.temperature_centi_c;
        total_weight += config.weight;
    }
    if (settings.strategy == RoomStrategy::weighted_average && total_weight) {
        result.reading = {now_us, 0, (sum + (sum >= 0 ? total_weight / 2 : -total_weight / 2)) / total_weight, 0, true};
        result.node = -1;
    }
    return result;
}

int scheduled_setpoint(int base, int64_t utc_s)
{
    const auto &settings = regulation.settings;
    current.profile = settings.schedule ? "waiting_for_time" : "manual";
    if (settings.schedule && utc_s) {
        const auto period = schedule_period(settings, utc_s);
        current.profile = period.day ? "day" : "night";
        if (utc_s < regulation.override_until_utc_s) {
            return regulation.override_centi_c;
        }
        if (regulation.override_until_utc_s && !maintenance) {
            regulation.override_until_utc_s = 0;
            if (!save_regulation(regulation)) {
                ESP_LOGW(tag, "Could not clear expired temperature override");
            }
        }
        return period.day ? settings.day_centi_c : settings.night_centi_c;
    }
    return base;
}

// Вызывается под мьютексом, чтобы команда реле и снимок API менялись вместе.
void refresh_control()
{
    auto &run = active_run();
    auto &state = run.state;
    const auto previous = state.decision;
    const auto now_us = esp_timer_get_time();
    const auto &params = regulation.settings;
    auto settings = current.settings;
    const auto feedback = control_feedback(params, now_us, settings.freshness_s);
    const auto &reading = feedback.reading;
    const bool fresh = reading_status(reading, now_us, settings.freshness_s) == ReadingStatus::fresh;
    settings.setpoint_centi_c = scheduled_setpoint(settings.setpoint_centi_c, current_utc_s());
    const bool configured = room_count > 0 && valid_heat_setpoint(settings.setpoint_centi_c);
    settings.enabled = settings.enabled && configured;
    bool pulse{};
    if (!maintenance && params.pid && settings.enabled && fresh) {
        if (feedback.sources != previous_sources || feedback.node != previous_coldest) {
            pid = {};
        }
        const bool blocked = now_us < state.startup_until_us ||
            (!previous.requested && state.last_off_us >= 0 && now_us < heat_off_until_us(state, settings.timings));
        pid.update(params, settings.setpoint_centi_c, reading.temperature_centi_c, now_us,
                   blocked || previous.reason == HeatReason::minimum_on);
        pulse = pid.request(params.window_s, settings.timings.minimum_on_s, settings.timings.minimum_off_s, now_us, blocked);
    } else {
        pid = {};
    }
    previous_sources = feedback.sources;
    previous_coldest = feedback.node;
    auto next = evaluate_heat(state, reading, settings, now_us, params.pid ? &pulse : nullptr, maintenance);
    if (next.reason == HeatReason::maximum_on) {
        pid.credit_s = 0;
        pid.window_end_us = pid.pulse_end_us = now_us;
    }
    if (!configured && !maintenance) {
        next.reason = HeatReason::unconfigured;
    }
    const bool command = heat_relay_command(current.mode, next);
    const bool relay_changed = current.relay_commanded != command;
    if (relay_changed) {
        ESP_ERROR_CHECK(gpio_set_level(relay_pin, command));
        current.relay_commanded = command;
    }
    current.decision = next;
    current.effective_setpoint = settings.setpoint_centi_c;
    current.feedback = reading;
    current.node_id = feedback.node >= 0 ? satellite_ids[feedback.node + 1] : nullptr;
    current.requested_permille = params.pid ? static_cast<int>(pid.duty * 1000 + 0.5) : next.requested * 1000;
    current.override_until_utc_s = regulation.override_until_utc_s;
    run.transitions.record(previous, next, reading, now_us, settings.freshness_s);
    const auto node = feedback.node >= 0 ? static_cast<uint8_t>(feedback.node) : no_history_node;
    if (relay_changed) {
        record_event(command ? EventCode::relay_on : EventCode::relay_off, node,
                     static_cast<uint8_t>(next.reason), reading, now_us, settings.freshness_s);
    }
    if (configured && (feedback_available != fresh || (!observed_feedback && settings.enabled))) {
        if (fresh || settings.enabled) {
            record_event(fresh ? EventCode::control_temperature_recovered : EventCode::no_control_temperature,
                         node, static_cast<uint8_t>(next.reason), reading, now_us, settings.freshness_s);
        }
        observed_feedback = true;
        feedback_available = fresh;
    }
    if (previous.reason != next.reason || previous.requested != next.requested) {
        ESP_LOGI(tag, "mode=%s requested=%s relay=%s reason=%s", heat_mode_name(current.mode),
                 next.requested ? "ON" : "OFF", command ? "ON" : "OFF", heat_reason_name(next.reason));
    }
}

void run_control(void *)
{
    ESP_ERROR_CHECK(esp_task_wdt_add(nullptr));
    for (;;) {
        xSemaphoreTake(control_mutex, portMAX_DELAY);
        refresh_control();
        const auto freshness_s = current.settings.freshness_s;
        const auto maximum_on_s = current.settings.timings.maximum_on_s;
        const auto deadline_us = current.decision.requested && maximum_on_s
            ? active_run().state.last_on_us + maximum_on_s * heat_second_us : 0;
        xSemaphoreGive(control_mutex);
        check_sensor_events(freshness_s);
        ++control_cycles;
        ESP_ERROR_CHECK(esp_task_wdt_reset());
        // Проверяем возраст раз в секунду и просыпаемся раньше, если истекает лимит ВКЛ.
        const auto wait_ms = deadline_us ? std::min<int64_t>(1000, heat_remaining_ms(deadline_us, esp_timer_get_time()))
                                         : 1000;
        if (wait_ms > 0) {
            ulTaskNotifyTake(pdTRUE, std::max<TickType_t>(1, pdMS_TO_TICKS(wait_ms)));
        }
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
        case HeatReason::maximum_on: return "maximum_on";
        case HeatReason::below_setpoint: return "below_setpoint";
        case HeatReason::pid_pulse: return "pid_pulse";
        case HeatReason::pid_idle: return "pid_idle";
        case HeatReason::maintenance: return "maintenance";
    }
    return "unconfigured";
}

const char *heat_mode_name(HeatMode mode)
{
    return mode == HeatMode::relay_auto ? "relay_auto" : "simulation";
}

HeatSnapshot heat_snapshot()
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    auto snapshot = current;
    const auto now_ms = esp_timer_get_time() / 1000;
    snapshot.duty_interval_ms = std::min<int64_t>(now_ms, regulation.settings.window_s * 1000LL);
    snapshot.applied_permille = active_run().transitions.duty_permille(now_ms - snapshot.duty_interval_ms, now_ms);
    xSemaphoreGive(control_mutex);
    return snapshot;
}

RegulationSnapshot regulation_snapshot()
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    const auto snapshot = regulation;
    xSemaphoreGive(control_mutex);
    return snapshot;
}

RegulationResult update_regulation(const Regulation &settings, int64_t expires_utc_ms)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    if (remote_request_expired(expires_utc_ms) || (expires_utc_ms && maintenance)) {
        const auto result = maintenance ? RegulationResult::maintenance : RegulationResult::expired;
        xSemaphoreGive(control_mutex);
        return result;
    }
    auto next = regulation;
    const auto &previous = regulation.settings;
    if (!settings.schedule || previous.day_start_min != settings.day_start_min ||
        previous.night_start_min != settings.night_start_min || previous.utc_offset_min != settings.utc_offset_min) {
        next.override_until_utc_s = 0;
    }
    next.settings = settings;
    const bool saved = save_regulation(next);
    if (saved) {
        regulation = next;
        pid = {};
        refresh_control();
    }
    xSemaphoreGive(control_mutex);
    return saved ? RegulationResult::saved : RegulationResult::storage_failed;
}

OverrideResult update_temperature_override(int centi_c, int64_t expires_utc_ms)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    auto next = regulation;
    const auto utc_s = current_utc_s();
    timeval wall{};
    if (expires_utc_ms) {
        gettimeofday(&wall, nullptr);
    }
    const int64_t now_ms = int64_t{wall.tv_sec} * 1000 + wall.tv_usec / 1000;
    auto result = OverrideResult::schedule_unavailable;
    if (expires_utc_ms && maintenance) {
        result = OverrideResult::maintenance;
    } else if (expires_utc_ms && (!utc_s || now_ms >= expires_utc_ms)) {
        result = OverrideResult::expired;
    } else if (!centi_c || (utc_s && next.settings.schedule)) {
        next.override_centi_c = centi_c;
        next.override_until_utc_s = centi_c ? schedule_period(next.settings, utc_s).next_utc_s : 0;
        if (save_regulation(next)) {
            regulation = next;
            refresh_control();
            result = OverrideResult::saved;
        } else {
            result = OverrideResult::storage_failed;
        }
    }
    xSemaphoreGive(control_mutex);
    return result;
}

int64_t read_heat_transitions(HeatTransitionLog &log, HeatMode &mode)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    log = active_run().transitions;
    mode = current.mode;
    const auto uptime_ms = esp_timer_get_time() / 1000;
    xSemaphoreGive(control_mutex);
    return uptime_ms;
}

HeatSettingsResult update_heat_settings(const HeatSettingsUpdate &update, int64_t expires_utc_ms)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    if (remote_request_expired(expires_utc_ms)) {
        xSemaphoreGive(control_mutex);
        return HeatSettingsResult::expired;
    }
    auto settings = update.settings;
    if (!update.allows_mode(current.mode) || (maintenance && settings.enabled)) {
        const auto result = maintenance ? HeatSettingsResult::maintenance : HeatSettingsResult::disable_to_change_mode;
        xSemaphoreGive(control_mutex);
        return result;
    }
    if (!update.includes_timings) {
        settings.timings = current.settings.timings;
    }
    settings.timings.maximum_on_s = update.maximum_on_s.value_or(current.settings.timings.maximum_on_s);
    settings.freshness_s = update.freshness_s.value_or(current.settings.freshness_s);
    if (!valid_heat_timings(settings.timings) || !valid_heat_freshness(settings.freshness_s)) {
        xSemaphoreGive(control_mutex);
        return HeatSettingsResult::invalid_settings;
    }
    if (!settings.enabled && current.settings.enabled) {
        current.settings.enabled = false;
        refresh_control();
    }
    const bool saved = save_settings(settings);
    if (saved) {
        current.settings = settings;
        current.mode = update.mode.value_or(current.mode);
        refresh_control();
    }
    xSemaphoreGive(control_mutex);
    if (saved) {
        notify_heat_control();
    }
    return saved ? HeatSettingsResult::saved : HeatSettingsResult::storage_failed;
}

const char *set_remote_control_enabled(bool enabled, int64_t expires_utc_ms)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    timeval wall{};
    gettimeofday(&wall, nullptr);
    const int64_t now_ms = int64_t{wall.tv_sec} * 1000 + wall.tv_usec / 1000;
    const char *result = "applied";
    if (!current_utc_s() || now_ms >= expires_utc_ms) {
        result = "expired";
    } else if (maintenance && enabled) {
        result = "maintenance";
    } else if (enabled && room_count == 0) {
        result = "invalid_settings";
    } else {
        current.settings.enabled = enabled;
        refresh_control();
    }
    xSemaphoreGive(control_mutex);
    return result;
}

void notify_heat_control()
{
    if (control_task) {
        xTaskNotifyGive(control_task);
    }
}

void set_heat_maintenance(bool enabled)
{
    xSemaphoreTake(control_mutex, portMAX_DELAY);
    maintenance = enabled;
    refresh_control();
    xSemaphoreGive(control_mutex);
}

uint32_t heat_control_cycles()
{
    return control_cycles.load();
}

void init_heat_output()
{
    ESP_ERROR_CHECK(gpio_set_level(relay_pin, 0));
    gpio_config_t config{};
    config.pin_bit_mask = 1ULL << relay_pin;
    config.mode = GPIO_MODE_OUTPUT;
    config.pull_down_en = GPIO_PULLDOWN_ENABLE;
    ESP_ERROR_CHECK(gpio_config(&config));
}

void start_heat_control(bool initially_in_maintenance)
{
    load_settings();
    regulation.settings.room_index = node_index(heat_room_node_id);
    StoredRegulation stored{};
    if (read_setting(nvs_namespace, "regulation_v1", stored) && stored.selected_node[17] == '\0') {
        stored.snapshot.settings.room_index = node_index(stored.selected_node);
        if (valid_regulation(stored.snapshot.settings, room_count) &&
            (!stored.snapshot.override_until_utc_s || valid_heat_setpoint(stored.snapshot.override_centi_c))) {
            regulation = stored.snapshot;
        }
    }
    relay_run.state.startup_until_us = esp_timer_get_time() + current.settings.timings.startup_delay_s * heat_second_us;
    control_mutex = xSemaphoreCreateMutexStatic(&control_mutex_storage);
    configASSERT(control_mutex);
    maintenance = initially_in_maintenance;
    refresh_control();
    if (xTaskCreate(run_control, "heat_control", 4096, nullptr, 5, &control_task) != pdPASS) {
        ESP_ERROR_CHECK(ESP_ERR_NO_MEM);
    }
}
