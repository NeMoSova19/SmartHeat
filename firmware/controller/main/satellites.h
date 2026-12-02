#pragma once

#include <cstddef>
#include <cstdint>

struct SatelliteConfig {
    char name[49]{};
    uint8_t room{};
    uint8_t weight{1};
};

struct SatelliteReading {
    int64_t received_at_us{};
    uint16_t sequence{};
    int temperature_centi_c{};
    unsigned humidity_centi_pct{};
    bool sensor_ok{};
};

enum class ReadingStatus : uint8_t { waiting, sensor_error, stale, fresh };

constexpr int default_freshness_s = 90;

constexpr ReadingStatus reading_status(const SatelliteReading &reading, int64_t now_us,
                                       int freshness_s = default_freshness_s)
{
    const int64_t fresh_limit_us = static_cast<int64_t>(freshness_s) * 1'000'000;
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
SatelliteConfig satellite_config(std::size_t index);
bool save_satellite_config(std::size_t index, const SatelliteConfig &config);
void load_satellite_configs();
void start_satellite_scan();
bool satellite_scan_ready();
