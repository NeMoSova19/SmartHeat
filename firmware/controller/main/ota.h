#pragma once

#include <cstddef>
#include <cstdint>

struct esp_netif_obj;
struct cJSON;

bool begin_ota_trial();
void verify_ota_trial();
bool start_ota_server(esp_netif_obj *netif);
const char *begin_remote_ota(const char *job, std::size_t size, const char *sha256,
                             const char *signature, int64_t expires_utc_ms);
bool add_remote_ota_status(cJSON *root);
