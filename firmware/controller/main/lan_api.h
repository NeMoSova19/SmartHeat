#pragma once

#include <cstdint>

struct cJSON;

cJSON *make_telemetry();

struct ControllerReply {
    cJSON *data{};
    const char *error{};
    const char *http_status{};
};

ControllerReply controller_request(const char *operation, const cJSON *payload,
                                   uint64_t cursor, int64_t expires_utc_ms);
