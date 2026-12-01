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

SatelliteReading satellite_reading(std::size_t index);
void start_satellite_scan();
