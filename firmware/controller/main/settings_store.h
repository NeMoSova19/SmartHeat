#pragma once

#include <cstddef>

#include "nvs.h"

template <typename Value>
bool read_setting(const char *ns, const char *key, Value &value)
{
    nvs_handle_t handle{};
    if (nvs_open(ns, NVS_READONLY, &handle) != ESP_OK) {
        return false;
    }
    std::size_t size = sizeof(value);
    const auto result = nvs_get_blob(handle, key, &value, &size);
    nvs_close(handle);
    return result == ESP_OK && size == sizeof(value);
}

template <typename Value>
bool write_setting(const char *ns, const char *key, const Value &value)
{
    nvs_handle_t handle{};
    if (nvs_open(ns, NVS_READWRITE, &handle) != ESP_OK) {
        return false;
    }
    auto result = nvs_set_blob(handle, key, &value, sizeof(value));
    if (result == ESP_OK) {
        result = nvs_commit(handle);
    }
    nvs_close(handle);
    return result == ESP_OK;
}
