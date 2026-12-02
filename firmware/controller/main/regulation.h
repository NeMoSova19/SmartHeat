#pragma once

#include <algorithm>
#include <cstdint>

enum class RoomStrategy : uint8_t { single_room, coldest_room, weighted_average };

struct Regulation {
    bool pid{};
    RoomStrategy strategy{};
    int32_t kp_milli{250};
    int32_t ki_micro{};
    int32_t kd_milli{};
    int32_t window_s{600};
    int32_t room_index{-1};
    bool schedule{};
    int32_t day_start_min{420};
    int32_t night_start_min{1380};
    int32_t day_centi_c{2200};
    int32_t night_centi_c{2000};
    int32_t utc_offset_min{180};
};

inline bool valid_regulation(const Regulation &settings, int room_count)
{
    return settings.strategy <= RoomStrategy::weighted_average &&
           settings.kp_milli >= 0 && settings.kp_milli <= 5000 &&
           settings.ki_micro >= 0 && settings.ki_micro <= 10'000 &&
           settings.kd_milli >= 0 && settings.kd_milli <= 120'000 &&
           settings.window_s >= 60 && settings.window_s <= 3600 &&
           settings.room_index >= -1 && settings.room_index < room_count &&
           settings.day_start_min >= 0 && settings.day_start_min < 1440 &&
           settings.night_start_min >= 0 && settings.night_start_min < 1440 &&
           settings.day_start_min != settings.night_start_min &&
           settings.day_centi_c >= 1500 && settings.day_centi_c <= 3500 &&
           settings.night_centi_c >= 1500 && settings.night_centi_c <= 3500 &&
           settings.utc_offset_min >= -720 && settings.utc_offset_min <= 840;
}

struct SchedulePeriod {
    bool day{};
    int64_t next_utc_s{};
};

constexpr SchedulePeriod schedule_period(const Regulation &settings, int64_t utc_s)
{
    const auto local_s = utc_s + settings.utc_offset_min * 60;
    const auto second_of_day = (local_s % 86400 + 86400) % 86400;
    const auto day_s = settings.day_start_min * 60;
    const auto night_s = settings.night_start_min * 60;
    const bool day = day_s < night_s ? second_of_day >= day_s && second_of_day < night_s
                                    : second_of_day >= day_s || second_of_day < night_s;
    const auto next = day ? night_s : day_s;
    return {day, utc_s + (next - second_of_day + 86400) % 86400};
}

struct PidState {
    double integral{};
    double rate{};
    double previous_temperature{};
    double duty{};
    int64_t updated_us{-1};
    int64_t window_end_us{};
    int64_t pulse_end_us{};
    double credit_s{};
    int setpoint{};

    void update(const Regulation &settings, int target, int temperature_centi_c, int64_t now_us, bool blocked)
    {
        if (updated_us >= 0 && target == setpoint && now_us - updated_us < 30'000'000) {
            return;
        }
        const double temperature = temperature_centi_c / 100.0;
        const double dt = updated_us < 0 ? 0 : (now_us - updated_us) / 1'000'000.0;
        const double error = (target - temperature_centi_c) / 100.0;
        if (dt > 0) {
            rate += dt / (30.0 + dt) * ((temperature - previous_temperature) / dt - rate);
        }
        const double proportional = settings.kp_milli / 1000.0 * error;
        const double derivative = -settings.kd_milli / 1000.0 * rate;
        const double before = proportional + derivative + integral;
        if (!blocked && dt > 0 && ((before < 1 && error > 0) || (before > 0 && error < 0))) {
            const double delta = settings.ki_micro / 1'000'000.0 * error * dt;
            integral += std::clamp(delta, std::min(0.0, -before), std::max(0.0, 1 - before));
            integral = std::clamp(integral, 0.0, 1.0);
        }
        duty = std::clamp(proportional + derivative + integral, 0.0, 1.0);
        setpoint = target;
        previous_temperature = temperature;
        updated_us = now_us;
    }

    bool request(int window_s, int minimum_on_s, int minimum_off_s, int64_t now_us, bool blocked)
    {
        if (duty == 0) {
            credit_s = 0;
            window_end_us = pulse_end_us = now_us;
            return false;
        }
        if (blocked) {
            return true;
        }
        if (now_us >= window_end_us) {
            const int minimum_pulse = std::max(1, minimum_on_s);
            const int period_s = std::max(window_s, minimum_pulse + minimum_off_s);
            const double full_credit = duty * period_s;
            credit_s += full_credit;
            const int max_pulse = credit_s >= period_s ? period_s : period_s - minimum_off_s;
            const int pulse_s = credit_s >= minimum_pulse
                ? static_cast<int>(std::min(credit_s, static_cast<double>(max_pulse))) : 0;
            credit_s = std::clamp(credit_s - pulse_s, 0.0, static_cast<double>(period_s));
            window_end_us = now_us + period_s * 1'000'000LL;
            pulse_end_us = now_us + pulse_s * 1'000'000LL;
        }
        return now_us < pulse_end_us;
    }
};

struct RegulationSnapshot {
    Regulation settings{};
    int32_t override_centi_c{};
    int64_t override_until_utc_s{};
};

RegulationSnapshot regulation_snapshot();
enum class RegulationResult { saved, storage_failed, maintenance, expired };
RegulationResult update_regulation(const Regulation &settings, int64_t expires_utc_ms = 0);
enum class OverrideResult { saved, schedule_unavailable, storage_failed, maintenance, expired };
OverrideResult update_temperature_override(int centi_c, int64_t expires_utc_ms = 0);
