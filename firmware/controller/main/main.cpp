#include <inttypes.h>

#include "esp_chip_info.h"
#include "esp_flash.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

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

    for (uint32_t tick = 0;; ++tick) {
        ESP_LOGI(tag, "Controller alive: %" PRIu32, tick);
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}
