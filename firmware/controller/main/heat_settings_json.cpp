#include <algorithm>
#include <cstring>
#include <memory>
#include <string_view>

#include "cJSON.h"
#include "heat_control.h"
#include "heat_settings_json.h"

namespace {
bool bounded_integer(const cJSON *item, int lower, int upper)
{
    return cJSON_IsNumber(item) && item->valuedouble >= lower && item->valuedouble <= upper &&
           item->valuedouble == item->valueint;
}
}

const char *parse_heat_settings(const char *body, std::size_t size, HeatSettings &settings)
{
    if (size == 0) {
        return "invalid_json";
    }
    // cJSON хранит имена как C-строки, поэтому исключаем встроенный NUL.
    const std::string_view input(body, size);
    if (std::memchr(body, '\0', size) || input.find("\\u0000") != std::string_view::npos) {
        return "invalid_json";
    }
    // Допустимое тело плоское. Ограничиваем рекурсию cJSON до разбора.
    if (std::count_if(input.begin(), input.end(), [](char ch) { return ch == '{' || ch == '['; }) > 4) {
        return "invalid_settings";
    }
    const char *end = nullptr;
    const std::unique_ptr<cJSON, decltype(&cJSON_Delete)> root(
        cJSON_ParseWithLengthOpts(body, size, &end, false), cJSON_Delete);
    if (!root) {
        return "invalid_json";
    }
    while (end < body + size && (*end == ' ' || *end == '\t' || *end == '\r' || *end == '\n')) {
        ++end;
    }
    if (end != body + size) {
        return "invalid_json";
    }
    if (!cJSON_IsObject(root.get()) || cJSON_GetArraySize(root.get()) != 3) {
        return "invalid_settings";
    }
    const auto *enabled = cJSON_GetObjectItemCaseSensitive(root.get(), "enabled");
    const auto *setpoint = cJSON_GetObjectItemCaseSensitive(root.get(), "setpoint_centi_c");
    const auto *hysteresis = cJSON_GetObjectItemCaseSensitive(root.get(), "hysteresis_centi_c");
    if (!cJSON_IsBool(enabled) ||
        !bounded_integer(setpoint, heat_setpoint_min_centi_c, heat_setpoint_max_centi_c) ||
        !bounded_integer(hysteresis, 0, heat_hysteresis_max_centi_c)) {
        return "invalid_settings";
    }
    settings = {cJSON_IsTrue(enabled) != 0, setpoint->valueint, hysteresis->valueint};
    return nullptr;
}
