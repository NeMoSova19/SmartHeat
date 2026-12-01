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
| WeAct CH592F | [firmware/satellite](../firmware/satellite) | WCH SDK, RISC-V GCC 8.2.0 и GDB/OpenOCD из MounRiver Studio Community 1.80. `wchisp` nightly и драйвер CH37x для USB ISP | `satellite-build` |

SDK спутника установлен в `%LOCALAPPDATA%\SmartHeat\ch592-sdk` на коммите
`d839fa17492cc62d29eef2d2b7e44a6725a23e32`. Архивы поставщиков и результаты
сборок хранятся локально за пределами Git.
[SDK WCH](https://github.com/openwch/ch592/tree/d839fa17492cc62d29eef2d2b7e44a6725a23e32),
[MounRiver Studio](https://www.mounriver.com/download),
[WCHISPTool с драйвером CH37x](https://www.wch-ic.com/downloads/WCHISPTool_Setup_exe.html).

<a id="ble-bench"></a>

## Стенд с двумя спутниками

Скрипт сборки главного читает `%LOCALAPPDATA%\SmartHeat\controller.local.json`.
В локальном JSON используются ключи `wifi_ssid`, `wifi_password` и `satellite_ids`.
Без настроек сети главная прошивка запускает только BLE-сканирование.
Для сети используется 2,4 ГГц. На успешное подключение указывает строка
`Connected, IP` в мониторе главного. Пароль входит в локальный образ главного,
поэтому образ с домашними настройками хранится вместе с локальными сборками.

1. После записи прошивок откройте [монитор главного](#controller-usb).
   Включите спутники по одному и запишите соответствие между `discovered node_id=…`
   и датчиком. С пустым списком монитору доступны показания обеих плат.
2. Чтобы закрепить привязку, внесите оба ID в массив `satellite_ids`,
   пересоберите и запишите прошивку главного. В мониторе эти платы будут
   отмечены как `paired`. Передавать каждому спутнику свои настройки не требуется.
3. Проверьте по монитору температуру и влажность от каждой платы раз в 30 секунд,
   работу после перезапуска, ошибки при отключении датчика и приём на фоне Wi‑Fi.
   Автономность проверяется отдельно по току собранного узла.

2 декабря 2026 года контроллер принял по BLE измерения температуры и влажности
от обоих спутников при активном Wi‑Fi. В отдельной проверке комнатного
спутника интервал между двумя последовательными измерениями составил 30,22 с,
при работе двух спутников интервал для выносного SHT40 составил 30,04 с.
Интервалы определены по отметкам времени в журнале контроллера.
После записи двух ID в локальную конфигурацию контроллер подключился к Wi‑Fi
и принял измерения от обеих плат со статусом `paired`.

[Формат сообщения и правила регистрации](03-communication.md#bench-ble).

<a id="controller-usb"></a>

## Первый запуск ESP32-S3

1. Подключите плату кабелем передачи данных к разъёму, который выводит встроенный
   USB Serial/JTAG. На проверенном экземпляре Windows показала `COM6` и
   USB-устройство Espressif `303A:1001`. Подключите только USB.
2. Если загрузчик не отвечает, зажмите BOOT, кратко нажмите RST/EN, отпустите BOOT
   и проверьте номер COM-порта повторно.
3. Соберите и прошейте проект, затем откройте монитор. Подставьте текущий номер
   COM-порта. Если после первой записи вывод не появился, перезапустите плату
   кнопкой RST/EN с отпущенной BOOT либо переподключите USB.

```powershell
.\tools\firmware.ps1 controller build
.\tools\firmware.ps1 controller flash -Port COM6
.\tools\firmware.ps1 controller monitor -Port COM6
```

Прошивка выводит модель и размер flash, затем сообщения Wi‑Fi и BLE.
Первичная проверка с тестовой прошивкой от 30 ноября 2026 года прошла на ESP32-S3 ревизии v0.2.
Esptool определил flash 16 МБ и встроенную PSRAM 8 МБ. Чтение и запись PSRAM
предстоит проверить отдельно. Запись загрузчика, таблицы разделов и приложения
подтверждена контрольными суммами, счётчик прочитан на COM6. GDB остановился
в `app_main` на аппаратной точке останова и прочитал переменную `tick`.
Полный образ исходной flash сохранён в
`%LOCALAPPDATA%\SmartHeat\esp32s3-original-16mb.bin`.

2 декабря 2026 года на стендовой прошивке подтвердились запуск BLE-сканирования
и получение IP-адреса по Wi‑Fi. При проверке сброс через RTS вернул плату
в USB-загрузчик. Команда OpenOCD `reset run` через встроенный USB JTAG
запустила приложение, вывод прочитан на `COM6`.
Вход в USB-загрузчик проверен без нажатия кнопок. В консоли с активным
ESP-IDF команда ниже переводит плату в BOOT через USB Serial/JTAG, считывает
идентификатор flash и оставляет плату в загрузчике.

```powershell
python -m esptool --chip esp32s3 --port COM6 --before usb_reset --after no_reset --no-stub flash_id
```

Для отладки запустите OpenOCD в одном терминале, затем GDB во втором.
Дождитесь запуска сервера GDB на `localhost:3333`. В GDB установите аппаратную
точку останова в `app_main`. Команда `list app_main` покажет исходник,
а `thbreak main.cpp:<номер строки>` поставит временную точку. Продолжите
выполнение командой `continue`.

```powershell
.\tools\firmware.ps1 controller openocd
# Во втором терминале
.\tools\firmware.ps1 controller gdb
```

[Espressif: встроенный USB JTAG на ESP32-S3](https://docs.espressif.com/projects/esp-idf/en/latest/esp32s3/api-guides/jtag-debugging/configure-builtin-jtag.html).

<a id="ch592f-usb-isp"></a>

## Первый запуск CH592F

1. Соберите проект. Он создаёт `smartheat_satellite.hex` и ELF с символами.
2. Подключите одну WeAct по USB с зажатой BOOT, затем отпустите кнопку.
   Питание на этом шаге подаётся по USB. Отсоедините батарейку, если она уже установлена.
3. Запустите `satellite flash` из PowerShell или задачу **CH592F · Flash**
   в VS Code. Команда проверяет модель, записывает образ, сверяет его с flash
   и перезапускает плату. Успешная сверка отображается как `Verify OK`.
4. После запуска стендовой прошивки синий светодиод вспыхивает на 80 мс
   каждые 5 секунд. Для проверки связи откройте монитор главного и дождитесь
   первых показаний.
   При необходимости заводской `node_id` также выводится при старте спутника
   на UART0, 115200 бод. Подключите TX платы PB7 к RX адаптера с логикой 3,3 В
   и соедините земли. Питание платы оставьте на USB.

```powershell
.\tools\firmware.ps1 satellite build
.\tools\firmware.ps1 satellite flash
.\tools\firmware.ps1 satellite monitor -Port COM7
```

Для переноса среды на другой ПК установите WCHISPTool 3.5 с драйвером USB ISP
в `C:\WCH\WCHISPTool` и распакуйте `wchisp-win-x64.zip` из nightly-релиза
в `%LOCALAPPDATA%\SmartHeat\wchisp`. Скрипт использует
`wchisp\wchisp-win-x64\wchisp.exe` и `CH375DLL64.dll` из каталога WCHISPTool.
Проверена сборка nightly от 15 ноября 2026 года на коммите `f51b1ce729d1`.
[Выпуск wchisp nightly](https://github.com/ch32-rs/wchisp/releases/tag/nightly).

30 ноября 2026 года Windows обнаружила одну WeAct CH592F в режиме USB ISP
как `4348:55E0`. `wchisp` определил `CH592[0x9222]` с загрузчиком 2.30.
На тестовой прошивке проверены запись, сверка и перезапуск через `satellite flash`. После
перезапуска владелец подтвердил мигание синего светодиода.

Для аппаратной отладки нужен WCH-LinkE в режиме RISC-V и подключение линии
отладки к PB14, общей земли и питания по схеме конкретных плат. После
подключения программатора запустите `satellite openocd` и `satellite gdb`
в двух терминалах. Драйвер USB ISP CH37x установлен. Пакет отдельного драйвера
для WCH-LinkE есть в `C:\MounRiver\MRS_Community\LinkDrv\WCHLink`. Windows
отклонила его добавление без прав администратора.
На ПК проверены сборка и чтение символов ELF через GDB. Для проверки
UART и аппаратной отладки нужны адаптер и WCH-LinkE соответственно.
[WeAct: USB ISP и схема платы](https://github.com/WeActStudio/WeActStudio.WCH-BLE-Core),
[WCH: WCH-Link](https://www.wch-ic.com/products/WCH-Link.html).
