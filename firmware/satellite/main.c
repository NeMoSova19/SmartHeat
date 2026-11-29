#include "CH59x_common.h"

void send_heartbeat(void);

int main(void)
{
    SetSysClock(CLK_SOURCE_PLL_60MHz);

    // UART0 TX на PB7, выведен на контакт платы WeAct.
    GPIOB_SetBits(GPIO_Pin_7);
    GPIOB_ModeCfg(GPIO_Pin_7, GPIO_ModeOut_PP_5mA);
    UART0_DefInit();

    // Синий светодиод платы WeAct подключён к PA8.
    GPIOA_SetBits(GPIO_Pin_8);
    GPIOA_ModeCfg(GPIO_Pin_8, GPIO_ModeOut_PP_5mA);
    for (;;) {
        GPIOA_InverseBits(GPIO_Pin_8);
        send_heartbeat();
        DelayMs(1000);
    }
}
