#include "CH59x_common.h"

extern "C" void send_heartbeat()
{
    static uint8_t message[] = "CH592F alive\r\n";
    UART0_SendString(message, sizeof(message) - 1);
}
