#include <cstring>
#include <iterator>
#include <memory>
#include <new>
#include <strings.h>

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
#include "local_config.h"
#include "satellites.h"

namespace {
constexpr char tag[] = "lan_api";
constexpr char telemetry_path[] = "/api/v1/telemetry";
constexpr char heating_path[] = "/api/v1/heating";
constexpr char transitions_path[] = "/api/v1/heating/transitions";
constexpr std::size_t max_settings_body = 256;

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

bool add_satellite(cJSON *array, std::size_t index)
{
    const auto reading = satellite_reading(index);
    const bool received = reading.received_at_us != 0;
    const auto now_us = esp_timer_get_time();
    const int64_t age_us = received ? now_us - reading.received_at_us : 0;
    const auto status = reading_status(reading, now_us);
    auto *entry = cJSON_CreateObject();
    if (!entry || !cJSON_AddItemToArray(array, entry)) {
        cJSON_Delete(entry);
        return false;
    }
    return cJSON_AddStringToObject(entry, "node_id", satellite_ids[index + 1]) &&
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
    const bool configured = heat_room_node_id[0] != '\0';
    return heating &&
           cJSON_AddStringToObject(heating, "mode", heat_mode_name()) &&
           cJSON_AddBoolToObject(heating, "requested", decision.requested) &&
           cJSON_AddStringToObject(heating, "reason", heat_reason_name(decision.reason)) &&
           cJSON_AddBoolToObject(heating, "enabled", settings.enabled) &&
           cJSON_AddBoolToObject(heating, "relay_commanded", snapshot.relay_commanded) &&
           cJSON_AddNumberToObject(heating, "hysteresis_centi_c", settings.hysteresis_centi_c) &&
           cJSON_AddNumberToObject(heating, "startup_delay_s", settings.timings.startup_delay_s) &&
           cJSON_AddNumberToObject(heating, "minimum_off_s", settings.timings.minimum_off_s) &&
           cJSON_AddNumberToObject(heating, "minimum_on_s", settings.timings.minimum_on_s) &&
           cJSON_AddNumberToObject(heating, "startup_delay_remaining_ms", decision.startup_delay_remaining_ms) &&
           cJSON_AddNumberToObject(heating, "minimum_off_remaining_ms", decision.minimum_off_remaining_ms) &&
           cJSON_AddNumberToObject(heating, "minimum_on_remaining_ms", decision.minimum_on_remaining_ms) &&
           (configured ? cJSON_AddStringToObject(heating, "node_id", heat_room_node_id)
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

esp_err_t get_heat_transitions(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    const std::unique_ptr<HeatTransitionLog> log(new (std::nothrow) HeatTransitionLog);
    if (!log) {
        return httpd_resp_send_err(request, HTTPD_500_INTERNAL_SERVER_ERROR, nullptr);
    }
    const auto uptime_ms = read_heat_transitions(*log);
    auto *response = cJSON_CreateObject();
    auto *entries = response ? cJSON_AddArrayToObject(response, "transitions") : nullptr;
    bool ready = entries && cJSON_AddNumberToObject(response, "uptime_ms", uptime_ms) &&
                 cJSON_AddStringToObject(response, "mode", heat_mode_name());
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
    return send_json(request, response, ready);
}

esp_err_t get_telemetry(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    auto *response = cJSON_CreateObject();
    auto *array = response ? cJSON_AddArrayToObject(response, "satellites") : nullptr;
    bool ready = array != nullptr;
    for (std::size_t i = 0; i + 1 < std::size(satellite_ids) && ready; ++i) {
        ready = add_satellite(array, i);
    }
    if (ready) {
        ready = fill_heating(cJSON_AddObjectToObject(response, "heating"), heat_snapshot());
    }
    return send_json(request, response, ready);
}

esp_err_t send_heating(httpd_req_t *request, const HeatSnapshot &snapshot)
{
    auto *response = cJSON_CreateObject();
    return send_json(request, response, fill_heating(response, snapshot));
}

esp_err_t settings_error(httpd_req_t *request, const char *status, const char *code)
{
    httpd_resp_set_status(request, status);
    auto *response = cJSON_CreateObject();
    return send_json(request, response, response && cJSON_AddStringToObject(response, "error", code));
}

esp_err_t heating(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, nullptr);
    }
    if (request->method == HTTP_GET) {
        return send_heating(request, heat_snapshot());
    }
    if (heat_room_node_id[0] == '\0') {
        return settings_error(request, "409 Conflict", "unconfigured");
    }
    if (request->content_len > max_settings_body) {
        httpd_resp_set_hdr(request, "Connection", "close");
        settings_error(request, "413 Content Too Large", "body_too_large");
        return ESP_FAIL;
    }

    char content_type[64]{};
    constexpr char json_type[] = "application/json";
    constexpr auto json_type_length = sizeof(json_type) - 1;
    if (httpd_req_get_hdr_value_str(request, "Content-Type", content_type, sizeof(content_type)) != ESP_OK ||
        strncasecmp(content_type, json_type, json_type_length) != 0 ||
        (content_type[json_type_length] != '\0' && content_type[json_type_length] != ';')) {
        return settings_error(request, "415 Unsupported Media Type", "unsupported_media_type");
    }

    char body[max_settings_body];
    std::size_t offset = 0;
    while (offset < request->content_len) {
        const int count = httpd_req_recv(request, body + offset, request->content_len - offset);
        if (count == HTTPD_SOCK_ERR_TIMEOUT) {
            settings_error(request, "408 Request Timeout", "body_timeout");
            return ESP_FAIL;
        }
        if (count <= 0) {
            return ESP_FAIL;
        }
        offset += static_cast<std::size_t>(count);
    }

    HeatSettingsUpdate update{};
    if (const char *error = parse_heat_settings(body, offset, update)) {
        return settings_error(request, "400 Bad Request", error);
    }
    HeatSnapshot snapshot{};
    if (!update_heat_settings(update, snapshot)) {
        return settings_error(request, "500 Internal Server Error", "settings_storage_failed");
    }
    return send_heating(request, snapshot);
}
}

void start_lan_api(esp_netif_t *netif)
{
    static httpd_handle_t server = nullptr;
    if (server) {
        return;
    }
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.lru_purge_enable = true;
    auto result = httpd_start(&server, &config);
    if (result == ESP_OK) {
        const httpd_uri_t routes[] = {
            {.uri = telemetry_path, .method = HTTP_GET, .handler = get_telemetry, .user_ctx = netif},
            {.uri = heating_path, .method = HTTP_GET, .handler = heating, .user_ctx = netif},
            {.uri = heating_path, .method = HTTP_PUT, .handler = heating, .user_ctx = netif},
            {.uri = transitions_path, .method = HTTP_GET, .handler = get_heat_transitions, .user_ctx = netif},
        };
        for (const auto &route : routes) {
            result = httpd_register_uri_handler(server, &route);
            if (result != ESP_OK) {
                break;
            }
        }
        if (result == ESP_OK) {
            ESP_LOGI(tag, "HTTP API ready on port %u", config.server_port);
            return;
        }
        httpd_stop(server);
        server = nullptr;
    }
    ESP_LOGE(tag, "HTTP API startup failed: %s", esp_err_to_name(result));
}
