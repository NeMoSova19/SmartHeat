#include <cstring>
#include <iterator>

#include "cJSON.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"

#include "heat_control.h"
#include "local_config.h"
#include "satellites.h"

namespace {
constexpr char tag[] = "lan_api";
constexpr char telemetry_path[] = "/api/v1/telemetry";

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

bool add_satellite(cJSON *array, std::size_t index)
{
    const auto reading = satellite_reading(index);
    const bool received = reading.received_at_us != 0;
    const auto now_us = esp_timer_get_time();
    const int64_t age_us = received ? now_us - reading.received_at_us : 0;
    const char *status = "waiting";
    switch (reading_status(reading, now_us)) {
        case ReadingStatus::waiting: break;
        case ReadingStatus::sensor_error: status = "sensor_error"; break;
        case ReadingStatus::stale: status = "stale"; break;
        case ReadingStatus::fresh: status = "fresh"; break;
    }
    auto *entry = cJSON_CreateObject();
    if (!entry || !cJSON_AddItemToArray(array, entry)) {
        cJSON_Delete(entry);
        return false;
    }
    return cJSON_AddStringToObject(entry, "node_id", satellite_ids[index + 1]) &&
           cJSON_AddStringToObject(entry, "status", status) &&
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

bool add_heating(cJSON *response)
{
    auto *heating = cJSON_AddObjectToObject(response, "heating");
    const auto decision = heat_decision();
    const bool configured = heat_room_node_id[0] != '\0';
    return heating &&
           cJSON_AddStringToObject(heating, "mode", "simulation") &&
           cJSON_AddBoolToObject(heating, "requested", decision.requested) &&
           cJSON_AddStringToObject(heating, "reason", heat_reason_name(decision.reason)) &&
           (configured ? cJSON_AddStringToObject(heating, "node_id", heat_room_node_id)
                       : cJSON_AddNullToObject(heating, "node_id")) &&
           (configured ? cJSON_AddNumberToObject(heating, "setpoint_centi_c", heat_setpoint_centi_c)
                       : cJSON_AddNullToObject(heating, "setpoint_centi_c"));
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
    char *body = ready && add_heating(response) ? cJSON_PrintUnformatted(response) : nullptr;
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
        httpd_uri_t telemetry{};
        telemetry.uri = telemetry_path;
        telemetry.method = HTTP_GET;
        telemetry.handler = get_telemetry;
        telemetry.user_ctx = netif;
        result = httpd_register_uri_handler(server, &telemetry);
        if (result == ESP_OK) {
            ESP_LOGI(tag, "HTTP telemetry ready on port %u%s", config.server_port, telemetry_path);
            return;
        }
        httpd_stop(server);
        server = nullptr;
    }
    ESP_LOGE(tag, "HTTP telemetry startup failed: %s", esp_err_to_name(result));
}
