#include <inttypes.h>

#include "esp_chip_info.h"
#include "esp_flash.h"
#include "esp_log.h"
#include "heat_control.h"
#include "history.h"
#include "nvs_flash.h"
#include "ota.h"
#include "satellites.h"

void start_wifi();
#if SMARTHEAT_RELAY_BENCH
void start_relay_bench();
#endif

extern "C" void app_main()
{
#if SMARTHEAT_RELAY_BENCH
    start_relay_bench();
#endif
    constexpr char tag[] = "smartheat";
    esp_chip_info_t chip{};
    esp_chip_info(&chip);

    uint32_t flash_bytes = 0;
    if (esp_flash_get_physical_size(nullptr, &flash_bytes) == ESP_OK) {
        ESP_LOGI(tag, "ESP32-S3: cores=%u revision=%u flash=%" PRIu32 " bytes",
                 static_cast<unsigned>(chip.cores), static_cast<unsigned>(chip.revision), flash_bytes);
    } else {
        ESP_LOGW(tag, "Flash size probe failed");
    }

    const bool trial = begin_ota_trial();
    ESP_ERROR_CHECK(nvs_flash_init());
    start_history();
    load_satellite_configs();
    start_heat_control(trial);
    start_satellite_scan();
    start_wifi();
    if (trial) {
        verify_ota_trial();
    }
}
