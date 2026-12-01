#include <inttypes.h>

#include "esp_chip_info.h"
#include "esp_flash.h"
#include "esp_log.h"
#include "heat_control.h"
#include "nvs_flash.h"
#include "satellites.h"

void start_wifi();

extern "C" void app_main()
{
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

    ESP_ERROR_CHECK(nvs_flash_init());
    start_heat_control();
    start_satellite_scan();
    start_wifi();
}
