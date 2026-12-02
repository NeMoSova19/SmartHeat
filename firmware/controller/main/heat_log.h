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
                          const SatelliteReading &reading, int64_t now_us)
    {
        if (previous.requested == next.requested) {
            return;
        }
        entries[write_index] = {now_us / 1000, reading.temperature_centi_c, reading_status(reading, now_us),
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

private:
    std::array<HeatTransition, 64> entries{};
    std::size_t write_index{};
    std::size_t count{};
};

int64_t read_heat_transitions(HeatTransitionLog &log);
