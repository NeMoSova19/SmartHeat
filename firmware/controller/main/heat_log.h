#pragma once

#include <array>

#include "heat_control.h"

struct HeatTransition {
    int64_t uptime_ms{};
    int temperature_centi_c{};
    ReadingStatus temperature_status{};
    HeatReason reason{};
    bool requested{};
};

class HeatTransitionLog {
public:
    constexpr void record(const HeatDecision &previous, const HeatDecision &next,
                          const SatelliteReading &reading, int64_t now_us,
                          int freshness_s = default_freshness_s)
    {
        if (previous.requested == next.requested) {
            return;
        }
        entries[write_index] = {now_us / 1000, reading.temperature_centi_c,
                                reading_status(reading, now_us, freshness_s),
                                next.reason, next.requested};
        write_index = (write_index + 1) % entries.size();
        if (count < entries.size()) {
            ++count;
        }
    }

    constexpr std::size_t size() const { return count; }

    constexpr const HeatTransition &operator[](std::size_t index) const
    {
        return entries[(write_index + entries.size() - count + index) % entries.size()];
    }

    int duty_permille(int64_t from_ms, int64_t to_ms) const
    {
        if (from_ms >= to_ms || (count == entries.size() && (*this)[0].uptime_ms > from_ms)) {
            return -1;
        }
        bool on{};
        int64_t on_ms{};
        auto cursor = from_ms;
        for (std::size_t index = 0; index < count; ++index) {
            const auto &entry = (*this)[index];
            if (entry.uptime_ms > from_ms) {
                if (on) {
                    on_ms += entry.uptime_ms - cursor;
                }
                cursor = entry.uptime_ms;
            }
            on = entry.requested;
        }
        return static_cast<int>(1000 * (on_ms + (on ? to_ms - cursor : 0)) / (to_ms - from_ms));
    }

private:
    std::array<HeatTransition, 64> entries{};
    std::size_t write_index{};
    std::size_t count{};
};

int64_t read_heat_transitions(HeatTransitionLog &log, HeatMode &mode);
