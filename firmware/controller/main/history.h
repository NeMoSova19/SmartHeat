#pragma once

#include "satellites.h"

enum class EventCode : uint8_t {
    relay_on, relay_off, sensor_error, sensor_stale, node_offline, sensor_recovered, low_temperature,
    temperature_recovered, clock_sync, no_control_temperature, control_temperature_recovered,
};

struct SampleRecord {
    uint32_t uptime_s{};
    uint32_t utc_s{};
    int16_t temperature{};
    uint16_t humidity{};
    uint16_t sequence{};
    uint8_t node{};
    bool valid{};
};
static_assert(sizeof(SampleRecord) == 16);

struct EventRecord {
    uint32_t uptime_s{};
    uint32_t utc_s{};
    int16_t temperature{};
    uint8_t node{};
    EventCode code{};
    uint8_t reason{};
    ReadingStatus temperature_status{};
};
static_assert(sizeof(EventRecord) == 16);

template <typename Record>
struct RecordRing {
    Record *data{};
    uint32_t capacity{};
    uint64_t next{};

    void append(const Record &record)
    {
        data[next % capacity] = record;
        ++next;
    }

    uint64_t oldest() const { return next > capacity ? next - capacity : 0; }
};

constexpr uint32_t history_page_size = 48;
constexpr uint8_t no_history_node = 255;

struct HistoryPage {
    uint64_t oldest{};
    uint64_t head{};
    uint64_t first{};
    uint32_t count{};
    uint32_t capacity{};
};

void start_history();
void record_sample(std::size_t node, const SatelliteReading &reading);
void record_event(EventCode code, uint8_t node = no_history_node, uint8_t reason = 0,
                  const SatelliteReading &reading = {}, int64_t now_us = 0,
                  int freshness_s = default_freshness_s);
void check_sensor_events(int freshness_s);
uint32_t history_boot_id();
HistoryPage read_history(uint64_t from, SampleRecord *rows);
HistoryPage read_history(uint64_t from, EventRecord *rows);
