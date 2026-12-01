#include "CH59x_common.h"
#include "sht40.h"

static uint8_t address;

void sht40_init(void)
{
    GPIOB_ModeCfg(GPIO_Pin_14 | GPIO_Pin_15, GPIO_ModeIN_PU);
    I2C_Init(I2C_Mode_I2C, 100000, I2C_DutyCycle_2, I2C_Ack_Enable, I2C_AckAddr_7bit, 0);
}

static bool wait_status(uint16_t flag)
{
    for (unsigned attempt = 0; attempt < 100; ++attempt) {
        const uint16_t status = R16_I2C_STAR1;
        if (status & (RB_I2C_AF | RB_I2C_BERR | RB_I2C_ARLO | RB_I2C_OVR)) {
            return false;
        }
        if (status & flag) {
            return true;
        }
        DelayUs(10);
    }
    return false;
}

static bool select_sensor(uint8_t sensor_address, uint8_t direction)
{
    for (unsigned attempt = 0; I2C_GetFlagStatus(I2C_FLAG_BUSY) != RESET; ++attempt) {
        if (attempt == 100) {
            return false;
        }
        DelayUs(10);
    }
    I2C_GenerateSTART(ENABLE);
    if (!wait_status(RB_I2C_SB)) {
        return false;
    }
    I2C_Send7bitAddress(sensor_address << 1, direction);
    if (!wait_status(RB_I2C_ADDR)) {
        return false;
    }
    (void)R16_I2C_STAR2;
    return true;
}

static void recover_bus(void)
{
    I2C_GenerateSTOP(ENABLE);
    DelayUs(30);
    I2C_SoftwareResetCmd(ENABLE);
    I2C_SoftwareResetCmd(DISABLE);
    sht40_init();
}

bool sht40_start(void)
{
    for (uint8_t candidate = 0x44; candidate <= 0x46; ++candidate) {
        if (select_sensor(candidate, I2C_Direction_Transmitter)) {
            I2C_SendData(0xfd);
            if (wait_status(RB_I2C_BTF)) {
                I2C_GenerateSTOP(ENABLE);
                address = candidate;
                return true;
            }
        }
        recover_bus();
    }
    return false;
}

static bool read_words(uint8_t data[6])
{
    if (!select_sensor(address, I2C_Direction_Receiver)) {
        return false;
    }
    for (unsigned i = 0; i < 3; ++i) {
        if (!wait_status(RB_I2C_RxNE)) {
            return false;
        }
        data[i] = I2C_ReceiveData();
    }

    // BTF удерживает SCL, пока два байта находятся в буфере приёмника.
    // Снимаем ACK перед чтением третьего с конца байта, чтобы завершить пакет NACK.
    if (!wait_status(RB_I2C_BTF)) {
        return false;
    }
    I2C_AcknowledgeConfig(DISABLE);
    data[3] = I2C_ReceiveData();
    if (!wait_status(RB_I2C_BTF)) {
        return false;
    }
    I2C_GenerateSTOP(ENABLE);
    data[4] = I2C_ReceiveData();
    data[5] = I2C_ReceiveData();
    I2C_AcknowledgeConfig(ENABLE);
    return true;
}

static bool valid_crc(const uint8_t word[3])
{
    uint8_t crc = 0xff;
    for (unsigned i = 0; i < 2; ++i) {
        crc ^= word[i];
        for (unsigned bit = 0; bit < 8; ++bit) {
            crc = (uint8_t)((crc << 1) ^ ((crc & 0x80) ? 0x31 : 0));
        }
    }
    return crc == word[2];
}

bool sht40_read(int16_t *temperature, uint16_t *humidity)
{
    uint8_t data[6];
    if (!read_words(data)) {
        recover_bus();
        return false;
    }
    if (!valid_crc(data) || !valid_crc(data + 3)) {
        return false;
    }

    const int32_t raw_temperature = (data[0] << 8) | data[1];
    const int32_t raw_humidity = (data[3] << 8) | data[4];
    const int32_t rh = -600 + (12500 * raw_humidity + 32767) / 65535;
    *temperature = (int16_t)(-4500 + (17500 * raw_temperature + 32767) / 65535);
    *humidity = (uint16_t)(rh < 0 ? 0 : rh > 10000 ? 10000 : rh);
    return true;
}
