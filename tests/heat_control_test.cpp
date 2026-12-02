#include "heat_control.h"
#include "heat_log.h"
#include "history.h"
#include "regulation.h"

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

constexpr bool test_maintenance_overrides_minimum_on()
{
    HeatState state{};
    const HeatSettings custom{true, 2350, 30, {0, 20, 60}};
    const bool pid_requested = true;
    if (!evaluate_heat(state, sample(second), custom, second, &pid_requested).requested) {
        return false;
    }
    const auto stopped = evaluate_heat(state, sample(2 * second), custom, 2 * second, &pid_requested, true);
    const auto resumed = evaluate_heat(state, sample(3 * second), custom, 3 * second, &pid_requested);
    return !stopped.requested && stopped.reason == HeatReason::maintenance &&
           !resumed.requested && resumed.reason == HeatReason::minimum_off &&
           resumed.minimum_off_remaining_ms == 19'000;
}

constexpr bool test_maximum_on_stops_both_algorithms()
{
    const HeatSettings limited{true, 2350, 30, {0, 0, 5, 5}};
    const bool pid_request = true;
    for (bool pid : {false, true}) {
        HeatState state{};
        const auto *request = pid ? &pid_request : nullptr;
        const auto first = evaluate_heat(state, sample(second), limited, second, request);
        const auto before = evaluate_heat(state, sample(5 * second), limited, 6 * second - 1, request);
        const auto stopped = evaluate_heat(state, sample(6 * second), limited, 6 * second, request);
        const auto waiting = evaluate_heat(state, sample(6 * second), limited, 6 * second + 1, request);
        const auto resumed = evaluate_heat(state, sample(7 * second), limited, 7 * second, request);
        if (!first.requested || first.maximum_on_remaining_ms != 5000 ||
            !before.requested || before.maximum_on_remaining_ms != 1 ||
            stopped.requested || stopped.reason != HeatReason::maximum_on || stopped.minimum_off_remaining_ms != 1000 ||
            waiting.requested || waiting.reason != HeatReason::minimum_off || !resumed.requested) {
            return false;
        }
    }
    return true;
}

constexpr bool test_custom_freshness_stops_request()
{
    HeatState state{};
    const HeatSettings custom{true, 2350, 30, {0, 20, 60}, 30};
    const auto reading = sample(second);
    const auto first = evaluate_heat(state, reading, custom, second);
    const auto at_limit = evaluate_heat(state, reading, custom, 31 * second);
    const auto stale = evaluate_heat(state, reading, custom, 31 * second + 1);
    return first.requested && at_limit.requested && !stale.requested &&
           stale.reason == HeatReason::stale && stale.minimum_off_remaining_ms == 20'000;
}

constexpr bool test_simulated_request_keeps_relay_off()
{
    HeatState state{};
    const auto request = evaluate_heat(state, sample(second), settings, second);
    return request.requested && !heat_relay_command(HeatMode::simulation, request) &&
           heat_relay_command(HeatMode::relay_auto, request);
}

constexpr bool test_transition_log()
{
    HeatTransitionLog log;
    const HeatDecision off{false, HeatReason::disabled};
    const HeatDecision on{true, HeatReason::below_setpoint};
    const HeatDecision stale{false, HeatReason::stale};
    const auto reading = sample(second, 2110);
    log.record(off, off, reading, second);
    log.record(off, on, reading, second);
    log.record(on, on, reading, 2 * second);
    log.record(on, stale, reading, 92 * second);
    if (log.size() != 2 || !log[0].requested || log[0].reason != HeatReason::below_setpoint ||
        log[0].temperature_status != ReadingStatus::fresh || log[1].requested ||
        log[1].reason != HeatReason::stale || log[1].temperature_centi_c != 2110 ||
        log[1].temperature_status != ReadingStatus::stale || log[1].uptime_ms != 92'000) {
        return false;
    }
    for (int i = 0; i < 65; ++i) {
        const auto now = (100 + i) * second;
        log.record(i % 2 == 0 ? on : off, i % 2 == 0 ? off : on, sample(now), now);
    }
    return log.size() == 64 && log[0].uptime_ms == 101'000 && log[63].uptime_ms == 164'000;
}

static_assert(test_first_request_after_saving());
static_assert(test_startup_pause());
static_assert(test_configurable_minimum_times());
static_assert(test_hysteresis());
static_assert(test_stale_and_recovery());
static_assert(test_disable_and_sensor_error());
static_assert(test_maintenance_overrides_minimum_on());
static_assert(test_maximum_on_stops_both_algorithms());
static_assert(test_custom_freshness_stops_request());
static_assert(test_simulated_request_keeps_relay_off());
static_assert(test_transition_log());

bool test_pid_pulses(double duty)
{
    PidState pid;
    pid.duty = duty;
    HeatState heat;
    const HeatSettings settings{true, 2300, 0, {0, 180, 180}};
    int requested{};
    int since{};
    bool previous{};
    constexpr int duration = 600 * 200;
    for (int elapsed = 1; elapsed <= duration; ++elapsed) {
        const auto now = elapsed * second;
        const bool blocked = !previous && heat.last_off_us >= 0 && now - heat.last_off_us < 180 * second;
        const auto pulse = pid.request(600, 180, 180, now, blocked);
        const auto output = evaluate_heat(heat, sample(now), settings, now, &pulse).requested;
        if (output != previous) {
            if (since && elapsed - since < 180) {
                return false;
            }
            previous = output;
            since = elapsed;
        }
        requested += output;
    }
    const auto actual = static_cast<double>(requested) / duration;
    return actual > duty - 0.01 && actual < duty + 0.01;
}

bool test_pid_feedback()
{
    PidState pid;
    Regulation params{};
    params.ki_micro = 10'000;
    params.kd_milli = 1000;
    pid.update(params, 2400, 2300, second, false);
    if (pid.duty != 0.25) {
        return false;
    }
    pid.update(params, 2400, 2300, 31 * second, true);
    if (pid.integral != 0) {
        return false;
    }
    pid.update(params, 2400, 2300, 61 * second, false);
    if (pid.duty < 0.54 || pid.duty > 0.56) {
        return false;
    }
    HeatState heat;
    const HeatSettings settings{true, 2300, 0, {0, 0, 3600}};
    const bool pulse = true;
    if (!evaluate_heat(heat, sample(second), settings, second, &pulse).requested) {
        return false;
    }
    const auto stopped = evaluate_heat(heat, sample(second), settings, 92 * second, &pulse);
    return !stopped.requested && stopped.reason == HeatReason::stale;
}

bool test_schedule_and_ring()
{
    Regulation settings{};
    settings.utc_offset_min = 180;
    const auto day = schedule_period(settings, 4 * 3600);
    const auto night = schedule_period(settings, 20 * 3600);
    settings.day_start_min = 23 * 60;
    settings.night_start_min = 7 * 60;
    const auto across_midnight = schedule_period(settings, 22 * 3600);
    SampleRecord data[3]{};
    RecordRing<SampleRecord> ring{data, 3};
    for (uint32_t sequence = 0; sequence < 5; ++sequence) {
        SampleRecord entry{};
        entry.uptime_s = sequence;
        ring.append(entry);
    }
    return day.day && day.next_utc_s == 20 * 3600 && !night.day && night.next_utc_s == 28 * 3600 &&
           across_midnight.day && across_midnight.next_utc_s == 28 * 3600 &&
           ring.oldest() == 2 && ring.next == 5 && data[2].uptime_s == 2 && data[1].uptime_s == 4;
}
}

int main()
{
    return test_pid_feedback() && test_schedule_and_ring() &&
           test_pid_pulses(0.05) && test_pid_pulses(0.20) && test_pid_pulses(0.60) &&
           test_pid_pulses(0.95) && test_pid_pulses(1.0) ? 0 : 1;
}
