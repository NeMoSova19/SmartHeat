#include <cstdio>
#include <cstring>
#include <string_view>

#include "heat_control.h"
#include "heat_settings_json.h"

int main()
{
    constexpr std::string_view valid = R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30})";
    HeatSettingsUpdate update{};
    const auto &settings = update.settings;
    if (parse_heat_settings(valid.data(), valid.size(), update) || !settings.enabled || update.includes_timings ||
        update.mode || update.maximum_on_s || update.freshness_s ||
        settings.setpoint_centi_c != 2350 || settings.hysteresis_centi_c != 30) {
        std::fputs("Valid settings did not round-trip\n", stderr);
        return 1;
    }
    constexpr std::string_view simulation =
        R"({"setpoint_centi_c":2350,"hysteresis_centi_c":30,"enabled":true,"mode":"simulation"})";
    if (parse_heat_settings(simulation.data(), simulation.size(), update) || update.mode != HeatMode::simulation ||
        update.allows_mode(HeatMode::relay_auto) || !update.allows_mode(HeatMode::simulation)) {
        std::fputs("An enabled request must not change the active mode\n", stderr);
        return 1;
    }
    constexpr std::string_view boundary =
        R"({"hysteresis_centi_c":100,"setpoint_centi_c":1500,"enabled":false,)"
        R"("startup_delay_s":42,"minimum_off_s":3600,"minimum_on_s":0,)"
        R"("maximum_on_s":3600,"freshness_s":600,"mode":"relay_auto"}   )";
    if (parse_heat_settings(boundary.data(), boundary.size(), update) || settings.enabled || !update.includes_timings ||
        update.mode != HeatMode::relay_auto || !update.allows_mode(HeatMode::simulation) ||
        update.maximum_on_s != 3600 || update.freshness_s != 600 ||
        settings.setpoint_centi_c != 1500 || settings.hysteresis_centi_c != 100 ||
        settings.timings.startup_delay_s != 42 || settings.timings.minimum_off_s != 3600 ||
        settings.timings.minimum_on_s != 0) {
        std::fputs("Boundary settings did not round-trip\n", stderr);
        return 1;
    }

    struct InvalidCase {
        std::string_view input;
        const char *error;
    };
    constexpr InvalidCase cases[] = {
        {"", "invalid_json"},
        {"{", "invalid_json"},
        {"{} extra", "invalid_json"},
        {R"({"enabled\u0000":true,"setpoint_centi_c":2350,"hysteresis_centi_c":0})", "invalid_json"},
        {std::string_view("{}\0{}", 5), "invalid_json"},
        {"[]", "invalid_settings"},
        {R"({"enabled":[[[[[true]]]]],"setpoint_centi_c":2350,"hysteresis_centi_c":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":0,"other":1})", "invalid_settings"},
        {R"({"enabled":false,"setpoint_centi_c":2350,"hysteresis_centi_c":0,"mode":"auto"})", "invalid_settings"},
        {R"({"enabled":false,"setpoint_centi_c":2350,"hysteresis_centi_c":0,"mode":1})", "invalid_settings"},
        {R"({"enabled":true,"enabled":false,"setpoint_centi_c":2350})", "invalid_settings"},
        {R"({"enabled":1,"setpoint_centi_c":2350,"hysteresis_centi_c":0})", "invalid_settings"},
        {R"({"Enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350.5,"hysteresis_centi_c":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":1499,"hysteresis_centi_c":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":3501,"hysteresis_centi_c":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":-1})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":101})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,"startup_delay_s":20})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,)"
         R"("startup_delay_s":0,"minimum_off_s":3601,"minimum_on_s":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,)"
         R"("startup_delay_s":-1,"minimum_off_s":0,"minimum_on_s":0})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,)"
         R"("startup_delay_s":0,"minimum_off_s":0,"minimum_on_s":0.5})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,"freshness_s":29})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,"freshness_s":601})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,"maximum_on_s":3601})", "invalid_settings"},
        {R"({"enabled":true,"setpoint_centi_c":2350,"hysteresis_centi_c":30,)"
         R"("startup_delay_s":0,"minimum_off_s":0,"minimum_on_s":120,"maximum_on_s":119})", "invalid_settings"},
    };
    for (const auto &test : cases) {
        const char *error = parse_heat_settings(test.input.data(), test.input.size(), update);
        if (!error || std::strcmp(error, test.error) || settings.enabled ||
            settings.setpoint_centi_c != 1500 || settings.hysteresis_centi_c != 100 ||
            !update.includes_timings || update.mode != HeatMode::relay_auto || settings.timings.startup_delay_s != 42 ||
            update.maximum_on_s != 3600 || update.freshness_s != 600) {
            std::fprintf(stderr, "Unexpected result for input '%.*s'\n",
                         static_cast<int>(test.input.size()), test.input.data());
            return 1;
        }
    }
}
