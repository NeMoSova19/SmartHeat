# 11 — Среда разработки прошивок на Windows

Откройте папку проекта в VS Code через короткий путь, который указывает на
тот же репозиторий. ESP-IDF 5.5.4 на этой машине завершился с ошибкой Kconfig
при сборке из пути с кириллицей.

```powershell
code "$env:LOCALAPPDATA\SmartHeat\workspace"
```

В VS Code установлены C/C++ и ESP-IDF. Задачи сборки, прошивки и монитора
доступны через **Tasks: Run Task**. IntelliSense использует базы команд
компиляции, созданные при сборке. Команды ниже запускаются из корня проекта
в PowerShell 7.

| Проект | Исходники | Инструменты | Папка сборки в `%LOCALAPPDATA%\SmartHeat` |
|---|---|---|---|
| ESP32-S3-N16R8 MINI | [firmware/controller](../firmware/controller) | ESP-IDF 5.5.4, Xtensa GCC, OpenOCD Espressif и GDB из `C:\Espressif` | `esp-build` |
| WeAct CH592F | [firmware/satellite](../firmware/satellite) | WCH SDK, RISC-V GCC 8.2.0 и GDB/OpenOCD из MounRiver Studio Community 1.80. WCHISPTool 3.5 для USB | `satellite-build` |

SDK спутника установлен в `%LOCALAPPDATA%\SmartHeat\ch592-sdk` на коммите
`d839fa17492cc62d29eef2d2b7e44a6725a23e32`. Архивы поставщиков и результаты
сборок хранятся локально за пределами Git.
[SDK WCH](https://github.com/openwch/ch592/tree/d839fa17492cc62d29eef2d2b7e44a6725a23e32),
[MounRiver Studio](https://www.mounriver.com/download),
[WCHISPTool](https://www.wch-ic.com/downloads/WCHISPTool_Setup_exe.html).

## Первый запуск ESP32-S3

1. Подключите плату кабелем передачи данных к разъёму, который выводит встроенный
   USB Serial/JTAG. На проверенном экземпляре Windows показала `COM6` и
   USB-устройство Espressif `303A:1001`. Подключите только USB.
2. Если загрузчик не отвечает, зажмите BOOT, кратко нажмите RST/EN, отпустите BOOT
   и проверьте номер COM-порта повторно.
3. Соберите и прошейте проект, затем откройте монитор. Подставьте текущий номер
   COM-порта. Если после первой записи счётчик не появился, перезапустите плату
   кнопкой RST/EN с отпущенной BOOT либо переподключите USB.

```powershell
.\tools\firmware.ps1 controller build
.\tools\firmware.ps1 controller flash -Port COM6
.\tools\firmware.ps1 controller monitor -Port COM6
```

Прошивка выводит модель, размер flash и счётчик `Controller alive` раз в секунду.
Первичная проверка от 30 ноября 2026 года прошла на ESP32-S3 ревизии v0.2.
Esptool определил flash 16 МБ и встроенную PSRAM 8 МБ. Чтение и запись PSRAM
предстоит проверить отдельно. Запись загрузчика, таблицы разделов и приложения
подтверждена контрольными суммами, счётчик прочитан на COM6. GDB остановился
в `app_main` на аппаратной точке останова и прочитал переменную `tick`.
Полный образ исходной flash сохранён в
`%LOCALAPPDATA%\SmartHeat\esp32s3-original-16mb.bin`.

Для отладки запустите OpenOCD в одном терминале, затем GDB во втором.
Дождитесь запуска сервера GDB на `localhost:3333`. В GDB установите аппаратную
точку останова в цикле `app_main`. Команда `list app_main` покажет исходник,
а `thbreak main.cpp:<номер строки>` поставит временную точку. Продолжите
выполнение командой `continue`.

```powershell
.\tools\firmware.ps1 controller openocd
# Во втором терминале
.\tools\firmware.ps1 controller gdb
```

[Espressif: встроенный USB JTAG на ESP32-S3](https://docs.espressif.com/projects/esp-idf/en/latest/esp32s3/api-guides/jtag-debugging/configure-builtin-jtag.html).

## Первый запуск CH592F

1. Соберите проект. Он создаёт `smartheat_satellite.hex` и ELF с символами.
2. Подключите одну WeAct по USB с зажатой BOOT, затем отпустите кнопку.
   Питание на этом шаге подаётся по USB. Отсоедините батарейку, если она уже установлена.
3. Откройте WCHISPTool через команду ниже, выберите семейство CH59x и
   обнаруженную CH592F. Укажите путь к HEX из вывода команды и запишите образ.
4. После перезапуска проверьте, что синий светодиод на PA8 переключается
   раз в секунду. С отдельным USB-UART адаптером с логикой 3,3 В можно прочитать
   `CH592F alive` на 115200 бод. Подключите TX платы PB7 к RX адаптера
   и соедините земли. Питание платы оставьте на USB.

```powershell
.\tools\firmware.ps1 satellite build
.\tools\firmware.ps1 satellite flash
.\tools\firmware.ps1 satellite monitor -Port COM7
```

Для аппаратной отладки нужен WCH-LinkE в режиме RISC-V и подключение линии
отладки к PB14, общей земли и питания по схеме конкретных плат. После
подключения программатора запустите `satellite openocd` и `satellite gdb`
в двух терминалах. Драйвер USB ISP CH37x установлен. Пакет отдельного драйвера
для WCH-LinkE есть в `C:\MounRiver\MRS_Community\LinkDrv\WCHLink`. Windows
отклонила его добавление без прав администратора.
На ПК проверены сборка и чтение символов ELF через GDB. Проверка USB-записи
и аппаратной отладки ждёт подключения спутника и WCH-LinkE соответственно.
[WeAct: USB ISP и схема платы](https://github.com/WeActStudio/WeActStudio.WCH-BLE-Core),
[WCH: WCH-Link](https://www.wch-ic.com/products/WCH-Link.html).
