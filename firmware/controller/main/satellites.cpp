#include <array>
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "host/ble_hs.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"

#include "heat_control.h"
#include "history.h"
#include "local_config.h"
#include "satellites.h"
#include "settings_store.h"
#include "telemetry.h"

namespace {
constexpr char tag[] = "satellites";
constexpr uint8_t service_uuid[] = {SH_SERVICE_UUID_LE};
constexpr int64_t duplicate_window_us = 3'000'000;

struct LastPacket {
    std::array<uint8_t, 6> address{};
    uint16_t sequence{};
    int64_t received_at{};
};

std::array<LastPacket, 16> last_packets;
// Первый элемент списка ID служебный, показания хранятся только для зарегистрированных узлов.
std::array<SatelliteReading, std::size(satellite_ids) - 1> readings;
std::array<SatelliteConfig, std::size(satellite_ids) - 1> configs;
portMUX_TYPE readings_lock = portMUX_INITIALIZER_UNLOCKED;

void config_key(std::size_t index, char (&key)[13])
{
    auto *out = key;
    for (const char *ch = satellite_ids[index + 1]; *ch; ++ch) {
        if (*ch != ':') {
            *out++ = *ch;
        }
    }
    *out = '\0';
}

bool repeated(const uint8_t *address, uint16_t sequence)
{
    auto slot = std::find_if(last_packets.begin(), last_packets.end(), [address](const LastPacket &packet) {
        return packet.received_at != 0 && std::memcmp(packet.address.data(), address, packet.address.size()) == 0;
    });
    const int64_t now = esp_timer_get_time();
    if (slot != last_packets.end() && slot->sequence == sequence &&
        now - slot->received_at < duplicate_window_us) {
        return true;
    }
    if (slot == last_packets.end()) {
        slot = std::min_element(last_packets.begin(), last_packets.end(), [](const LastPacket &a, const LastPacket &b) {
            return a.received_at < b.received_at;
        });
    }
    std::memcpy(slot->address.data(), address, slot->address.size());
    slot->sequence = sequence;
    slot->received_at = now;
    return false;
}

void receive(const ble_gap_disc_desc &report)
{
    ble_hs_adv_fields fields{};
    if (report.event_type != BLE_HCI_ADV_RPT_EVTYPE_NONCONN_IND || report.addr.type != BLE_ADDR_PUBLIC ||
        ble_hs_adv_parse_fields(&fields, report.data, report.length_data) != 0 ||
        fields.svc_data_uuid128_len != SH_UUID_BYTES + SH_SAMPLE_BYTES ||
        std::memcmp(fields.svc_data_uuid128, service_uuid, SH_UUID_BYTES) != 0) {
        return;
    }

    const uint8_t *sample = fields.svc_data_uuid128 + SH_UUID_BYTES;
    const uint8_t status = sample[SH_STATUS_OFFSET];
    const uint16_t raw_temperature = sh_read_u16(sample + SH_TEMPERATURE_OFFSET);
    const int temperature = raw_temperature < 0x8000 ? raw_temperature : raw_temperature - 0x10000;
    const unsigned humidity = sh_read_u16(sample + SH_HUMIDITY_OFFSET);
    if (sample[SH_VERSION_OFFSET] != SH_VERSION || status > SH_SAMPLE_SENSOR_ERROR ||
        (status == SH_SAMPLE_OK && (temperature < -4500 || temperature > 13000 || humidity > 10000))) {
        return;
    }

    const uint16_t sequence = sh_read_u16(sample + SH_SEQUENCE_OFFSET);
    const auto &addr = report.addr.val;
    if (repeated(addr, sequence)) {
        return;
    }
    char node_id[18];
    std::snprintf(node_id, sizeof(node_id), "%02X:%02X:%02X:%02X:%02X:%02X",
                  addr[5], addr[4], addr[3], addr[2], addr[1], addr[0]);
    const auto first_id = std::begin(satellite_ids) + 1;
    const auto end_id = std::end(satellite_ids);
    const auto id = std::find_if(first_id, end_id, [node_id](const char *value) {
        return std::strcmp(value, node_id) == 0;
    });
    const bool paired = id != end_id;
    if (!paired && std::size(satellite_ids) > 1) {
        ESP_LOGI(tag, "discovered node_id=%s rssi=%d", node_id, report.rssi);
        return;
    }
    if (paired) {
        const auto index = static_cast<std::size_t>(id - first_id);
        const SatelliteReading reading{
            esp_timer_get_time(), sequence, temperature, humidity, status == SH_SAMPLE_OK,
        };
        portENTER_CRITICAL(&readings_lock);
        readings[index] = reading;
        portEXIT_CRITICAL(&readings_lock);
        record_sample(index, reading);
        notify_heat_control();
    }
    const char *registration = paired ? "paired" : "discovered";
    if (status == SH_SAMPLE_SENSOR_ERROR) {
        ESP_LOGW(tag, "%s node_id=%s sequence=%u sensor_error rssi=%d",
                 registration, node_id, sequence, report.rssi);
    } else {
        ESP_LOGI(tag, "%s node_id=%s sequence=%u temperature_centi_c=%d humidity_centi_pct=%u rssi=%d",
                 registration, node_id, sequence, temperature, humidity, report.rssi);
    }
}

void start_scan();
std::atomic<bool> scan_ready{};

void on_host_reset(int)
{
    scan_ready = false;
}

int on_gap(ble_gap_event *event, void *)
{
    if (event->type == BLE_GAP_EVENT_DISC) {
        receive(event->disc);
    } else if (event->type == BLE_GAP_EVENT_DISC_COMPLETE) {
        start_scan();
    }
    return 0;
}

void start_scan()
{
    uint8_t address_type = 0;
    int result = ble_hs_id_infer_auto(0, &address_type);
    if (result == 0) {
        ble_gap_disc_params config{};
        config.passive = 1;
        result = ble_gap_disc(address_type, BLE_HS_FOREVER, &config, on_gap, nullptr);
    }
    if (result != 0) {
        scan_ready = false;
        ESP_LOGE(tag, "Scan start failed: %d", result);
    } else {
        scan_ready = true;
        ESP_LOGI(tag, "BLE scan started, paired IDs: %u", static_cast<unsigned>(std::size(satellite_ids) - 1));
    }
}

void run_host(void *)
{
    nimble_port_run();
    nimble_port_freertos_deinit();
}
}

SatelliteReading satellite_reading(std::size_t index)
{
    portENTER_CRITICAL(&readings_lock);
    const auto reading = readings[index];
    portEXIT_CRITICAL(&readings_lock);
    return reading;
}

SatelliteConfig satellite_config(std::size_t index)
{
    portENTER_CRITICAL(&readings_lock);
    const auto config = configs[index];
    portEXIT_CRITICAL(&readings_lock);
    return config;
}

bool save_satellite_config(std::size_t index, const SatelliteConfig &config)
{
    char key[13];
    config_key(index, key);
    if (!write_setting("satellites", key, config)) {
        return false;
    }
    portENTER_CRITICAL(&readings_lock);
    configs[index] = config;
    portEXIT_CRITICAL(&readings_lock);
    return true;
}

void load_satellite_configs()
{
    for (std::size_t index = 0; index < configs.size(); ++index) {
        char key[13];
        config_key(index, key);
        SatelliteConfig saved{};
        if (read_setting("satellites", key, saved) && saved.name[48] == '\0' && saved.room <= 1 &&
            saved.weight <= 100) {
            configs[index] = saved;
        } else {
            configs[index].room = std::strcmp(satellite_ids[index + 1], heat_room_node_id) == 0;
        }
    }
}

void start_satellite_scan()
{
    ESP_ERROR_CHECK(nimble_port_init());
    ble_hs_cfg.reset_cb = on_host_reset;
    ble_hs_cfg.sync_cb = start_scan;
    nimble_port_freertos_init(run_host);
}

bool satellite_scan_ready()
{
    return scan_ready.load();
}
