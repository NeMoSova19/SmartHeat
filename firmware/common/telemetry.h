#ifndef SMARTHEAT_TELEMETRY_H
#define SMARTHEAT_TELEMETRY_H

#include <stdint.h>

// UUID 1b941de2-fcd2-4621-8a42-4b7a6e30fb13, порядок байтов BLE.
#define SH_SERVICE_UUID_LE \
    0x13, 0xfb, 0x30, 0x6e, 0x7a, 0x4b, 0x42, 0x8a, 0x21, 0x46, 0xd2, 0xfc, 0xe2, 0x1d, 0x94, 0x1b

enum {
    SH_UUID_BYTES = 16,
    SH_VERSION = 1,
    SH_VERSION_OFFSET = 0,
    SH_STATUS_OFFSET = 1,
    SH_SEQUENCE_OFFSET = 2,
    SH_TEMPERATURE_OFFSET = 4,
    SH_HUMIDITY_OFFSET = 6,
    SH_SAMPLE_BYTES = 8,
    SH_SAMPLE_OK = 0,
    SH_SAMPLE_SENSOR_ERROR = 1,
};

static inline void sh_write_u16(uint8_t *out, uint16_t value)
{
    out[0] = (uint8_t)value;
    out[1] = (uint8_t)(value >> 8);
}

static inline uint16_t sh_read_u16(const uint8_t *in)
{
    return (uint16_t)(in[0] | (in[1] << 8));
}

#endif
