#include <array>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <memory>
#include <new>
#include <string_view>

#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_app_format.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_https_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/pk.h"
#include "mbedtls/sha256.h"

extern "C" {
#include "mbedtls/constant_time.h"
}

#include "heat_control.h"
#include "local_config.h"
#include "network_time.h"
#include "ota.h"
#include "remote_access.h"
#include "satellites.h"
#include "settings_store.h"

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
std::atomic_flag ota_busy{};
portMUX_TYPE remote_status_lock = portMUX_INITIALIZER_UNLOCKED;

using Digest = std::array<uint8_t, 32>;
using Reader = int (*)(void *, char *, std::size_t);
struct RemoteJob {
    char id[33]{};
    std::size_t size{};
    Digest digest{};
};
struct RemoteStatus {
    char id[33]{};
    const char *phase{"idle"};
};
RemoteStatus remote_status;
struct TrialImage {
    uint32_t address{};
    Digest elf{};
};
constexpr char trial_namespace[] = "ota";
constexpr char trial_key[] = "remote_trial";

struct OtaLease {
    bool release{true};
    ~OtaLease() { if (release) ota_busy.clear(); }
};

extern const uint8_t cert_start[] asm("_binary_ota_cert_pem_start");
extern const uint8_t cert_end[] asm("_binary_ota_cert_pem_end");
extern const uint8_t key_start[] asm("_binary_ota_key_pem_start");
extern const uint8_t key_end[] asm("_binary_ota_key_pem_end");
extern const char token_start[] asm("_binary_ota_token_txt_start");
extern const uint8_t signing_public_start[] asm("_binary_ota_signing_public_pem_start");
extern const uint8_t signing_public_end[] asm("_binary_ota_signing_public_pem_end");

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

bool read_exact(Reader read, void *source, uint8_t *data, std::size_t length, int64_t deadline)
{
    while (length && esp_timer_get_time() < deadline) {
        const int count = read(source, reinterpret_cast<char *>(data), length);
        if (count <= 0 || static_cast<std::size_t>(count) > length) {
            return false;
        }
        length -= count;
        data += count;
    }
    return length == 0;
}

bool decode_hex(const char *hex, uint8_t *output, std::size_t size)
{
    if (!hex || std::strlen(hex) != size * 2) {
        return false;
    }
    constexpr std::string_view digits = "0123456789abcdef";
    for (std::size_t i = 0; i < size; ++i) {
        const auto hi = digits.find(hex[2 * i]);
        const auto lo = digits.find(hex[2 * i + 1]);
        if (hi == digits.npos || lo == digits.npos) {
            return false;
        }
        output[i] = static_cast<uint8_t>(hi * 16 + lo);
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

esp_err_t receive_image(Reader read, void *source, std::size_t length, const esp_partition_t *target,
                        const uint8_t *header, const Digest &expected, int64_t deadline)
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
    for (std::size_t remaining = length - header_size; result == ESP_OK && remaining;) {
        const auto size = remaining < sizeof(buffer) ? remaining : sizeof(buffer);
        if (!read_exact(read, source, buffer, size, deadline)) {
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

void schedule_restart()
{
    if (!restart_timer || esp_timer_start_once(restart_timer, 500'000) != ESP_OK) {
        esp_restart();
    }
}

const esp_partition_t *available_target()
{
    return pending_verify() || !running_slot_is_selected() ? nullptr : esp_ota_get_next_update_partition(nullptr);
}

esp_err_t install_image(Reader read, void *source, std::size_t length, const esp_partition_t *target,
                        const Digest &expected, bool remote)
{
    const auto deadline = esp_timer_get_time() + upload_timeout_us;
    uint8_t header[header_size];
    if (!read_exact(read, source, header, sizeof(header), deadline)) {
        return ESP_ERR_TIMEOUT;
    }
    if (!compatible_header(header)) {
        return ESP_ERR_INVALID_VERSION;
    }
    set_heat_maintenance(true);
    auto result = receive_image(read, source, length, target, header, expected, deadline);
    if (result == ESP_OK) {
        esp_app_desc_t candidate{};
        std::memcpy(&candidate, header + descriptor_offset, sizeof(candidate));
        TrialImage trial{target->address};
        std::memcpy(trial.elf.data(), candidate.app_elf_sha256, trial.elf.size());
        if (remote) {
            if (!write_setting(trial_namespace, trial_key, trial)) {
                result = ESP_FAIL;
            }
        } else {
            TrialImage previous{};
            if (read_setting(trial_namespace, trial_key, previous) && previous.address == trial.address &&
                previous.elf == trial.elf && !write_setting(trial_namespace, trial_key, TrialImage{})) {
                result = ESP_FAIL;
            }
        }
    }
    if (result == ESP_OK) {
        result = esp_ota_set_boot_partition(target);
    }
    if (result != ESP_OK) {
        set_heat_maintenance(false);
    }
    return result;
}

void set_remote_status(const RemoteJob &job, const char *phase)
{
    portENTER_CRITICAL(&remote_status_lock);
    std::memcpy(remote_status.id, job.id, sizeof(job.id));
    remote_status.phase = phase;
    portEXIT_CRITICAL(&remote_status_lock);
}

bool valid_signature(const Digest &image, const char *hex)
{
    uint8_t signature[72]{};
    const auto size = hex ? std::strlen(hex) / 2 : 0;
    if (!size || size > sizeof(signature) || !decode_hex(hex, signature, size)) {
        return false;
    }
    constexpr char domain[] = "SmartHeat OTA v1";
    Digest digest{};
    mbedtls_sha256_context hash;
    mbedtls_sha256_init(&hash);
    const auto url_size = std::strlen(reinterpret_cast<const char *>(remote_url)) + 1;
    const auto key_size = std::strlen(reinterpret_cast<const char *>(remote_key)) + 1;
    const bool ready = mbedtls_sha256_starts(&hash, 0) == 0 &&
        mbedtls_sha256_update(&hash, reinterpret_cast<const uint8_t *>(domain), sizeof(domain)) == 0 &&
        mbedtls_sha256_update(&hash, remote_url, url_size) == 0 &&
        mbedtls_sha256_update(&hash, remote_key, key_size) == 0 &&
        mbedtls_sha256_update(&hash, image.data(), image.size()) == 0 &&
        mbedtls_sha256_finish(&hash, digest.data()) == 0;
    mbedtls_sha256_free(&hash);
    mbedtls_pk_context key;
    mbedtls_pk_init(&key);
    const bool valid = ready &&
        mbedtls_pk_parse_public_key(&key, signing_public_start, signing_public_end - signing_public_start) == 0 &&
        mbedtls_pk_verify(&key, MBEDTLS_MD_SHA256, digest.data(), digest.size(), signature, size) == 0;
    mbedtls_pk_free(&key);
    return valid;
}

const char *download_and_install(const RemoteJob &job)
{
    const auto *target = available_target();
    if (!target || job.size > target->size) {
        return "ota_unavailable";
    }
    const std::string_view endpoint(reinterpret_cast<const char *>(remote_url));
    constexpr std::string_view suffix = "/ws/device";
    if (!endpoint.starts_with("wss://") || !endpoint.ends_with(suffix)) {
        return "ota_download_failed";
    }
    const auto address = endpoint.substr(6, endpoint.size() - 6 - suffix.size());
    char url[sizeof(remote_url) + 60]{};
    std::snprintf(url, sizeof(url), "https://%.*s/api/v1/ota/images/%s", static_cast<int>(address.size()),
                  address.data(), job.id);
    char authorization[sizeof(remote_key) + 8]{};
    std::snprintf(authorization, sizeof(authorization), "Bearer %s", reinterpret_cast<const char *>(remote_key));
    esp_http_client_config_t config{};
    config.url = url;
    config.crt_bundle_attach = esp_crt_bundle_attach;
    config.disable_auto_redirect = true;
    config.timeout_ms = 7000;
    const std::unique_ptr<esp_http_client, decltype(&esp_http_client_cleanup)>
        client(esp_http_client_init(&config), &esp_http_client_cleanup);
    if (!client || esp_http_client_set_header(client.get(), "Authorization", authorization) != ESP_OK ||
        esp_http_client_open(client.get(), 0) != ESP_OK ||
        esp_http_client_fetch_headers(client.get()) != static_cast<int64_t>(job.size) ||
        esp_http_client_get_status_code(client.get()) != 200 || esp_http_client_is_chunked_response(client.get())) {
        return "ota_download_failed";
    }
    const auto reader = [](void *source, char *buffer, std::size_t size) {
        return esp_http_client_read(static_cast<esp_http_client_handle_t>(source), buffer, size);
    };
    set_remote_status(job, "installing");
    switch (install_image(reader, client.get(), job.size, target, job.digest, true)) {
        case ESP_OK: return nullptr;
        case ESP_ERR_TIMEOUT: return "ota_download_failed";
        case ESP_ERR_INVALID_CRC: return "ota_hash_mismatch";
        case ESP_ERR_INVALID_VERSION:
        case ESP_ERR_OTA_VALIDATE_FAILED: return "ota_invalid_image";
        default: return "ota_write_failed";
    }
}

void run_remote_ota(void *argument)
{
    {
        OtaLease lease;
        const std::unique_ptr<RemoteJob> job(static_cast<RemoteJob *>(argument));
        if (const char *error = download_and_install(*job)) {
            set_remote_status(*job, error);
        } else {
            lease.release = false;
            set_remote_status(*job, "restarting");
            schedule_restart();
        }
    }
    vTaskDelete(nullptr);
}

esp_err_t upload(httpd_req_t *request)
{
    if (!authorized(request)) {
        return refuse(request, "403 Forbidden", R"({"error":"forbidden"})");
    }
    if (ota_busy.test_and_set()) {
        return refuse(request, "409 Conflict", R"({"error":"ota_busy"})");
    }
    OtaLease lease;
    const auto *target = available_target();
    if (!target) {
        return refuse(request, "409 Conflict", R"({"error":"ota_unavailable"})");
    }
    if (request->content_len < header_size || request->content_len > target->size) {
        return refuse(request, "413 Content Too Large", R"({"error":"invalid_image_size"})");
    }
    Digest expected{};
    char hex[65]{};
    if (httpd_req_get_hdr_value_str(request, "X-Firmware-SHA256", hex, sizeof(hex)) != ESP_OK ||
        !decode_hex(hex, expected.data(), expected.size())) {
        return refuse(request, "400 Bad Request", R"({"error":"invalid_sha256_header"})");
    }
    const auto reader = [](void *source, char *buffer, std::size_t size) {
        return httpd_req_recv(static_cast<httpd_req_t *>(source), buffer, size);
    };
    const auto result = install_image(reader, request, request->content_len, target, expected, false);
    if (result == ESP_OK) {
        lease.release = false;
        ESP_LOGI(tag, "Image verified, restarting into %s", target->label);
        const auto response = reply(request, "202 Accepted", R"({"status":"restarting"})");
        schedule_restart();
        return response;
    }
    ESP_LOGW(tag, "Image rejected: %s", esp_err_to_name(result));
    switch (result) {
        case ESP_ERR_INVALID_CRC:
            return refuse(request, "422 Unprocessable Content", R"({"error":"sha256_mismatch"})");
        case ESP_ERR_OTA_VALIDATE_FAILED:
            return refuse(request, "422 Unprocessable Content", R"({"error":"invalid_image"})");
        case ESP_ERR_INVALID_VERSION:
            return refuse(request, "422 Unprocessable Content", R"({"error":"incompatible_image"})");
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
    if (ota_busy.test_and_set()) {
        return refuse(request, "409 Conflict", R"({"error":"ota_busy"})");
    }
    OtaLease lease;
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
    lease.release = false;
    schedule_restart();
    return response;
}
}

const char *begin_remote_ota(const char *id, std::size_t size, const char *sha256,
                             const char *signature, int64_t expires_utc_ms)
{
    Digest digest{};
    if (!id || std::strlen(id) != 32 || id[std::strspn(id, "0123456789abcdef")] ||
        !decode_hex(sha256, digest.data(), digest.size()) || size < header_size) {
        return "ota_invalid_image";
    }
    if (ota_busy.test_and_set()) {
        return "ota_busy";
    }
    OtaLease lease;
    const auto *target = available_target();
    if (!target || size > target->size) {
        return "ota_unavailable";
    }
    if (!valid_signature(digest, signature)) {
        return "ota_invalid_signature";
    }
    if (remote_request_expired(expires_utc_ms)) {
        return "expired";
    }
    auto *job = new (std::nothrow) RemoteJob{};
    if (!job) {
        return "ota_unavailable";
    }
    std::memcpy(job->id, id, sizeof(job->id));
    job->size = size;
    job->digest = digest;
    set_remote_status(*job, "downloading");
    if (xTaskCreate(run_remote_ota, "remote_ota", 14336, job, 3, nullptr) != pdPASS) {
        set_remote_status(*job, "ota_unavailable");
        delete job;
        return "ota_unavailable";
    }
    lease.release = false;
    return nullptr;
}

bool add_remote_ota_status(cJSON *root)
{
    portENTER_CRITICAL(&remote_status_lock);
    const auto last = remote_status;
    portEXIT_CRITICAL(&remote_status_lock);
    const auto *app = esp_app_get_description();
    const auto *running = esp_ota_get_running_partition();
    char digest[65]{};
    constexpr char digits[] = "0123456789abcdef";
    for (std::size_t i = 0; i < sizeof(app->app_elf_sha256); ++i) {
        digest[2 * i] = digits[app->app_elf_sha256[i] >> 4];
        digest[2 * i + 1] = digits[app->app_elf_sha256[i] & 15];
    }
    const bool trial = pending_verify();
    auto *status = cJSON_AddObjectToObject(root, "ota");
    return status && cJSON_AddStringToObject(status, "version", app->version) &&
        cJSON_AddStringToObject(status, "slot", running->label) &&
        cJSON_AddStringToObject(status, "elf_sha256", digest) &&
        cJSON_AddBoolToObject(status, "pending_verify", trial) &&
        cJSON_AddBoolToObject(status, "ready", !trial && !ota_busy.test()) &&
        cJSON_AddStringToObject(status, "job_id", last.id) && cJSON_AddStringToObject(status, "phase", last.phase);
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
    TrialImage trial{};
    const bool remote = read_setting(trial_namespace, trial_key, trial) &&
        trial.address == esp_ota_get_running_partition()->address &&
        std::memcmp(trial.elf.data(), esp_app_get_description()->app_elf_sha256, trial.elf.size()) == 0;
    unsigned healthy_checks = 0;
    auto previous_cycles = heat_control_cycles();
    while (healthy_checks < 3) {
        vTaskDelay(pdMS_TO_TICKS(1100));
        const auto cycles = heat_control_cycles();
        healthy_checks = ota_network_ready() && satellite_scan_ready() && cycles != previous_cycles &&
                         (!remote || remote_telemetry_ready())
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
    if (remote) {
        write_setting(trial_namespace, trial_key, TrialImage{});
    }
    esp_timer_delete(trial_timer);
    ESP_LOGI(tag, "OTA startup check passed");
    set_heat_maintenance(false);
}

bool start_ota_server(esp_netif_t *netif)
{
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
}
