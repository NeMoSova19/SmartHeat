#include <algorithm>
#include <array>
#include <iterator>
#include <memory>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "history.h"
#include "local_config.h"
#include "network_time.h"

namespace {
constexpr std::size_t node_count = std::size(satellite_ids) - 1;
static_assert(node_count < no_history_node);
SampleRecord short_samples[512]{};
EventRecord short_events[128]{};
RecordRing<SampleRecord> samples{short_samples, std::size(short_samples)};
RecordRing<EventRecord> events{short_events, std::size(short_events)};
StaticSemaphore_t lock_storage;
SemaphoreHandle_t lock{};
uint32_t boot_id{};

template <typename Record>
void reserve_history(RecordRing<Record> &ring, uint32_t count)
{
    auto *memory = heap_caps_malloc(sizeof(Record) * count, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (memory) {
        auto *records = static_cast<Record *>(memory);
        std::uninitialized_default_construct_n(records, count);
        ring = {records, count};
    }
}

template <typename Record>
HistoryPage read_page(const RecordRing<Record> &ring, uint64_t from, Record *rows)
{
    xSemaphoreTake(lock, portMAX_DELAY);
    HistoryPage result{ring.oldest(), ring.next, std::clamp(from, ring.oldest(), ring.next), 0, ring.capacity};
    result.count = static_cast<uint32_t>(std::min<uint64_t>(ring.next - result.first, history_page_size));
    for (uint32_t index = 0; index < result.count; ++index) {
        rows[index] = ring.data[(result.first + index) % ring.capacity];
    }
    xSemaphoreGive(lock);
    return result;
}
}

void start_history()
{
    lock = xSemaphoreCreateMutexStatic(&lock_storage);
    configASSERT(lock);
    boot_id = esp_random();
    reserve_history(samples, 131072);
    reserve_history(events, 4096);
    ESP_LOGI("history", "Sample capacity=%lu, event capacity=%lu",
             static_cast<unsigned long>(samples.capacity), static_cast<unsigned long>(events.capacity));
}

uint32_t history_boot_id() { return boot_id; }

void record_sample(std::size_t node, const SatelliteReading &reading)
{
    const SampleRecord record{
        static_cast<uint32_t>(reading.received_at_us / 1'000'000), current_utc_s(),
        static_cast<int16_t>(reading.temperature_centi_c), static_cast<uint16_t>(reading.humidity_centi_pct),
        reading.sequence, static_cast<uint8_t>(node), reading.sensor_ok,
    };
    xSemaphoreTake(lock, portMAX_DELAY);
    samples.append(record);
    xSemaphoreGive(lock);
}

void record_event(EventCode code, uint8_t node, uint8_t reason, const SatelliteReading &reading,
                  int64_t now_us, int freshness_s)
{
    if (!now_us) {
        now_us = esp_timer_get_time();
    }
    const EventRecord record{static_cast<uint32_t>(now_us / 1'000'000), current_utc_s(),
        static_cast<int16_t>(reading.temperature_centi_c), node, code, reason,
        reading_status(reading, now_us, freshness_s)};
    xSemaphoreTake(lock, portMAX_DELAY);
    events.append(record);
    xSemaphoreGive(lock);
}

void check_sensor_events(int freshness_s)
{
    enum class Health { waiting, fresh, error, stale, offline };
    static std::array<Health, node_count> health{};
    static std::array<bool, node_count> cold{};
    const auto offline_after_us = std::max(300, freshness_s + 30) * 1'000'000LL;
    for (std::size_t index = 0; index < node_count; ++index) {
        const auto reading = satellite_reading(index);
        const auto now = esp_timer_get_time();
        const auto status = reading_status(reading, now, freshness_s);
        const auto next = now - reading.received_at_us > offline_after_us ? Health::offline :
            status == ReadingStatus::fresh ? Health::fresh :
            status == ReadingStatus::sensor_error ? Health::error :
            status == ReadingStatus::stale ? Health::stale : Health::waiting;
        const auto node = static_cast<uint8_t>(index);
        if (next != health[index]) {
            switch (next) {
                case Health::waiting: break;
                case Health::fresh:
                    if (health[index] != Health::waiting) {
                        record_event(EventCode::sensor_recovered, node, 0, reading, now, freshness_s);
                    }
                    break;
                case Health::error: record_event(EventCode::sensor_error, node, 0, reading, now, freshness_s); break;
                case Health::stale: record_event(EventCode::sensor_stale, node, 0, reading, now, freshness_s); break;
                case Health::offline: record_event(EventCode::node_offline, node, 0, reading, now, freshness_s); break;
            }
            health[index] = next;
        }
        if (next == Health::fresh && satellite_config(index).room) {
            const bool low = reading.temperature_centi_c < 1500;
            if (low != cold[index]) {
                record_event(low ? EventCode::low_temperature : EventCode::temperature_recovered,
                             node, 0, reading, now, freshness_s);
                cold[index] = low;
            }
        }
    }
}

HistoryPage read_history(uint64_t from, SampleRecord *rows) { return read_page(samples, from, rows); }
HistoryPage read_history(uint64_t from, EventRecord *rows) { return read_page(events, from, rows); }
