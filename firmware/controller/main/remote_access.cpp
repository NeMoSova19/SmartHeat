#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <memory>
#include <sys/time.h>

#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#include "heat_control.h"
#include "lan_api.h"
#include "local_config.h"
#include "network_time.h"
#include "ota.h"
#include "regulation.h"
#include "remote_access.h"

namespace {
constexpr char tag[] = "remote_access";
constexpr int64_t telemetry_interval_us = 5'000'000;
constexpr int64_t max_command_age_ms = 8'000;
constexpr int max_message = 1024;
struct Message {
    unsigned session;
    char data[max_message];
};
using Json = std::unique_ptr<cJSON, decltype(&cJSON_Delete)>;
using JsonText = std::unique_ptr<char, decltype(&cJSON_free)>;
QueueHandle_t messages;
std::atomic<unsigned> session;
std::atomic<unsigned> telemetry_session{};
esp_websocket_client_handle_t socket;

void on_websocket(void *, esp_event_base_t, int32_t event, void *data)
{
    if (event == WEBSOCKET_EVENT_CONNECTED || event == WEBSOCKET_EVENT_DISCONNECTED) {
        ++session;
    }
    if (event != WEBSOCKET_EVENT_DATA) {
        return;
    }
    const auto &payload = *static_cast<esp_websocket_event_data_t *>(data);
    if (payload.op_code != 1 || !payload.fin || payload.payload_offset != 0 ||
        payload.data_len != payload.payload_len || payload.data_len <= 0 ||
        payload.data_len >= max_message || std::memchr(payload.data_ptr, 0, payload.data_len)) {
        return;
    }
    Message message{};
    message.session = session.load();
    std::memcpy(message.data, payload.data_ptr, payload.data_len);
    xQueueSend(messages, &message, 0);
}

bool send(cJSON *json)
{
    if (!json || !esp_websocket_client_is_connected(socket)) {
        return false;
    }
    const JsonText text(cJSON_PrintUnformatted(json), &cJSON_free);
    if (text) {
        const auto size = static_cast<int>(std::strlen(text.get()));
        return esp_websocket_client_send_text(socket, text.get(), size, pdMS_TO_TICKS(700)) == size;
    }
    return false;
}

void send_telemetry()
{
    const Json envelope(cJSON_CreateObject(), &cJSON_Delete);
    const auto snapshot = make_telemetry();
    if (!envelope || !snapshot || !cJSON_AddItemToObject(envelope.get(), "data", snapshot)) {
        cJSON_Delete(snapshot);
        return;
    }
    if (cJSON_AddStringToObject(envelope.get(), "type", "telemetry") &&
        cJSON_AddBoolToObject(envelope.get(), "full_api", true) && add_remote_ota_status(snapshot)) {
        const auto active_session = session.load();
        if (send(envelope.get())) {
            telemetry_session = active_session;
        }
    }
}

ControllerReply apply_command(const cJSON *input, const char *type)
{
    const auto *expires = cJSON_GetObjectItemCaseSensitive(input, "expires_utc_ms");
    if (!current_utc_s()) {
        return {nullptr, "clock_unavailable"};
    }
    timeval wall{};
    gettimeofday(&wall, nullptr);
    const int64_t now_ms = int64_t{wall.tv_sec} * 1000 + wall.tv_usec / 1000;
    if (!cJSON_IsNumber(expires) || expires->valuedouble <= now_ms ||
        expires->valuedouble > now_ms + max_command_age_ms) {
        return {nullptr, "expired"};
    }
    const auto deadline = static_cast<int64_t>(expires->valuedouble);
    if (!std::strcmp(type, "start_ota")) {
        const auto *job = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(input, "job_id"));
        const auto *sha256 = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(input, "sha256"));
        const auto *signature = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(input, "signature"));
        const auto *size = cJSON_GetObjectItemCaseSensitive(input, "size");
        if (!cJSON_IsNumber(size) || size->valueint <= 0 || size->valuedouble != size->valueint) {
            return {nullptr, "ota_invalid_image"};
        }
        return {nullptr, begin_remote_ota(job, size->valueint, sha256, signature, deadline)};
    }
    if (!std::strcmp(type, "controller_request")) {
        const auto *operation = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(input, "operation"));
        const auto *cursor = cJSON_GetObjectItemCaseSensitive(input, "cursor");
        if (!operation || !cJSON_IsNumber(cursor) || cursor->valuedouble < 0 ||
            cursor->valuedouble > 9007199254740991.0 || std::floor(cursor->valuedouble) != cursor->valuedouble) {
            return {nullptr, "invalid_request"};
        }
        return controller_request(operation, cJSON_GetObjectItemCaseSensitive(input, "payload"),
                                  static_cast<uint64_t>(cursor->valuedouble), deadline);
    }
    if (!std::strcmp(type, "set_control_enabled")) {
        const auto *enabled = cJSON_GetObjectItemCaseSensitive(input, "enabled");
        const char *result = cJSON_IsBool(enabled) ? set_remote_control_enabled(cJSON_IsTrue(enabled), deadline)
                                                 : "invalid_settings";
        return {nullptr, std::strcmp(result, "applied") ? result : nullptr};
    }
    const auto *setpoint = cJSON_GetObjectItemCaseSensitive(input, "setpoint_centi_c");
    if (!cJSON_IsNull(setpoint) &&
        (!cJSON_IsNumber(setpoint) || setpoint->valuedouble != setpoint->valueint ||
         !valid_heat_setpoint(setpoint->valueint) || setpoint->valueint < 1500 ||
         setpoint->valueint > 3500)) {
        return {nullptr, "invalid_setpoint"};
    }
    switch (update_temperature_override(cJSON_IsNull(setpoint) ? 0 : setpoint->valueint, deadline)) {
        case OverrideResult::saved: return {};
        case OverrideResult::schedule_unavailable: return {nullptr, "schedule_unavailable"};
        case OverrideResult::storage_failed: return {nullptr, "storage_failed"};
        case OverrideResult::maintenance: return {nullptr, "maintenance"};
        case OverrideResult::expired: return {nullptr, "expired"};
    }
    return {nullptr, "storage_failed"};
}

void receive(const Message &message)
{
    if (std::strstr(message.data, "\\u0000")) {
        return;
    }
    const Json input(cJSON_ParseWithOpts(message.data, nullptr, true), &cJSON_Delete);
    const auto *type = cJSON_GetObjectItemCaseSensitive(input.get(), "type");
    const auto *id = cJSON_GetObjectItemCaseSensitive(input.get(), "id");
    if (!cJSON_IsString(type) ||
        (std::strcmp(type->valuestring, "set_temporary_setpoint") &&
         std::strcmp(type->valuestring, "set_control_enabled") &&
         std::strcmp(type->valuestring, "start_ota") &&
         std::strcmp(type->valuestring, "controller_request")) ||
        !cJSON_IsString(id) || std::strlen(id->valuestring) != 32 ||
        id->valuestring[std::strspn(id->valuestring, "0123456789abcdef")] ||
        message.session != session.load() || !esp_websocket_client_is_connected(socket)) {
        return;
    }
    const auto reply = apply_command(input.get(), type->valuestring);
    Json payload(reply.data, &cJSON_Delete);
    const Json response(cJSON_CreateObject(), &cJSON_Delete);
    if (response && cJSON_AddStringToObject(response.get(), "type", "result") &&
        cJSON_AddStringToObject(response.get(), "id", id->valuestring) &&
        cJSON_AddStringToObject(response.get(), "result", reply.error ? reply.error : "applied") &&
        (!payload || cJSON_AddItemToObject(response.get(), "data", payload.get()))) {
        payload.release();
        send(response.get());
    }
}

void run(void *)
{
    // На холодном старте дожидаемся SNTP для полной проверки сертификата.
    while (!current_utc_s()) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    const auto *uri = reinterpret_cast<const char *>(remote_url);
    char headers[sizeof remote_key + 32]{};
    snprintf(headers, sizeof headers, "Authorization: Bearer %s\r\n",
             reinterpret_cast<const char *>(remote_key));
    esp_websocket_client_config_t config{};
    config.uri = uri;
    config.headers = headers;
    config.crt_bundle_attach = esp_crt_bundle_attach;
    config.enable_close_reconnect = true;
    config.reconnect_timeout_ms = 8000;
    config.network_timeout_ms = 3000;
    config.task_stack = 5120;
    socket = esp_websocket_client_init(&config);
    if (!socket ||
        esp_websocket_register_events(socket, WEBSOCKET_EVENT_ANY, on_websocket, nullptr) != ESP_OK ||
        esp_websocket_client_start(socket) != ESP_OK) {
        ESP_LOGE(tag, "Remote channel failed to start");
        if (socket) {
            esp_websocket_client_destroy(socket);
        }
        vTaskDelete(nullptr);
        return;
    }
    int64_t next_send = 0;
    unsigned last_session = 0;
    for (;;) {
        Message message{};
        if (xQueueReceive(messages, &message, pdMS_TO_TICKS(250)) == pdTRUE) {
            receive(message);
        }
        const auto current_session = session.load();
        const auto now = esp_timer_get_time();
        if (esp_websocket_client_is_connected(socket) &&
            (current_session != last_session || now >= next_send)) {
            send_telemetry();
            next_send = now + telemetry_interval_us;
            last_session = current_session;
        }
    }
}
}

bool remote_access_enabled()
{
    return remote_url[0] != 0;
}

bool remote_telemetry_ready()
{
    const auto active_session = session.load();
    return active_session && telemetry_session.load() == active_session;
}

void start_remote_access()
{
    if (!remote_access_enabled()) {
        return;
    }
    messages = xQueueCreate(4, sizeof(Message));
    if (!messages || xTaskCreate(run, "remote_access", 6144, nullptr, 3, nullptr) != pdPASS) {
        ESP_LOGE(tag, "Remote channel task unavailable");
    }
}
