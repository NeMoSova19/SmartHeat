#pragma once

#include <cstddef>
#include <cstdint>

struct SatelliteReading {
    int64_t received_at_us{};
    uint16_t sequence{};
    int temperature_centi_c{};
    unsigned humidity_centi_pct{};
    bool sensor_ok{};
};

enum class ReadingStatus { waiting, sensor_error, stale, fresh };

constexpr ReadingStatus reading_status(const SatelliteReading &reading, int64_t now_us)
{
    constexpr int64_t fresh_limit_us = 90'000'000;
    if (!reading.received_at_us) {
        return ReadingStatus::waiting;
    }
    if (!reading.sensor_ok) {
        return ReadingStatus::sensor_error;
    }
    return now_us - reading.received_at_us > fresh_limit_us
        ? ReadingStatus::stale : ReadingStatus::fresh;
}

SatelliteReading satellite_reading(std::size_t index);
void start_satellite_scan();
