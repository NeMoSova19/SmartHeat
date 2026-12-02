#include "heat_control.h"

namespace {
constexpr int64_t second = 1'000'000;
constexpr HeatSettings settings{true, 2350, 30};

constexpr SatelliteReading sample(int64_t now, int temperature = 2300, bool ok = true)
{
    return {now, 1, temperature, 4500, ok};
}

constexpr bool test_first_request_after_saving()
{
    HeatState state{};
    const auto stopped = evaluate_heat(state, sample(second), {false, 2400, 0}, second);
    const auto satisfied = evaluate_heat(state, sample(2 * second), {true, 2200, 0}, 2 * second);
    if (stopped.minimum_off_remaining_ms != 0 || satisfied.minimum_off_remaining_ms != 0) {
        return false;
    }
    const auto first = evaluate_heat(state, sample(3 * second), settings, 3 * second);
    return first.requested && first.reason == HeatReason::below_setpoint && first.minimum_off_remaining_ms == 0;
}

constexpr bool test_startup_pause()
{
    HeatState state{};
    state.startup_until_us = 15 * second;
    if (evaluate_heat(state, {}, settings, second).reason != HeatReason::waiting_for_sample) {
        return false;
    }
    const auto during_pause = evaluate_heat(state, sample(14 * second), settings, 14 * second);
    if (during_pause.requested || during_pause.reason != HeatReason::startup_delay ||
        during_pause.startup_delay_remaining_ms != 1000 || during_pause.minimum_off_remaining_ms != 0) {
        return false;
    }
    return evaluate_heat(state, sample(15 * second), settings, 15 * second).requested;
}

constexpr bool test_configurable_minimum_times()
{
    HeatState state{};
    HeatSettings custom{true, 2350, 30, {0, 20, 10}};
    if (!evaluate_heat(state, sample(second), custom, second).requested) {
        return false;
    }
    const auto held = evaluate_heat(state, sample(3 * second, 2350), custom, 3 * second);
    if (!held.requested || held.reason != HeatReason::minimum_on || held.minimum_on_remaining_ms != 8000) {
        return false;
    }
    const auto stopped = evaluate_heat(state, sample(11 * second, 2350), custom, 11 * second);
    if (stopped.requested || stopped.minimum_off_remaining_ms != 20'000) {
        return false;
    }
    const auto waiting = evaluate_heat(state, sample(12 * second), custom, 12 * second);
    if (waiting.requested || waiting.reason != HeatReason::minimum_off || waiting.minimum_off_remaining_ms != 19'000) {
        return false;
    }
    // Новая длительность отсчитывается от фактического перехода в OFF.
    custom.timings.minimum_off_s = 3;
    const auto shortened = evaluate_heat(state, sample(13 * second), custom, 13 * second);
    return shortened.minimum_off_remaining_ms == 1000 &&
           evaluate_heat(state, sample(14 * second), custom, 14 * second).requested;
}

constexpr bool test_hysteresis()
{
    HeatState state{};
    const auto now = 200 * second;
    const auto within_band = evaluate_heat(state, sample(now, 2321), settings, now);
    if (within_band.requested || within_band.reason != HeatReason::hysteresis ||
        !evaluate_heat(state, sample(now, 2320), settings, now).requested) {
        return false;
    }
    if (!evaluate_heat(state, sample(now, 2349), settings, now).requested) {
        return false;
    }
    const auto satisfied = evaluate_heat(state, sample(now, 2350), settings, now);
    if (satisfied.requested || satisfied.reason != HeatReason::setpoint_met ||
        satisfied.minimum_off_remaining_ms != 180'000) {
        return false;
    }
    HeatState legacy{};
    return evaluate_heat(legacy, sample(now, 2349), {true, 2350, 0}, now).requested;
}

constexpr bool test_stale_and_recovery()
{
    HeatState state{};
    const auto now = 200 * second;
    const auto reading = sample(now);
    if (!evaluate_heat(state, reading, settings, now).requested ||
        !evaluate_heat(state, reading, settings, now + 90 * second).requested) {
        return false;
    }
    const auto stopped_at = now + 90 * second + 1;
    const auto stale = evaluate_heat(state, reading, settings, stopped_at);
    const auto recovered = evaluate_heat(state, sample(stopped_at + second), settings, stopped_at + second);
    if (stale.requested || stale.reason != HeatReason::stale || recovered.requested ||
        recovered.minimum_off_remaining_ms != 179'000) {
        return false;
    }
    const auto resumes_at = stopped_at + settings.timings.minimum_off_s * second;
    return evaluate_heat(state, sample(resumes_at), settings, resumes_at).requested;
}

constexpr bool test_disable_and_sensor_error()
{
    HeatState state{};
    const auto now = 200 * second;
    HeatSettings custom = settings;
    custom.timings.minimum_on_s = 3600;
    if (!evaluate_heat(state, sample(now), custom, now).requested) {
        return false;
    }
    HeatSettings disabled_settings = custom;
    disabled_settings.enabled = false;
    const auto disabled = evaluate_heat(state, sample(now + second), disabled_settings, now + second);
    const auto reenabled = evaluate_heat(state, sample(now + 2 * second), custom, now + 2 * second);
    if (disabled.requested || disabled.reason != HeatReason::disabled || reenabled.requested ||
        reenabled.reason != HeatReason::minimum_off || reenabled.minimum_off_remaining_ms != 179'000) {
        return false;
    }
    const auto later = now + 190 * second;
    if (!evaluate_heat(state, sample(later), custom, later).requested) {
        return false;
    }
    const auto error = evaluate_heat(state, sample(later, 2300, false), custom, later);
    return !error.requested && error.reason == HeatReason::sensor_error &&
           error.minimum_off_remaining_ms == 180'000;
}

static_assert(test_first_request_after_saving());
static_assert(test_startup_pause());
static_assert(test_configurable_minimum_times());
static_assert(test_hysteresis());
static_assert(test_stale_and_recovery());
static_assert(test_disable_and_sensor_error());
}

int main() {}
