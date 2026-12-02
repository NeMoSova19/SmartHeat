#include <array>
#include <cstdio>
#include <cstring>
#include <string_view>

#include "esp_app_desc.h"
#include "esp_app_format.h"
#include "esp_https_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/sha256.h"

extern "C" {
#include "mbedtls/constant_time.h"
}

#include "heat_control.h"
#include "ota.h"
#include "satellites.h"

bool ota_network_ready();
bool from_home_subnet(httpd_req_t *request);

namespace {
constexpr char tag[] = "ota";
constexpr unsigned trial_seconds = 45;
constexpr int64_t upload_timeout_us = 120'000'000;
constexpr std::size_t descriptor_offset = sizeof(esp_image_header_t) + sizeof(esp_image_segment_header_t);
constexpr std::size_t header_size = descriptor_offset + sizeof(esp_app_desc_t);
esp_timer_handle_t trial_timer{};
esp_timer_handle_t restart_timer{};

extern const uint8_t cert_start[] asm("_binary_ota_cert_pem_start");
extern const uint8_t cert_end[] asm("_binary_ota_cert_pem_end");
extern const uint8_t key_start[] asm("_binary_ota_key_pem_start");
extern const uint8_t key_end[] asm("_binary_ota_key_pem_end");
extern const char token_start[] asm("_binary_ota_token_txt_start");

bool pending_verify()
{
    esp_ota_img_states_t state{};
    return esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
           state == ESP_OTA_IMG_PENDING_VERIFY;
}

bool running_slot_is_selected()
{
    const auto *boot = esp_ota_get_boot_partition();
    return boot && boot->address == esp_ota_get_running_partition()->address;
}

void restart(void *) { esp_restart(); }

void reject_trial(void *)
{
    ESP_LOGE(tag, "OTA startup check failed; rolling back");
    const auto result = esp_ota_mark_app_invalid_rollback_and_reboot();
    ESP_LOGE(tag, "OTA rollback request failed: %s", esp_err_to_name(result));
    // Сброс неподтверждённого образа даёт загрузчику возможность выполнить откат.
    esp_restart();
}

bool authorized(httpd_req_t *request)
{
    if (!from_home_subnet(request)) {
        return false;
    }
    constexpr std::string_view prefix = "Bearer ";
    char header[prefix.size() + 64 + 1]{};
    return httpd_req_get_hdr_value_str(request, "Authorization", header, sizeof(header)) == ESP_OK &&
           std::string_view(header).size() == sizeof(header) - 1 &&
           std::string_view(header).starts_with(prefix) &&
           mbedtls_ct_memcmp(header + prefix.size(), token_start, 64) == 0;
}

esp_err_t reply(httpd_req_t *request, const char *status, const char *body)
{
    httpd_resp_set_status(request, status);
    httpd_resp_set_type(request, "application/json");
    httpd_resp_set_hdr(request, "Connection", "close");
    return httpd_resp_sendstr(request, body);
}

esp_err_t refuse(httpd_req_t *request, const char *status, const char *body)
{
    reply(request, status, body);
    return ESP_FAIL;
}

bool read_exact(httpd_req_t *request, uint8_t *data, std::size_t length, int64_t deadline)
{
    while (length && esp_timer_get_time() < deadline) {
        const int count = httpd_req_recv(request, reinterpret_cast<char *>(data), length);
        if (count <= 0) {
            return false;
        }
        length -= count;
        data += count;
    }
    return length == 0;
}

bool get_digest(httpd_req_t *request, std::array<uint8_t, 32> &digest)
{
    char hex[65]{};
    if (httpd_req_get_hdr_value_str(request, "X-Firmware-SHA256", hex, sizeof(hex)) != ESP_OK ||
        std::strlen(hex) != sizeof(hex) - 1) {
        return false;
    }
    constexpr std::string_view digits = "0123456789abcdef";
    for (std::size_t i = 0; i < digest.size(); ++i) {
        const auto hi = digits.find(hex[2 * i]);
        const auto lo = digits.find(hex[2 * i + 1]);
        if (hi == digits.npos || lo == digits.npos) {
            return false;
        }
        digest[i] = static_cast<uint8_t>(hi * 16 + lo);
    }
    return true;
}

bool compatible_header(const uint8_t *data)
{
    esp_image_header_t image{};
    esp_app_desc_t candidate{};
    std::memcpy(&image, data, sizeof(image));
    std::memcpy(&candidate, data + descriptor_offset, sizeof(candidate));
    const auto *current = esp_app_get_description();
    const std::string_view current_version(current->version);
    const auto separator = current_version.find('-');
    return image.magic == ESP_IMAGE_HEADER_MAGIC && image.chip_id == ESP_CHIP_ID_ESP32S3 &&
           candidate.magic_word == ESP_APP_DESC_MAGIC_WORD &&
           std::strncmp(candidate.project_name, current->project_name, sizeof(candidate.project_name)) == 0 &&
           separator != current_version.npos &&
           std::string_view(candidate.version, sizeof(candidate.version)).starts_with(
               current_version.substr(0, separator + 1));
}

esp_err_t receive_image(httpd_req_t *request, const esp_partition_t *target, const uint8_t *header,
                        const std::array<uint8_t, 32> &expected, int64_t deadline)
{
    // ESP-IDF пытается сбросить старую запись при begin, но игнорирует результат.
    // Если запись есть, проверяем её удаление до первой записи в раздел.
    esp_ota_img_states_t previous_state{};
    const auto state_result = esp_ota_get_state_partition(target, &previous_state);
    if (state_result == ESP_OK) {
        const auto result = esp_ota_invalidate_inactive_ota_data_slot();
        if (result != ESP_OK) {
            return result;
        }
    } else if (state_result != ESP_ERR_NOT_FOUND) {
        return state_result;
    }
    esp_ota_handle_t handle{};
    auto result = esp_ota_begin(target, OTA_WITH_SEQUENTIAL_WRITES, &handle);
    if (result != ESP_OK) {
        return result;
    }
    mbedtls_sha256_context hash;
    mbedtls_sha256_init(&hash);
    std::array<uint8_t, 32> actual{};
    const auto write_chunk = [&](const uint8_t *block, std::size_t size) {
        if (mbedtls_sha256_update(&hash, block, size) != 0) {
            return ESP_FAIL;
        }
        return esp_ota_write(handle, block, size);
    };
    result = mbedtls_sha256_starts(&hash, 0) == 0 ? write_chunk(header, header_size) : ESP_FAIL;
    uint8_t buffer[2048];
    for (std::size_t remaining = request->content_len - header_size; result == ESP_OK && remaining;) {
        const auto size = remaining < sizeof(buffer) ? remaining : sizeof(buffer);
        if (!read_exact(request, buffer, size, deadline)) {
            result = ESP_ERR_TIMEOUT;
            break;
        }
        result = write_chunk(buffer, size);
        remaining -= size;
        taskYIELD();
    }
    if (result == ESP_OK && (mbedtls_sha256_finish(&hash, actual.data()) != 0 || actual != expected)) {
        result = ESP_ERR_INVALID_CRC;
    }
    mbedtls_sha256_free(&hash);
    if (result != ESP_OK) {
        esp_ota_abort(handle);
        return result;
    }
    return esp_ota_end(handle);
}

esp_err_t upload(httpd_req_t *request)
{
    if (!authorized(request)) {
        return refuse(request, "403 Forbidden", R"({"error":"forbidden"})");
    }
    const auto *target = esp_ota_get_next_update_partition(nullptr);
    if (pending_verify() || !target || !running_slot_is_selected()) {
        return refuse(request, "409 Conflict", R"({"error":"ota_unavailable"})");
    }
    if (request->content_len < header_size || request->content_len > target->size) {
        return refuse(request, "413 Content Too Large", R"({"error":"invalid_image_size"})");
    }
    std::array<uint8_t, 32> expected{};
    if (!get_digest(request, expected)) {
        return refuse(request, "400 Bad Request", R"({"error":"invalid_sha256_header"})");
    }
    const auto deadline = esp_timer_get_time() + upload_timeout_us;
    uint8_t header[header_size];
    if (!read_exact(request, header, sizeof(header), deadline)) {
        return refuse(request, "408 Request Timeout", R"({"error":"image_receive_failed"})");
    }
    if (!compatible_header(header)) {
        return refuse(request, "422 Unprocessable Content", R"({"error":"incompatible_image"})");
    }
    set_heat_maintenance(true);
    auto result = receive_image(request, target, header, expected, deadline);
    if (result == ESP_OK) {
        result = esp_ota_set_boot_partition(target);
    }
    if (result == ESP_OK) {
        ESP_LOGI(tag, "Image verified, restarting into %s", target->label);
        const auto response = reply(request, "202 Accepted", R"({"status":"restarting"})");
        if (esp_timer_start_once(restart_timer, 500'000) != ESP_OK) {
            esp_restart();
        }
        return response;
    }
    set_heat_maintenance(false);
    ESP_LOGW(tag, "Image rejected: %s", esp_err_to_name(result));
    switch (result) {
        case ESP_ERR_INVALID_CRC:
            return refuse(request, "422 Unprocessable Content", R"({"error":"sha256_mismatch"})");
        case ESP_ERR_OTA_VALIDATE_FAILED:
            return refuse(request, "422 Unprocessable Content", R"({"error":"invalid_image"})");
        case ESP_ERR_TIMEOUT:
            return refuse(request, "408 Request Timeout", R"({"error":"image_receive_failed"})");
        default:
            return refuse(request, "500 Internal Server Error", R"({"error":"ota_write_failed"})");
    }
}

esp_err_t status(httpd_req_t *request)
{
    if (!authorized(request)) {
        return refuse(request, "403 Forbidden", R"({"error":"forbidden"})");
    }
    const auto *running = esp_ota_get_running_partition();
    const auto *app = esp_app_get_description();
    char digest[65]{};
    constexpr char digits[] = "0123456789abcdef";
    for (std::size_t i = 0; i < sizeof(app->app_elf_sha256); ++i) {
        digest[2 * i] = digits[app->app_elf_sha256[i] >> 4];
        digest[2 * i + 1] = digits[app->app_elf_sha256[i] & 15];
    }
    char body[256];
    std::snprintf(body, sizeof(body),
                  R"({"version":"%s","slot":"%s","elf_sha256":"%s","pending_verify":%s,"rollback_available":%s})",
                  app->version, running->label, digest, pending_verify() ? "true" : "false",
                  esp_ota_check_rollback_is_possible() ? "true" : "false");
    return reply(request, "200 OK", body);
}

esp_err_t rollback(httpd_req_t *request)
{
    if (!authorized(request)) {
        return refuse(request, "403 Forbidden", R"({"error":"forbidden"})");
    }
    if (pending_verify() || !running_slot_is_selected()) {
        return refuse(request, "409 Conflict", R"({"error":"ota_busy"})");
    }
    set_heat_maintenance(true);
    const auto result = esp_ota_mark_app_invalid_rollback();
    if (result != ESP_OK) {
        set_heat_maintenance(false);
        return refuse(request, "409 Conflict", R"({"error":"no_rollback_image"})");
    }
    const auto response = reply(request, "202 Accepted", R"({"status":"rolling_back"})");
    if (esp_timer_start_once(restart_timer, 500'000) != ESP_OK) {
        esp_restart();
    }
    return response;
}
}

bool begin_ota_trial()
{
    if (!pending_verify()) {
        return false;
    }
    esp_timer_create_args_t args{};
    args.callback = reject_trial;
    args.name = "ota_trial";
    ESP_ERROR_CHECK(esp_timer_create(&args, &trial_timer));
    ESP_ERROR_CHECK(esp_timer_start_once(trial_timer, trial_seconds * 1'000'000ULL));
    return true;
}

void verify_ota_trial()
{
    unsigned healthy_checks = 0;
    auto previous_cycles = heat_control_cycles();
    while (healthy_checks < 3) {
        vTaskDelay(pdMS_TO_TICKS(1100));
        const auto cycles = heat_control_cycles();
        healthy_checks = ota_network_ready() && satellite_scan_ready() && cycles != previous_cycles
                         ? healthy_checks + 1 : 0;
        previous_cycles = cycles;
    }
    // Успех принимает таймер самопроверки только пока он ещё ожидает срабатывания.
    if (esp_timer_stop(trial_timer) != ESP_OK) {
        return;
    }
    if (esp_ota_mark_app_valid_cancel_rollback() != ESP_OK) {
        reject_trial(nullptr);
        return;
    }
    esp_timer_delete(trial_timer);
    ESP_LOGI(tag, "OTA startup check passed");
    set_heat_maintenance(false);
}

bool start_ota_server(esp_netif_t *netif)
{
#if SMARTHEAT_RELAY_BENCH
    return true;
#else
    static httpd_handle_t server{};
    if (server) {
        return true;
    }
    if (!restart_timer) {
        esp_timer_create_args_t args{};
        args.callback = restart;
        args.name = "ota_restart";
        if (esp_timer_create(&args, &restart_timer) != ESP_OK) {
            return false;
        }
    }
    auto config = httpd_ssl_config_t HTTPD_SSL_CONFIG_DEFAULT();
    config.port_secure = 8443;
    config.httpd.stack_size = 12288;
    config.httpd.max_open_sockets = 2;
    config.servercert = cert_start;
    config.servercert_len = cert_end - cert_start;
    config.prvtkey_pem = key_start;
    config.prvtkey_len = key_end - key_start;
    auto result = httpd_ssl_start(&server, &config);
    if (result == ESP_OK) {
        const httpd_uri_t routes[] = {
            {.uri = "/api/v1/ota", .method = HTTP_GET, .handler = status, .user_ctx = netif},
            {.uri = "/api/v1/ota", .method = HTTP_PUT, .handler = upload, .user_ctx = netif},
            {.uri = "/api/v1/ota/rollback", .method = HTTP_POST, .handler = rollback, .user_ctx = netif},
        };
        for (const auto &route : routes) {
            result = httpd_register_uri_handler(server, &route);
            if (result != ESP_OK) {
                httpd_ssl_stop(server);
                server = nullptr;
                break;
            }
        }
    }
    if (result != ESP_OK) {
        ESP_LOGE(tag, "HTTPS server startup failed: %s", esp_err_to_name(result));
        return false;
    }
    ESP_LOGI(tag, "OTA HTTPS ready on port 8443");
    return true;
#endif
}
