#pragma once

#include <optional>

#include "satellites.h"

enum class HeatMode { relay_auto, simulation };
enum class HeatSettingsResult { saved, disable_to_change_mode, maintenance, storage_failed };

enum class HeatReason {
    unconfigured,
    disabled,
    waiting_for_sample,
    sensor_error,
    stale,
    setpoint_met,
    hysteresis,
    startup_delay,
    minimum_off,
    minimum_on,
    below_setpoint,
    pid_pulse,
    pid_idle,
    maintenance,
};

constexpr int heat_setpoint_min_centi_c = 1500;
constexpr int heat_setpoint_max_centi_c = 3500;
constexpr int heat_hysteresis_max_centi_c = 100;
constexpr int heat_delay_max_s = 3600;
constexpr int64_t heat_second_us = 1'000'000;

struct HeatTimings {
    int32_t startup_delay_s{180};
    int32_t minimum_off_s{180};
    int32_t minimum_on_s{};
};

struct HeatSettings {
    bool enabled{};
    int setpoint_centi_c{};
    int hysteresis_centi_c{};
    HeatTimings timings{};
};

struct HeatSettingsUpdate {
    HeatSettings settings{};
    bool includes_timings{};
    std::optional<HeatMode> mode;

    constexpr bool allows_mode(HeatMode current) const
    {
        return !settings.enabled || !mode || *mode == current;
    }
};

struct HeatDecision {
    bool requested{};
    HeatReason reason{HeatReason::unconfigured};
    int64_t startup_delay_remaining_ms{};
    int64_t minimum_off_remaining_ms{};
    int64_t minimum_on_remaining_ms{};
};

struct HeatState {
    HeatDecision decision{};
    int64_t startup_until_us{};
    int64_t last_on_us{-1};
    int64_t last_off_us{-1};
};

struct HeatSnapshot {
    HeatSettings settings;
    HeatDecision decision;
    bool relay_commanded{};
    int effective_setpoint{};
    SatelliteReading feedback{};
    const char *node_id{};
    int requested_permille{};
    int applied_permille{-1};
    int64_t duty_interval_ms{};
    const char *profile{"manual"};
    int64_t override_until_utc_s{};
    HeatMode mode{HeatMode::relay_auto};
};

constexpr bool heat_relay_command(HeatMode mode, const HeatDecision &decision)
{
    return mode == HeatMode::relay_auto && decision.requested;
}

constexpr bool valid_heat_delay(int seconds)
{
    return seconds >= 0 && seconds <= heat_delay_max_s;
}

constexpr bool valid_heat_setpoint(int setpoint)
{
    return setpoint >= heat_setpoint_min_centi_c && setpoint <= heat_setpoint_max_centi_c;
}

constexpr bool valid_heat_hysteresis(int hysteresis)
{
    return hysteresis >= 0 && hysteresis <= heat_hysteresis_max_centi_c;
}

constexpr int64_t heat_remaining_ms(int64_t until_us, int64_t now_us)
{
    return until_us > now_us ? (until_us - now_us + 999) / 1000 : 0;
}

constexpr HeatDecision evaluate_heat(HeatState &state, const SatelliteReading &reading,
                                     const HeatSettings &settings, int64_t now_us,
                                     const bool *pid_request = nullptr, bool maintenance = false)
{
    HeatDecision next{};
    const auto &timings = settings.timings;
    const bool was_requested = state.decision.requested;
    const auto on_until_us = state.last_on_us + timings.minimum_on_s * heat_second_us;
    const auto off_until_us = state.last_off_us + timings.minimum_off_s * heat_second_us;
    next.startup_delay_remaining_ms = heat_remaining_ms(state.startup_until_us, now_us);
    if (maintenance) {
        next.reason = HeatReason::maintenance;
    } else if (!settings.enabled) {
        next.reason = HeatReason::disabled;
    } else {
        switch (reading_status(reading, now_us)) {
            case ReadingStatus::waiting:
                next.reason = HeatReason::waiting_for_sample;
                break;
            case ReadingStatus::sensor_error:
                next.reason = HeatReason::sensor_error;
                break;
            case ReadingStatus::stale:
                next.reason = HeatReason::stale;
                break;
            case ReadingStatus::fresh:
                if (pid_request ? !*pid_request : reading.temperature_centi_c >= settings.setpoint_centi_c) {
                    next.reason = pid_request ? HeatReason::pid_idle : HeatReason::setpoint_met;
                    if (was_requested && now_us < on_until_us) {
                        next.requested = true;
                        next.reason = HeatReason::minimum_on;
                        next.minimum_on_remaining_ms = heat_remaining_ms(on_until_us, now_us);
                    }
                } else if (!pid_request && !was_requested &&
                           reading.temperature_centi_c > settings.setpoint_centi_c - settings.hysteresis_centi_c) {
                    next.reason = HeatReason::hysteresis;
                } else if (next.startup_delay_remaining_ms > 0) {
                    next.reason = HeatReason::startup_delay;
                } else if (!was_requested && state.last_off_us >= 0 && now_us < off_until_us) {
                    next.reason = HeatReason::minimum_off;
                } else {
                    next.requested = true;
                    next.reason = pid_request ? HeatReason::pid_pulse : HeatReason::below_setpoint;
                }
                break;
        }
    }
    if (next.requested != was_requested) {
        if (next.requested) {
            state.last_on_us = now_us;
        } else {
            state.last_off_us = now_us;
        }
    }
    if (!next.requested && state.last_off_us >= 0) {
        next.minimum_off_remaining_ms = heat_remaining_ms(state.last_off_us + timings.minimum_off_s * heat_second_us, now_us);
    }
    state.decision = next;
    return next;
}

const char *heat_reason_name(HeatReason reason);
const char *heat_mode_name(HeatMode mode);
HeatSnapshot heat_snapshot();
HeatSettingsResult update_heat_settings(const HeatSettingsUpdate &update);
void init_heat_output();
void start_heat_control(bool maintenance = false);
void notify_heat_control();
void set_heat_maintenance(bool enabled);
uint32_t heat_control_cycles();
