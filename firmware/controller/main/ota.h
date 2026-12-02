#pragma once

struct esp_netif_obj;

bool begin_ota_trial();
void verify_ota_trial();
bool start_ota_server(esp_netif_obj *netif);
