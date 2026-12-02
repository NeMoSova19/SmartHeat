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

const char *parse_heat_settings(const char *body, std::size_t size, HeatSettingsUpdate &update)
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
    const auto *mode = cJSON_GetObjectItemCaseSensitive(root.get(), "mode");
    const auto *maximum_on = cJSON_GetObjectItemCaseSensitive(root.get(), "maximum_on_s");
    const auto *freshness = cJSON_GetObjectItemCaseSensitive(root.get(), "freshness_s");
    const int count = cJSON_GetArraySize(root.get()) - (mode != nullptr) -
                      (maximum_on != nullptr) - (freshness != nullptr);
    if (!cJSON_IsObject(root.get()) || (count != 3 && count != 6)) {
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
    HeatSettingsUpdate parsed{};
    parsed.settings = {cJSON_IsTrue(enabled) != 0, setpoint->valueint, hysteresis->valueint};
    parsed.includes_timings = count == 6;
    if (mode) {
        if (!cJSON_IsString(mode)) {
            return "invalid_settings";
        }
        const std::string_view value(mode->valuestring);
        if (value == "relay_auto") {
            parsed.mode = HeatMode::relay_auto;
        } else if (value == "simulation") {
            parsed.mode = HeatMode::simulation;
        } else {
            return "invalid_settings";
        }
    }
    if (parsed.includes_timings) {
        const auto *startup = cJSON_GetObjectItemCaseSensitive(root.get(), "startup_delay_s");
        const auto *off = cJSON_GetObjectItemCaseSensitive(root.get(), "minimum_off_s");
        const auto *on = cJSON_GetObjectItemCaseSensitive(root.get(), "minimum_on_s");
        if (!bounded_integer(startup, 0, heat_delay_max_s) ||
            !bounded_integer(off, 0, heat_delay_max_s) ||
            !bounded_integer(on, 0, heat_delay_max_s)) {
            return "invalid_settings";
        }
        parsed.settings.timings = {startup->valueint, off->valueint, on->valueint};
    }
    if (maximum_on) {
        if (!bounded_integer(maximum_on, 0, heat_delay_max_s) ||
            (maximum_on->valueint && maximum_on->valueint < parsed.settings.timings.minimum_on_s)) {
            return "invalid_settings";
        }
        parsed.maximum_on_s = maximum_on->valueint;
    }
    if (freshness) {
        if (!bounded_integer(freshness, heat_freshness_min_s, heat_freshness_max_s)) {
            return "invalid_settings";
        }
        parsed.freshness_s = freshness->valueint;
    }
    update = parsed;
    return nullptr;
}
