#include <atomic>
#include <ctime>
#include <sys/time.h>

#include "esp_log.h"
#include "esp_netif_sntp.h"
#include "esp_sntp.h"
#include "history.h"
#include "network_time.h"

namespace {
std::atomic<uint32_t> last_sync{};

void on_sync(timeval *time)
{
    if (time->tv_sec > 0 && time->tv_sec <= UINT32_MAX) {
        last_sync.store(static_cast<uint32_t>(time->tv_sec));
        record_event(EventCode::clock_sync);
    }
}
}

uint32_t current_utc_s()
{
    if (!last_sync.load()) {
        return 0;
    }
    const auto now = std::time(nullptr);
    return now > 0 && now <= UINT32_MAX ? static_cast<uint32_t>(now) : 0;
}

uint32_t last_clock_sync_utc_s()
{
    return last_sync.load();
}

bool remote_request_expired(int64_t expires_utc_ms)
{
    if (!expires_utc_ms) {
        return false;
    }
    timeval wall{};
    gettimeofday(&wall, nullptr);
    const int64_t now_ms = int64_t{wall.tv_sec} * 1000 + wall.tv_usec / 1000;
    return !current_utc_s() || now_ms >= expires_utc_ms;
}

void start_network_time()
{
    static bool started{};
    if (started) {
        return;
    }
    esp_sntp_set_sync_interval(clock_sync_interval_s * 1000);
    esp_sntp_config_t config = ESP_NETIF_SNTP_DEFAULT_CONFIG("pool.ntp.org");
    config.wait_for_sync = false;
    config.sync_cb = on_sync;
    const auto result = esp_netif_sntp_init(&config);
    started = result == ESP_OK;
    if (!started) {
        ESP_LOGW("clock", "SNTP initialization failed: %s", esp_err_to_name(result));
    }
}
