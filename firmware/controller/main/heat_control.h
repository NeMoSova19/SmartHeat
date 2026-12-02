#pragma once

#include "satellites.h"

enum class HeatReason {
    unconfigured,
    disabled,
    waiting_for_sample,
    sensor_error,
    stale,
    setpoint_met,
    hysteresis,
    minimum_off,
    below_setpoint,
};

struct HeatSettings {
    bool enabled{};
    int setpoint_centi_c{};
    int hysteresis_centi_c{};
};

constexpr int heat_setpoint_min_centi_c = 1500;
constexpr int heat_setpoint_max_centi_c = 3500;
constexpr int heat_hysteresis_max_centi_c = 100;
constexpr int64_t heat_minimum_off_us = 180'000'000;

struct HeatDecision {
    bool requested{};
    HeatReason reason{HeatReason::unconfigured};
    int64_t minimum_off_remaining_ms{};
};

struct HeatState {
    HeatDecision decision{};
    int64_t off_since_us{};
};

struct HeatSnapshot {
    HeatSettings settings;
    HeatDecision decision;
    bool relay_commanded{};
};

constexpr HeatDecision evaluate_heat(HeatState &state, const SatelliteReading &reading,
                                     const HeatSettings &settings, int64_t now_us)
{
    HeatDecision next{};
    if (!settings.enabled) {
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
                if (reading.temperature_centi_c >= settings.setpoint_centi_c) {
                    next.reason = HeatReason::setpoint_met;
                } else if (!state.decision.requested &&
                           reading.temperature_centi_c > settings.setpoint_centi_c - settings.hysteresis_centi_c) {
                    next.reason = HeatReason::hysteresis;
                } else if (!state.decision.requested && now_us - state.off_since_us < heat_minimum_off_us) {
                    next.reason = HeatReason::minimum_off;
                } else {
                    next = {true, HeatReason::below_setpoint};
                }
                break;
        }
    }
    if (state.decision.requested && !next.requested) {
        state.off_since_us = now_us;
    }
    const auto remaining_us = heat_minimum_off_us - (now_us - state.off_since_us);
    if (!next.requested && remaining_us > 0) {
        next.minimum_off_remaining_ms = (remaining_us + 999) / 1000;
    }
    state.decision = next;
    return next;
}

const char *heat_reason_name(HeatReason reason);
const char *heat_mode_name();
HeatSnapshot heat_snapshot();
HeatSnapshot update_heat_settings(const HeatSettings &settings);
void start_heat_control();
void notify_heat_control(std::size_t index);
