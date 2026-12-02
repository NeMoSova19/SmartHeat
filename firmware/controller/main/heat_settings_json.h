#pragma once

#include <cstddef>

struct HeatSettingsUpdate;

// Возвращает код ошибки либо nullptr и полностью заполняет настройки.
const char *parse_heat_settings(const char *body, std::size_t size, HeatSettingsUpdate &update);
