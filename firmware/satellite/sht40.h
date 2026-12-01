#ifndef SMARTHEAT_SHT40_H
#define SMARTHEAT_SHT40_H

#include <stdbool.h>
#include <stdint.h>

void sht40_init(void);
bool sht40_start(void);
bool sht40_read(int16_t *temperature, uint16_t *humidity);

#endif
