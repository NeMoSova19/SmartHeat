#pragma once

#include <cstdint>

void start_network_time();
uint32_t current_utc_s();
uint32_t last_clock_sync_utc_s();
bool remote_request_expired(int64_t expires_utc_ms);
constexpr unsigned clock_sync_interval_s = 3600;
