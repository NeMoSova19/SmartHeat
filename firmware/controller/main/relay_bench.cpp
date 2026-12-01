#include <cstdint>
#include <string_view>

#include "driver/gpio.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace {
constexpr char tag[] = "relay_bench";
constexpr gpio_num_t relay_pin = GPIO_NUM_21;

void pulse(int64_t duration_ms)
{
    ESP_ERROR_CHECK(gpio_set_level(relay_pin, 1));
    const auto started = esp_timer_get_time();
    ESP_LOGI(tag, "ON GPIO21=%d pulse_ms=%lld", gpio_get_level(relay_pin), duration_ms);
    // Команды, полученные во время импульса, не ставятся в очередь.
    uint8_t ignored[64];
    while (esp_timer_get_time() - started < duration_ms * 1000) {
        usb_serial_jtag_read_bytes(ignored, sizeof(ignored), 1);
    }
    ESP_ERROR_CHECK(gpio_set_level(relay_pin, 0));
    const auto elapsed_ms = (esp_timer_get_time() - started) / 1000;
    ESP_LOGI(tag, "OFF GPIO21=%d pulse_ms=%lld", gpio_get_level(relay_pin), elapsed_ms);
}

void run_bench(void *)
{
    char line[32];
    size_t length = 0;
    for (;;) {
        char byte;
        if (usb_serial_jtag_read_bytes(&byte, 1, portMAX_DELAY) != 1) {
            continue;
        }
        if (byte != '\n') {
            if (length < sizeof(line)) {
                line[length++] = byte;
            }
            continue;
        }
        const std::string_view command(line, length);
        length = 0;
        if (command == "relay status") {
            ESP_LOGI(tag, "READY GPIO21=%d", gpio_get_level(relay_pin));
        } else if (command == "relay pulse 10") {
            pulse(10'000);
        } else if (command == "relay pulse 30") {
            pulse(30'000);
        }
    }
}
}

void start_relay_bench()
{
    gpio_config_t config{};
    config.pin_bit_mask = 1ULL << relay_pin;
    config.mode = GPIO_MODE_INPUT_OUTPUT;
    config.pull_down_en = GPIO_PULLDOWN_ENABLE;
    ESP_ERROR_CHECK(gpio_config(&config));
    ESP_ERROR_CHECK(gpio_set_level(relay_pin, 0));
    usb_serial_jtag_driver_config_t usb_config = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb_config));
    usb_serial_jtag_vfs_use_driver();
    ESP_LOGI(tag, "READY GPIO21=%d", gpio_get_level(relay_pin));
    if (xTaskCreate(run_bench, "relay_bench", 3072, nullptr, 6, nullptr) != pdPASS) {
        ESP_LOGE(tag, "Unable to start relay bench task");
    }
}
