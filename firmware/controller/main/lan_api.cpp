#include <algorithm>
#include <charconv>
#include <cstring>
#include <iterator>
#include <memory>
#include <new>
#include <strings.h>
#include <string_view>

#include "cJSON.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"

#include "heat_control.h"
#include "heat_log.h"
#include "heat_settings_json.h"
#include "history.h"
#include "lan_api.h"
#include "local_config.h"
#include "network_time.h"
#include "regulation.h"
#include "satellites.h"

namespace {
constexpr char tag[] = "lan_api";
constexpr char telemetry_path[] = "/api/v1/telemetry";
constexpr char heating_path[] = "/api/v1/heating";
constexpr char transitions_path[] = "/api/v1/heating/transitions";
constexpr char regulation_path[] = "/api/v1/regulation";
constexpr char override_path[] = "/api/v1/regulation/override";
constexpr char satellite_path[] = "/api/v1/satellites";
constexpr char history_path[] = "/api/v1/history";
constexpr char events_path[] = "/api/v1/events";
constexpr std::size_t max_settings_body = 256;
constexpr int satellite_count = std::size(satellite_ids) - 1;
}

bool from_home_subnet(httpd_req_t *request)
{
    auto *netif = static_cast<esp_netif_t *>(request->user_ctx);
    esp_netif_ip_info_t ip{};
    if (!esp_netif_is_netif_up(netif) || esp_netif_get_ip_info(netif, &ip) != ESP_OK ||
        ip.ip.addr == 0 || ip.netmask.addr == 0) {
        return false;
    }

    sockaddr_storage peer{};
    socklen_t length = sizeof(peer);
    if (getpeername(httpd_req_to_sockfd(request), reinterpret_cast<sockaddr *>(&peer), &length) != 0) {
        return false;
    }
    uint32_t address{};
    if (peer.ss_family == AF_INET) {
        address = reinterpret_cast<const sockaddr_in *>(&peer)->sin_addr.s_addr;
#if CONFIG_LWIP_IPV6
    } else if (peer.ss_family == AF_INET6) {
        const auto &ipv6 = reinterpret_cast<const sockaddr_in6 *>(&peer)->sin6_addr;
        if (!IN6_IS_ADDR_V4MAPPED(&ipv6)) {
            return false;
        }
        // HTTP-сервер IPv6 принимает соединения IPv4 в виде отображённых адресов.
        std::memcpy(&address, ipv6.s6_addr + 12, sizeof(address));
#endif
    } else {
        return false;
    }
    return (address & ip.netmask.addr) == (ip.ip.addr & ip.netmask.addr);
}

namespace {
const char *reading_status_name(ReadingStatus status)
{
    switch (status) {
        case ReadingStatus::waiting: return "waiting";
        case ReadingStatus::sensor_error: return "sensor_error";
        case ReadingStatus::stale: return "stale";
        case ReadingStatus::fresh: return "fresh";
    }
    return "waiting";
}

bool add_satellite(cJSON *array, std::size_t index, int freshness_s)
{
    const auto reading = satellite_reading(index);
    const auto config = satellite_config(index);
    const bool received = reading.received_at_us != 0;
    const auto now_us = esp_timer_get_time();
    const int64_t age_us = received ? now_us - reading.received_at_us : 0;
    const auto status = reading_status(reading, now_us, freshness_s);
    auto *entry = cJSON_CreateObject();
    if (!entry || !cJSON_AddItemToArray(array, entry)) {
        cJSON_Delete(entry);
        return false;
    }
    return cJSON_AddStringToObject(entry, "node_id", satellite_ids[index + 1]) &&
           cJSON_AddStringToObject(entry, "name", config.name[0] ? config.name : satellite_ids[index + 1]) &&
           cJSON_AddBoolToObject(entry, "room", config.room) &&
           cJSON_AddNumberToObject(entry, "weight", config.weight) &&
           cJSON_AddStringToObject(entry, "status", reading_status_name(status)) &&
           (received ? cJSON_AddNumberToObject(entry, "age_ms", age_us / 1000)
                     : cJSON_AddNullToObject(entry, "age_ms")) &&
           (received ? cJSON_AddNumberToObject(entry, "sequence", reading.sequence)
                     : cJSON_AddNullToObject(entry, "sequence")) &&
           (reading.sensor_ok
                ? cJSON_AddNumberToObject(entry, "temperature_centi_c", reading.temperature_centi_c)
                : cJSON_AddNullToObject(entry, "temperature_centi_c")) &&
           (reading.sensor_ok
                ? cJSON_AddNumberToObject(entry, "humidity_centi_pct", reading.humidity_centi_pct)
                : cJSON_AddNullToObject(entry, "humidity_centi_pct"));
}

bool fill_heating(cJSON *heating, const HeatSnapshot &snapshot)
{
    const auto &decision = snapshot.decision;
    const auto &settings = snapshot.settings;
    const bool configured = satellite_count > 0;
    return heating &&
           cJSON_AddStringToObject(heating, "mode", heat_mode_name(snapshot.mode)) &&
           cJSON_AddBoolToObject(heating, "mode_selectable", true) &&
           cJSON_AddBoolToObject(heating, "requested", decision.requested) &&
           cJSON_AddStringToObject(heating, "reason", heat_reason_name(decision.reason)) &&
           cJSON_AddBoolToObject(heating, "enabled", settings.enabled) &&
           cJSON_AddBoolToObject(heating, "relay_commanded", snapshot.relay_commanded) &&
           cJSON_AddNumberToObject(heating, "hysteresis_centi_c", settings.hysteresis_centi_c) &&
           cJSON_AddNumberToObject(heating, "startup_delay_s", settings.timings.startup_delay_s) &&
           cJSON_AddNumberToObject(heating, "minimum_off_s", settings.timings.minimum_off_s) &&
           cJSON_AddNumberToObject(heating, "minimum_on_s", settings.timings.minimum_on_s) &&
           cJSON_AddNumberToObject(heating, "maximum_on_s", settings.timings.maximum_on_s) &&
           cJSON_AddNumberToObject(heating, "freshness_s", settings.freshness_s) &&
           cJSON_AddNumberToObject(heating, "startup_delay_remaining_ms", decision.startup_delay_remaining_ms) &&
           cJSON_AddNumberToObject(heating, "minimum_off_remaining_ms", decision.minimum_off_remaining_ms) &&
           cJSON_AddNumberToObject(heating, "minimum_on_remaining_ms", decision.minimum_on_remaining_ms) &&
           cJSON_AddNumberToObject(heating, "maximum_on_remaining_ms", decision.maximum_on_remaining_ms) &&
           cJSON_AddStringToObject(heating, "profile", snapshot.profile) &&
           cJSON_AddNumberToObject(heating, "effective_setpoint_centi_c", snapshot.effective_setpoint) &&
           cJSON_AddNumberToObject(heating, "requested_permille", snapshot.requested_permille) &&
           cJSON_AddNumberToObject(heating, "duty_interval_ms", snapshot.duty_interval_ms) &&
           (snapshot.applied_permille >= 0 ? cJSON_AddNumberToObject(heating, "applied_permille", snapshot.applied_permille)
                                           : cJSON_AddNullToObject(heating, "applied_permille")) &&
           (snapshot.override_until_utc_s ? cJSON_AddNumberToObject(heating, "override_until_utc_s", snapshot.override_until_utc_s)
                                          : cJSON_AddNullToObject(heating, "override_until_utc_s")) &&
           (snapshot.feedback.sensor_ok
                ? cJSON_AddNumberToObject(heating, "control_temperature_centi_c", snapshot.feedback.temperature_centi_c)
                : cJSON_AddNullToObject(heating, "control_temperature_centi_c")) &&
           (snapshot.node_id ? cJSON_AddStringToObject(heating, "node_id", snapshot.node_id)
                       : cJSON_AddNullToObject(heating, "node_id")) &&
           (configured ? cJSON_AddNumberToObject(heating, "setpoint_centi_c", settings.setpoint_centi_c)
                       : cJSON_AddNullToObject(heating, "setpoint_centi_c"));
}

esp_err_t send_json(httpd_req_t *request, cJSON *response, bool complete)
{
    char *body = complete ? cJSON_PrintUnformatted(response) : nullptr;
    cJSON_Delete(response);
    if (!body) {
        return httpd_resp_send_err(request, HTTPD_500_INTERNAL_SERVER_ERROR, nullptr);
    }
    httpd_resp_set_type(request, "application/json");
    httpd_resp_set_hdr(request, "Cache-Control", "no-store");
    const auto result = httpd_resp_sendstr(request, body);
    cJSON_free(body);
    return result;
}

ControllerReply completed(cJSON *data, bool ready)
{
    if (!ready) {
        cJSON_Delete(data);
        return {nullptr, "response_failed", "500 Internal Server Error"};
    }
    return {data};
}

ControllerReply make_heat_transitions()
{
    const std::unique_ptr<HeatTransitionLog> log(new (std::nothrow) HeatTransitionLog);
    if (!log) {
        return completed(nullptr, false);
    }
    HeatMode mode{};
    const auto uptime_ms = read_heat_transitions(*log, mode);
    auto *response = cJSON_CreateObject();
    auto *entries = response ? cJSON_AddArrayToObject(response, "transitions") : nullptr;
    bool ready = entries && cJSON_AddNumberToObject(response, "uptime_ms", uptime_ms) &&
                 cJSON_AddStringToObject(response, "mode", heat_mode_name(mode));
    for (std::size_t index = 0; ready && index < log->size(); ++index) {
        const auto &transition = (*log)[index];
        const auto status = transition.temperature_status;
        const bool has_temperature = status == ReadingStatus::fresh || status == ReadingStatus::stale;
        auto *entry = cJSON_CreateObject();
        if (!entry || !cJSON_AddItemToArray(entries, entry)) {
            cJSON_Delete(entry);
            ready = false;
            break;
        }
        ready = cJSON_AddNumberToObject(entry, "uptime_ms", transition.uptime_ms) &&
                cJSON_AddBoolToObject(entry, "requested", transition.requested) &&
                cJSON_AddStringToObject(entry, "reason", heat_reason_name(transition.reason)) &&
                cJSON_AddStringToObject(entry, "temperature_status", reading_status_name(status)) &&
                (has_temperature ? cJSON_AddNumberToObject(entry, "temperature_centi_c", transition.temperature_centi_c)
                                 : cJSON_AddNullToObject(entry, "temperature_centi_c"));
    }
    return completed(response, ready);
}

}

cJSON *make_telemetry()
{
    auto *response = cJSON_CreateObject();
    auto *array = response ? cJSON_AddArrayToObject(response, "satellites") : nullptr;
    bool ready = array != nullptr;
    const auto heating = heat_snapshot();
    for (std::size_t i = 0; i + 1 < std::size(satellite_ids) && ready; ++i) {
        ready = add_satellite(array, i, heating.settings.freshness_s);
    }
    if (ready) {
        ready = fill_heating(cJSON_AddObjectToObject(response, "heating"), heating);
    }
    if (ready) {
        auto *clock = cJSON_AddObjectToObject(response, "clock");
        const auto utc = current_utc_s();
        const auto sync = last_clock_sync_utc_s();
        ready = clock && cJSON_AddBoolToObject(clock, "time_valid", utc != 0) &&
                cJSON_AddNumberToObject(clock, "sync_interval_s", clock_sync_interval_s) &&
                (utc ? cJSON_AddNumberToObject(clock, "utc_s", utc) : cJSON_AddNullToObject(clock, "utc_s")) &&
                (sync ? cJSON_AddNumberToObject(clock, "last_sync_utc_s", sync)
                      : cJSON_AddNullToObject(clock, "last_sync_utc_s"));
    }
    if (!ready) {
        cJSON_Delete(response);
        return nullptr;
    }
    return response;
}

namespace {
esp_err_t get_telemetry(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    auto *response = make_telemetry();
    return send_json(request, response, response != nullptr);
}

ControllerReply make_heating(const HeatSnapshot &snapshot)
{
    auto *response = cJSON_CreateObject();
    return completed(response, fill_heating(response, snapshot));
}

esp_err_t settings_error(httpd_req_t *request, const char *status, const char *code)
{
    httpd_resp_set_status(request, status);
    auto *response = cJSON_CreateObject();
    return send_json(request, response, response && cJSON_AddStringToObject(response, "error", code));
}

bool read_settings_body(httpd_req_t *request, char *body, std::size_t capacity, esp_err_t &result)
{
    if (request->content_len > capacity) {
        httpd_resp_set_hdr(request, "Connection", "close");
        settings_error(request, "413 Content Too Large", "body_too_large");
        result = ESP_FAIL;
        return false;
    }

    char content_type[64]{};
    constexpr char json_type[] = "application/json";
    constexpr auto json_type_length = sizeof(json_type) - 1;
    if (httpd_req_get_hdr_value_str(request, "Content-Type", content_type, sizeof(content_type)) != ESP_OK ||
        strncasecmp(content_type, json_type, json_type_length) != 0 ||
        (content_type[json_type_length] != '\0' && content_type[json_type_length] != ';')) {
        result = settings_error(request, "415 Unsupported Media Type", "unsupported_media_type");
        return false;
    }

    std::size_t offset = 0;
    while (offset < request->content_len) {
        const int count = httpd_req_recv(request, body + offset, request->content_len - offset);
        if (count == HTTPD_SOCK_ERR_TIMEOUT) {
            settings_error(request, "408 Request Timeout", "body_timeout");
            result = ESP_FAIL;
            return false;
        }
        if (count <= 0) {
            result = ESP_FAIL;
            return false;
        }
        offset += static_cast<std::size_t>(count);
    }

    return true;
}

ControllerReply apply_heating(const char *body, std::size_t size, int64_t expires)
{
    if (!satellite_count) {
        return {nullptr, "unconfigured", "409 Conflict"};
    }
    HeatSettingsUpdate update{};
    if (const char *error = parse_heat_settings(body, size, update)) {
        return {nullptr, error, "400 Bad Request"};
    }
    switch (update_heat_settings(update, expires)) {
        case HeatSettingsResult::saved:
            return make_heating(heat_snapshot());
        case HeatSettingsResult::invalid_settings:
            return {nullptr, "invalid_settings", "400 Bad Request"};
        case HeatSettingsResult::disable_to_change_mode:
            return {nullptr, "disable_to_change_mode", "409 Conflict"};
        case HeatSettingsResult::maintenance:
            return {nullptr, "maintenance", "409 Conflict"};
        case HeatSettingsResult::expired:
            return {nullptr, "expired", "409 Conflict"};
        case HeatSettingsResult::storage_failed:
            return {nullptr, "settings_storage_failed", "500 Internal Server Error"};
    }
    return completed(nullptr, false);
}

using Json = std::unique_ptr<cJSON, decltype(&cJSON_Delete)>;

Json parse_object(const char *body, std::size_t size, int fields)
{
    Json root(nullptr, cJSON_Delete);
    const std::string_view text(body, size);
    if (!size || text.find('\0') != text.npos || text.find("\\u0000") != text.npos ||
        std::count_if(text.begin(), text.end(), [](char ch) { return ch == '{' || ch == '['; }) > 8) {
        return root;
    }
    const char *end{};
    root.reset(cJSON_ParseWithLengthOpts(body, size, &end, false));
    if (root) {
        while (end < body + size && (*end == ' ' || *end == '\r' || *end == '\n' || *end == '\t')) {
            ++end;
        }
        if (end != body + size || !cJSON_IsObject(root.get()) || cJSON_GetArraySize(root.get()) != fields) {
            root.reset();
        }
    }
    return root;
}

template <typename Integer>
bool integer(const cJSON *root, const char *key, Integer &value)
{
    const auto *item = cJSON_GetObjectItemCaseSensitive(root, key);
    if (!cJSON_IsNumber(item) || item->valuedouble != item->valueint) {
        return false;
    }
    value = item->valueint;
    return true;
}

int find_satellite(const char *id)
{
    for (int index = 0; index < satellite_count; ++index) {
        if (std::strcmp(satellite_ids[index + 1], id) == 0) {
            return index;
        }
    }
    return -1;
}

constexpr const char *strategies[] = {"single_room", "coldest_room", "weighted_average"};

ControllerReply make_regulation()
{
    const auto snapshot = regulation_snapshot();
    const auto &settings = snapshot.settings;
    auto *object = cJSON_CreateObject();
    const bool ready = object && cJSON_AddBoolToObject(object, "pid", settings.pid) &&
        cJSON_AddStringToObject(object, "strategy", strategies[static_cast<int>(settings.strategy)]) &&
        cJSON_AddNumberToObject(object, "kp_milli", settings.kp_milli) &&
        cJSON_AddNumberToObject(object, "ki_micro", settings.ki_micro) &&
        cJSON_AddNumberToObject(object, "kd_milli", settings.kd_milli) &&
        cJSON_AddNumberToObject(object, "window_s", settings.window_s) &&
        (settings.room_index >= 0 ? cJSON_AddStringToObject(object, "primary_node_id", satellite_ids[settings.room_index + 1])
                                  : cJSON_AddNullToObject(object, "primary_node_id")) &&
        cJSON_AddBoolToObject(object, "schedule", settings.schedule) &&
        cJSON_AddNumberToObject(object, "day_start_min", settings.day_start_min) &&
        cJSON_AddNumberToObject(object, "night_start_min", settings.night_start_min) &&
        cJSON_AddNumberToObject(object, "day_centi_c", settings.day_centi_c) &&
        cJSON_AddNumberToObject(object, "night_centi_c", settings.night_centi_c) &&
        cJSON_AddNumberToObject(object, "utc_offset_min", settings.utc_offset_min) &&
        (snapshot.override_until_utc_s
            ? cJSON_AddNumberToObject(object, "override_centi_c", snapshot.override_centi_c)
            : cJSON_AddNullToObject(object, "override_centi_c")) &&
        (snapshot.override_until_utc_s
            ? cJSON_AddNumberToObject(object, "override_until_utc_s", snapshot.override_until_utc_s)
            : cJSON_AddNullToObject(object, "override_until_utc_s"));
    return completed(object, ready);
}

ControllerReply apply_regulation(const char *body, std::size_t size, int64_t expires)
{
    auto root = parse_object(body, size, 13);
    const auto *pid = cJSON_GetObjectItemCaseSensitive(root.get(), "pid");
    const auto *schedule = cJSON_GetObjectItemCaseSensitive(root.get(), "schedule");
    const auto *strategy = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root.get(), "strategy"));
    const auto *room = cJSON_GetObjectItemCaseSensitive(root.get(), "primary_node_id");
    Regulation settings{};
    const auto strategy_id = std::find_if(std::begin(strategies), std::end(strategies), [strategy](const char *value) {
        return strategy && std::strcmp(strategy, value) == 0;
    });
    if (!cJSON_IsBool(pid) || !cJSON_IsBool(schedule) || strategy_id == std::end(strategies) ||
        !(cJSON_IsNull(room) || cJSON_IsString(room)) ||
        !integer(root.get(), "kp_milli", settings.kp_milli) || !integer(root.get(), "ki_micro", settings.ki_micro) ||
        !integer(root.get(), "kd_milli", settings.kd_milli) || !integer(root.get(), "window_s", settings.window_s) ||
        !integer(root.get(), "day_start_min", settings.day_start_min) ||
        !integer(root.get(), "night_start_min", settings.night_start_min) ||
        !integer(root.get(), "day_centi_c", settings.day_centi_c) ||
        !integer(root.get(), "night_centi_c", settings.night_centi_c) ||
        !integer(root.get(), "utc_offset_min", settings.utc_offset_min)) {
        return {nullptr, "invalid_settings", "400 Bad Request"};
    }
    settings.pid = cJSON_IsTrue(pid);
    settings.schedule = cJSON_IsTrue(schedule);
    settings.strategy = static_cast<RoomStrategy>(strategy_id - std::begin(strategies));
    if (cJSON_IsString(room)) {
        settings.room_index = find_satellite(room->valuestring);
        if (settings.room_index < 0) {
            return {nullptr, "unknown_satellite", "404 Not Found"};
        }
    }
    if (!valid_regulation(settings, satellite_count)) {
        return {nullptr, "invalid_settings", "400 Bad Request"};
    }
    switch (update_regulation(settings, expires)) {
        case RegulationResult::saved: return make_regulation();
        case RegulationResult::storage_failed: return {nullptr, "settings_storage_failed", "500 Internal Server Error"};
        case RegulationResult::maintenance: return {nullptr, "maintenance", "409 Conflict"};
        case RegulationResult::expired: return {nullptr, "expired", "409 Conflict"};
    }
    return completed(nullptr, false);
}

ControllerReply apply_override(const char *body, std::size_t size, int64_t expires)
{
    const auto root = parse_object(body, size, 1);
    const auto *value = cJSON_GetObjectItemCaseSensitive(root.get(), "setpoint_centi_c");
    int setpoint{};
    if (!cJSON_IsNull(value) && (!integer(root.get(), "setpoint_centi_c", setpoint) || !valid_heat_setpoint(setpoint))) {
        return {nullptr, "invalid_settings", "400 Bad Request"};
    }
    switch (update_temperature_override(setpoint, expires)) {
        case OverrideResult::saved: return make_regulation();
        case OverrideResult::schedule_unavailable: return {nullptr, "schedule_unavailable", "409 Conflict"};
        case OverrideResult::storage_failed: return {nullptr, "settings_storage_failed", "500 Internal Server Error"};
        case OverrideResult::maintenance: return {nullptr, "maintenance", "409 Conflict"};
        case OverrideResult::expired: return {nullptr, "expired", "409 Conflict"};
    }
    return completed(nullptr, false);
}

bool valid_name(const char *name)
{
    const std::string_view text(name);
    if (text.size() >= sizeof(SatelliteConfig::name)) {
        return false;
    }
    for (std::size_t index = 0; index < text.size();) {
        const auto lead = static_cast<uint8_t>(text[index++]);
        if (lead < 32 || lead == 127) {
            return false;
        }
        if (lead < 128) {
            continue;
        }
        const int trailing = lead >= 0xF0 ? 3 : lead >= 0xE0 ? 2 : 1;
        if (lead < 0xC2 || lead > 0xF4 || index + trailing > text.size()) {
            return false;
        }
        uint32_t codepoint = lead & (0x7F >> (trailing + 1));
        for (int i = 0; i < trailing; ++i) {
            const auto byte = static_cast<uint8_t>(text[index++]);
            if ((byte & 0xC0) != 0x80) {
                return false;
            }
            codepoint = (codepoint << 6) | (byte & 0x3F);
        }
        if ((trailing == 2 && codepoint < 0x800) || (trailing == 3 && codepoint < 0x10000) ||
            (codepoint >= 0xD800 && codepoint <= 0xDFFF) || codepoint > 0x10FFFF) {
            return false;
        }
    }
    return true;
}

ControllerReply apply_satellite(const char *body, std::size_t size, int64_t expires)
{
    const auto root = parse_object(body, size, 4);
    const auto *id = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root.get(), "node_id"));
    const auto *name = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root.get(), "name"));
    const auto *room = cJSON_GetObjectItemCaseSensitive(root.get(), "room");
    int weight{};
    if (!id || !name || !valid_name(name) || !cJSON_IsBool(room) ||
        !integer(root.get(), "weight", weight) || weight < 0 || weight > 100) {
        return {nullptr, "invalid_settings", "400 Bad Request"};
    }
    const auto index = find_satellite(id);
    if (index < 0) {
        return {nullptr, "unknown_satellite", "404 Not Found"};
    }
    SatelliteConfig config{};
    config.room = cJSON_IsTrue(room);
    config.weight = weight;
    std::strcpy(config.name, name);
    if (remote_request_expired(expires)) {
        return {nullptr, "expired", "409 Conflict"};
    }
    if (!save_satellite_config(index, config)) {
        return {nullptr, "settings_storage_failed", "500 Internal Server Error"};
    }
    notify_heat_control();
    auto *data = make_telemetry();
    return completed(data, data != nullptr);
}

bool add_record(cJSON *object, const SampleRecord &record)
{
    return cJSON_AddStringToObject(object, "node_id", satellite_ids[record.node + 1]) &&
        cJSON_AddNumberToObject(object, "packet_sequence", record.sequence) &&
        (record.valid ? cJSON_AddNumberToObject(object, "temperature_centi_c", record.temperature)
                      : cJSON_AddNullToObject(object, "temperature_centi_c")) &&
        (record.valid ? cJSON_AddNumberToObject(object, "humidity_centi_pct", record.humidity)
                      : cJSON_AddNullToObject(object, "humidity_centi_pct"));
}

bool add_record(cJSON *object, const EventRecord &record)
{
    constexpr const char *codes[] = {"RELAY_ON", "RELAY_OFF", "SENSOR_INVALID", "SENSOR_STALE", "NODE_OFFLINE",
        "SENSOR_RECOVERED", "LOW_TEMPERATURE", "TEMPERATURE_RECOVERED", "CLOCK_SYNC",
        "NO_CONTROL_TEMPERATURE", "CONTROL_TEMPERATURE_RECOVERED"};
    const auto status = record.temperature_status;
    return cJSON_AddStringToObject(object, "code", codes[static_cast<unsigned>(record.code)]) &&
        cJSON_AddStringToObject(object, "reason", heat_reason_name(static_cast<HeatReason>(record.reason))) &&
        cJSON_AddStringToObject(object, "temperature_status", reading_status_name(status)) &&
        (record.node != no_history_node ? cJSON_AddStringToObject(object, "node_id", satellite_ids[record.node + 1])
                                       : cJSON_AddNullToObject(object, "node_id")) &&
        ((status == ReadingStatus::fresh || status == ReadingStatus::stale)
            ? cJSON_AddNumberToObject(object, "temperature_centi_c", record.temperature)
            : cJSON_AddNullToObject(object, "temperature_centi_c"));
}

template <typename Record>
ControllerReply make_history(uint64_t from)
{
    Record rows[history_page_size];
    const auto page = read_history(from, rows);
    auto *root = cJSON_CreateObject();
    auto *entries = root ? cJSON_AddArrayToObject(root, "records") : nullptr;
    bool ready = entries && cJSON_AddNumberToObject(root, "boot_id", history_boot_id()) &&
        cJSON_AddNumberToObject(root, "oldest", page.oldest) && cJSON_AddNumberToObject(root, "head", page.head) &&
        cJSON_AddNumberToObject(root, "next", page.first + page.count) &&
        cJSON_AddNumberToObject(root, "capacity", page.capacity) &&
        cJSON_AddBoolToObject(root, "gap", from < page.oldest || from > page.head);
    for (uint32_t index = 0; ready && index < page.count; ++index) {
        const auto &row = rows[index];
        auto *entry = cJSON_CreateObject();
        if (!entry || !cJSON_AddItemToArray(entries, entry)) {
            cJSON_Delete(entry);
            ready = false;
            break;
        }
        ready = cJSON_AddNumberToObject(entry, "sequence", page.first + index) &&
            cJSON_AddNumberToObject(entry, "uptime_s", row.uptime_s) &&
            (row.utc_s ? cJSON_AddNumberToObject(entry, "utc_s", row.utc_s)
                       : cJSON_AddNullToObject(entry, "utc_s")) && add_record(entry, row);
    }
    return completed(root, ready);
}

esp_err_t send_reply(httpd_req_t *request, const ControllerReply &reply)
{
    if (reply.error) {
        return settings_error(request, reply.http_status, reply.error);
    }
    return send_json(request, reply.data, true);
}

esp_err_t get_heat_transitions(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    return send_reply(request, make_heat_transitions());
}

template <ControllerReply (*Apply)(const char *, std::size_t, int64_t), std::size_t Capacity>
esp_err_t write_settings(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    char body[Capacity];
    esp_err_t result{};
    if (!read_settings_body(request, body, sizeof(body), result)) {
        return result;
    }
    return send_reply(request, Apply(body, request->content_len, 0));
}

esp_err_t heating(httpd_req_t *request)
{
    if (request->method == HTTP_PUT) {
        return write_settings<apply_heating, max_settings_body>(request);
    }
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    return send_reply(request, make_heating(heat_snapshot()));
}

esp_err_t regulation(httpd_req_t *request)
{
    if (request->method == HTTP_PUT) {
        return write_settings<apply_regulation, 512>(request);
    }
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    return send_reply(request, make_regulation());
}

template <typename Record>
esp_err_t get_history(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    uint64_t from{};
    if (httpd_req_get_url_query_len(request)) {
        char query[80]{};
        char cursor[24]{};
        if (httpd_req_get_url_query_str(request, query, sizeof(query)) != ESP_OK ||
            httpd_query_key_value(query, "from", cursor, sizeof(cursor)) != ESP_OK) {
            return settings_error(request, "400 Bad Request", "invalid_cursor");
        }
        const auto end = cursor + std::strlen(cursor);
        const auto parsed = std::from_chars(cursor, end, from);
        if (parsed.ec != std::errc{} || parsed.ptr != end) {
            return settings_error(request, "400 Bad Request", "invalid_cursor");
        }
    }
    return send_reply(request, make_history<Record>(from));
}
}

ControllerReply controller_request(const char *operation, const cJSON *payload,
                                   uint64_t cursor, int64_t expires_utc_ms)
{
    const std::string_view action(operation);
    if (action == "get_regulation") {
        return make_regulation();
    }
    if (action == "get_transitions") {
        return make_heat_transitions();
    }
    if (action == "get_history") {
        return make_history<SampleRecord>(cursor);
    }
    if (action == "get_events") {
        return make_history<EventRecord>(cursor);
    }

    using Apply = ControllerReply (*)(const char *, std::size_t, int64_t);
    Apply apply = nullptr;
    if (action == "set_heating") {
        apply = apply_heating;
    } else if (action == "set_regulation") {
        apply = apply_regulation;
    } else if (action == "set_override") {
        apply = apply_override;
    } else if (action == "set_satellite") {
        apply = apply_satellite;
    }
    if (!apply) {
        return {nullptr, "unsupported_operation", "404 Not Found"};
    }
    if (!cJSON_IsObject(payload)) {
        return {nullptr, "invalid_settings", "400 Bad Request"};
    }
    const std::unique_ptr<char, decltype(&cJSON_free)> body(cJSON_PrintUnformatted(payload), &cJSON_free);
    if (!body) {
        return completed(nullptr, false);
    }
    return apply(body.get(), std::strlen(body.get()), expires_utc_ms);
}

bool start_lan_api(esp_netif_t *netif)
{
    static httpd_handle_t server = nullptr;
    if (server) {
        return true;
    }
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.lru_purge_enable = true;
    config.max_uri_handlers = 10;
    config.stack_size = 6144;
    auto result = httpd_start(&server, &config);
    if (result == ESP_OK) {
        const httpd_uri_t routes[] = {
            {.uri = telemetry_path, .method = HTTP_GET, .handler = get_telemetry, .user_ctx = netif},
            {.uri = heating_path, .method = HTTP_GET, .handler = heating, .user_ctx = netif},
            {.uri = heating_path, .method = HTTP_PUT, .handler = heating, .user_ctx = netif},
            {.uri = transitions_path, .method = HTTP_GET, .handler = get_heat_transitions, .user_ctx = netif},
            {.uri = regulation_path, .method = HTTP_GET, .handler = regulation, .user_ctx = netif},
            {.uri = regulation_path, .method = HTTP_PUT, .handler = regulation, .user_ctx = netif},
            {.uri = override_path, .method = HTTP_PUT, .handler = write_settings<apply_override, max_settings_body>, .user_ctx = netif},
            {.uri = satellite_path, .method = HTTP_PUT, .handler = write_settings<apply_satellite, 512>, .user_ctx = netif},
            {.uri = history_path, .method = HTTP_GET, .handler = get_history<SampleRecord>, .user_ctx = netif},
            {.uri = events_path, .method = HTTP_GET, .handler = get_history<EventRecord>, .user_ctx = netif},
        };
        for (const auto &route : routes) {
            result = httpd_register_uri_handler(server, &route);
            if (result != ESP_OK) {
                break;
            }
        }
        if (result == ESP_OK) {
            ESP_LOGI(tag, "HTTP API ready on port %u", config.server_port);
            return true;
        }
        httpd_stop(server);
        server = nullptr;
    }
    ESP_LOGE(tag, "HTTP API startup failed: %s", esp_err_to_name(result));
    return false;
}
