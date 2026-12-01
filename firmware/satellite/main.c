#include "HAL.h"
#include "sht40.h"
#include "telemetry.h"

enum {
    START_BLE = 1 << 0,
    SAMPLE = 1 << 1,
    READ_SAMPLE = 1 << 2,
    STOP_ADV = 1 << 3,
    LED_ON = 1 << 4,
    LED_OFF = 1 << 5,
};

__attribute__((aligned(4))) uint32_t MEM_BUF[BLE_MEMHEAP_SIZE / 4];

static tmosTaskID satellite_task;
static uint16_t sequence;
static uint8_t packet[] = {
    2, GAP_ADTYPE_FLAGS, GAP_ADTYPE_FLAGS_GENERAL | GAP_ADTYPE_FLAGS_BREDR_NOT_SUPPORTED,
    1 + SH_UUID_BYTES + SH_SAMPLE_BYTES, GAP_ADTYPE_SERVICE_DATA_128BIT,
    // Поле Service Data с 128-битным UUID и восемью байтами измерения.
    SH_SERVICE_UUID_LE,
    SH_VERSION, 0, 0, 0, 0, 0, 0, 0,
};
_Static_assert(sizeof(packet) == 5 + SH_UUID_BYTES + SH_SAMPLE_BYTES && sizeof(packet) <= 31,
               "Legacy BLE advertising packet size");

static void advertising_enable(uint8_t enable)
{
    GAPRole_SetParameter(GAPROLE_ADVERT_ENABLED, sizeof(enable), &enable);
}

static void publish(bool ok, int16_t temperature, uint16_t humidity)
{
    uint8_t *sample = packet + 5 + SH_UUID_BYTES;
    sample[SH_STATUS_OFFSET] = ok ? SH_SAMPLE_OK : SH_SAMPLE_SENSOR_ERROR;
    sh_write_u16(sample + SH_SEQUENCE_OFFSET, ++sequence);
    sh_write_u16(sample + SH_TEMPERATURE_OFFSET, (uint16_t)temperature);
    sh_write_u16(sample + SH_HUMIDITY_OFFSET, humidity);
    if (GAPRole_SetParameter(GAPROLE_ADVERT_DATA, sizeof(packet), packet) == SUCCESS) {
        advertising_enable(TRUE);
        tmos_start_task(satellite_task, STOP_ADV, MS1_TO_SYSTEM_TIME(1200));
    }
}

static void on_role_state(gapRole_States_t state)
{
    if ((state & GAPROLE_STATE_ADV_MASK) == GAPROLE_STARTED) {
        tmos_set_event(satellite_task, SAMPLE);
        tmos_start_reload_task(satellite_task, SAMPLE, MS1_TO_SYSTEM_TIME(30000));
    }
}

static gapRolesBroadcasterCBs_t callbacks = {
    .pfnStateChange = on_role_state,
};

static tmosEvents process_event(tmosTaskID task, tmosEvents events)
{
    if (events & SYS_EVENT_MSG) {
        uint8_t *message = tmos_msg_receive(task);
        if (message) {
            tmos_msg_deallocate(message);
        }
        return events ^ SYS_EVENT_MSG;
    }
    if (events & START_BLE) {
        GAPRole_BroadcasterStartDevice(&callbacks);
        return events ^ START_BLE;
    }
    if (events & STOP_ADV) {
        advertising_enable(FALSE);
        return events ^ STOP_ADV;
    }
    if (events & SAMPLE) {
        if (sht40_start()) {
            tmos_start_task(task, READ_SAMPLE, MS1_TO_SYSTEM_TIME(10));
        } else {
            publish(false, 0, 0);
        }
        return events ^ SAMPLE;
    }
    if (events & READ_SAMPLE) {
        int16_t temperature = 0;
        uint16_t humidity = 0;
        const bool ok = sht40_read(&temperature, &humidity);
        publish(ok, temperature, humidity);
        return events ^ READ_SAMPLE;
    }
    if (events & LED_ON) {
        GPIOA_ResetBits(GPIO_Pin_8);
        tmos_start_task(task, LED_OFF, MS1_TO_SYSTEM_TIME(80));
        return events ^ LED_ON;
    }
    if (events & LED_OFF) {
        GPIOA_SetBits(GPIO_Pin_8);
        return events ^ LED_OFF;
    }
    return 0;
}

__HIGH_CODE __attribute__((noinline)) static void run_scheduler(void)
{
    for (;;) {
        TMOS_SystemProcess();
    }
}

static void log_node_id(void)
{
    static const char hex[] = "0123456789ABCDEF";
    uint8_t address[6];
    if (GetMACAddress(address) != 0) {
        return;
    }
    uint8_t line[] = "node_id=00:00:00:00:00:00\r\n";
    for (unsigned i = 0; i < sizeof(address); ++i) {
        const uint8_t byte = address[sizeof(address) - 1 - i];
        line[8 + 3 * i] = hex[byte >> 4];
        line[9 + 3 * i] = hex[byte & 0x0f];
    }
    UART0_SendString(line, sizeof(line) - 1);
    while ((R8_UART0_LSR & RB_LSR_TX_ALL_EMP) == 0) {
    }
}

int main(void)
{
    SetSysClock(CLK_SOURCE_PLL_60MHz);
    // Активный низкий уровень у синего светодиода платы.
    GPIOA_SetBits(GPIO_Pin_8);
    GPIOA_ModeCfg(GPIO_Pin_8, GPIO_ModeOut_PP_5mA);
    GPIOB_SetBits(GPIO_Pin_7);
    GPIOB_ModeCfg(GPIO_Pin_7, GPIO_ModeOut_PP_5mA);
    UART0_DefInit();
    log_node_id();
    sht40_init();

    CH59x_BLEInit();
    HAL_Init();
    GAPRole_BroadcasterInit();
    satellite_task = TMOS_ProcessEventRegister(process_event);
    uint8_t event_type = GAP_ADTYPE_ADV_NONCONN_IND;
    advertising_enable(FALSE);
    GAPRole_SetParameter(GAPROLE_ADV_EVENT_TYPE, sizeof(event_type), &event_type);
    GAP_SetParamValue(TGAP_DISC_ADV_INT_MIN, 160);
    GAP_SetParamValue(TGAP_DISC_ADV_INT_MAX, 160);
    tmos_set_event(satellite_task, START_BLE);
    tmos_start_reload_task(satellite_task, LED_ON, MS1_TO_SYSTEM_TIME(5000));
    run_scheduler();
}
