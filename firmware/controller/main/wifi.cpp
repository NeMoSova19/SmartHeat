#include <cstring>
#include <atomic>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "local_config.h"
#include "network_time.h"
#include "ota.h"
#include "remote_access.h"

bool start_lan_api(esp_netif_t *netif);

namespace {
constexpr char tag[] = "wifi";
esp_timer_handle_t reconnect_timer;
std::atomic<bool> network_ready{};

void connect(void *)
{
    const esp_err_t result = esp_wifi_connect();
    if (result != ESP_OK) {
        ESP_LOGW(tag, "Connect request failed: %s", esp_err_to_name(result));
        esp_timer_start_once(reconnect_timer, 5'000'000);
    }
}

void on_event(void *, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        connect(nullptr);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        network_ready = false;
        const auto &event = *static_cast<wifi_event_sta_disconnected_t *>(data);
        ESP_LOGW(tag, "Disconnected (reason=%u), retry in 5 s", event.reason);
        esp_timer_start_once(reconnect_timer, 5'000'000);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        const auto &event = *static_cast<ip_event_got_ip_t *>(data);
        ESP_LOGI(tag, "Connected, IP " IPSTR, IP2STR(&event.ip_info.ip));
        const bool lan_ready = remote_access_enabled() || start_lan_api(event.esp_netif);
        const bool ota_ready = start_ota_server(event.esp_netif);
        network_ready = lan_ready && ota_ready;
        start_network_time();
    }
}
}

bool ota_network_ready()
{
    return network_ready.load();
}

void start_wifi()
{
    if (wifi_ssid[0] == 0) {
        ESP_LOGW(tag, "Wi-Fi is unconfigured");
        return;
    }

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    esp_timer_create_args_t timer_config{};
    timer_config.callback = connect;
    timer_config.name = "wifi_retry";
    ESP_ERROR_CHECK(esp_timer_create(&timer_config, &reconnect_timer));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, nullptr));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, nullptr));

    wifi_config_t config{};
    std::memcpy(config.sta.ssid, wifi_ssid, sizeof(wifi_ssid) - 1);
    std::memcpy(config.sta.password, wifi_password, sizeof(wifi_password) - 1);
    config.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;
    config.sta.pmf_cfg.capable = true;
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &config));
    ESP_ERROR_CHECK(esp_wifi_start());
    start_remote_access();
}
