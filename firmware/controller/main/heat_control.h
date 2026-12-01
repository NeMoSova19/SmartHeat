#pragma once

#include "satellites.h"

enum class HeatReason {
    unconfigured,
    waiting_for_sample,
    sensor_error,
    stale,
    setpoint_met,
    minimum_off,
    below_setpoint,
};

struct HeatDecision {
    bool requested{};
    HeatReason reason{HeatReason::unconfigured};
};

struct HeatState {
    HeatDecision decision{};
    int64_t off_since_us{};
};

constexpr HeatDecision evaluate_heat(HeatState &state, const SatelliteReading &reading,
                                     int setpoint_centi_c, int64_t now_us)
{
    constexpr int64_t minimum_off_us = 180'000'000;
    HeatDecision next{};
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
            if (reading.temperature_centi_c >= setpoint_centi_c) {
                next.reason = HeatReason::setpoint_met;
            } else if (!state.decision.requested && now_us - state.off_since_us < minimum_off_us) {
                next.reason = HeatReason::minimum_off;
            } else {
                next = {true, HeatReason::below_setpoint};
            }
            break;
    }
    if (state.decision.requested && !next.requested) {
        state.off_since_us = now_us;
    }
    state.decision = next;
    return next;
}

const char *heat_reason_name(HeatReason reason);
HeatDecision heat_decision();
void start_heat_control();
void notify_heat_control(std::size_t index);
