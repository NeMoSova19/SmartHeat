param(
    [Parameter(Mandatory)]
    [ValidateSet('controller', 'satellite')]
    [string]$Board,

    [ValidateSet('build', 'configure', 'menuconfig', 'flash', 'monitor', 'openocd', 'gdb')]
    [string]$Action = 'build',

    [string]$Port,

    [switch]$RelayBench,
    [switch]$RelayAuto
)

$ErrorActionPreference = 'Stop'
if ($RelayBench -and $RelayAuto) { throw 'Choose one relay bench mode.' }
if ($Board -ne 'controller' -and ($RelayBench -or $RelayAuto)) {
    throw 'Relay modes are available for the controller only.'
}
$localRoot = Join-Path $env:LOCALAPPDATA 'SmartHeat'
$sourceRoot = Join-Path $localRoot 'workspace'
$repo = (Get-Item (Join-Path $PSScriptRoot '..')).FullName
New-Item -ItemType Directory -Path $localRoot -Force | Out-Null
if (!(Test-Path -LiteralPath $sourceRoot)) {
    New-Item -ItemType Junction -Path $sourceRoot -Target $repo | Out-Null
}
if ($repo -ne $sourceRoot -and (Get-Item -LiteralPath $sourceRoot).Target -ne $repo) {
    throw "The workspace junction does not point to $repo. Check $sourceRoot."
}

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Exe exited with code $LASTEXITCODE"
    }
}

$source = Join-Path $sourceRoot "firmware\$Board"
if ($Board -eq 'controller') {
    $buildName = if ($RelayBench) { 'esp-relay-bench-build' }
        elseif ($RelayAuto) { 'esp-relay-auto-build' }
        else { 'esp-build' }
    $relayBenchOption = if ($RelayBench) { 'ON' } else { 'OFF' }
    $relayAutoOption = if ($RelayAuto) { 'ON' } else { 'OFF' }
    $build = Join-Path $localRoot $buildName
    $idf = 'C:\Espressif\frameworks\esp-idf-v5.5.4'
    $env:IDF_TOOLS_PATH = 'C:\Espressif'

    if ($Action -in @('flash', 'monitor') -and $Port -notmatch '^COM[1-9][0-9]*$') {
        throw 'Specify the serial port with -Port COMn.'
    }

    . (Join-Path $idf 'export.ps1')
    $python = (Get-Command python).Source
    if ($Action -in @('build', 'configure', 'menuconfig', 'flash')) {
        # Отдельный sdkconfig применяет новые значения к прежним каталогам сборки.
        Invoke-Checked cmake @('-G', 'Ninja', '-S', $source, '-B', $build,
            '-DESP_PLATFORM=1', '-DPYTHON_DEPS_CHECKED=1', "-DPYTHON=$python",
            "-DSDKCONFIG=$build/sdkconfig.ota", "-DSMARTHEAT_RELAY_BENCH=$relayBenchOption",
            "-DSMARTHEAT_RELAY_AUTO=$relayAutoOption",
            "-DSMARTHEAT_LOCAL_CONFIG=$localRoot/controller.local.json",
            "-DSMARTHEAT_OTA_DIR=$localRoot/ota")
    }
    switch ($Action) {
        'build' {
            Invoke-Checked cmake @('--build', $build)
        }
        'menuconfig' {
            Invoke-Checked cmake @('--build', $build, '--target', 'menuconfig')
        }
        'flash' {
            $env:ESPPORT = $Port
            Invoke-Checked cmake @('--build', $build, '--target', 'flash')
        }
        'monitor' {
            Invoke-Checked $python @('-m', 'esp_idf_monitor', '--target', 'esp32s3',
                '--port', $Port, '--no-reset', '--toolchain-prefix', 'xtensa-esp32s3-elf-',
                (Join-Path $build 'smartheat_controller.elf'))
        }
        'openocd' {
            Invoke-Checked openocd @('-c', 'bindto 127.0.0.1', '-f', 'board/esp32s3-builtin.cfg')
        }
        'gdb' {
            Invoke-Checked xtensa-esp32s3-elf-gdb @((Join-Path $build 'smartheat_controller.elf'),
                '-ex', 'target remote localhost:3333')
        }
    }
    return
}

if ($Action -in @('configure', 'menuconfig')) {
    throw 'ESP-IDF configuration is available for the controller only.'
}
$build = Join-Path $localRoot 'satellite-build'
$env:SMARTHEAT_CH592_SDK = Join-Path $localRoot 'ch592-sdk'
$wchToolchain = 'C:\MounRiver\MRS_Community\toolchain'
$env:SMARTHEAT_WCH_GCC_BIN = Join-Path $wchToolchain 'RISC-V Embedded GCC\bin'
$wchOpenOcd = Join-Path $wchToolchain 'OpenOCD\bin'
$env:PATH = "C:\Espressif\tools\ninja\1.12.1;$env:PATH"
$cmake = 'C:\Espressif\tools\cmake\3.30.2\bin\cmake.exe'
switch ($Action) {
    'build' {
        Invoke-Checked $cmake @('-G', 'Ninja', '-S', $source, '-B', $build,
            "-DCMAKE_TOOLCHAIN_FILE=$source\ch592-toolchain.cmake", '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON')
        Invoke-Checked $cmake @('--build', $build)
    }
    'flash' {
        $hex = Join-Path $build 'smartheat_satellite.hex'
        if (!(Test-Path -LiteralPath $hex -PathType Leaf)) {
            throw 'Build the satellite firmware first.'
        }

        $wchIsp = Join-Path $localRoot 'wchisp\wchisp-win-x64\wchisp.exe'
        $wchDriverDir = 'C:\WCH\WCHISPTool'
        if (!(Test-Path -LiteralPath $wchIsp -PathType Leaf)) {
            throw "wchisp not found at $wchIsp. See docs/11-firmware-setup.md."
        }
        if (!(Test-Path -LiteralPath (Join-Path $wchDriverDir 'CH375DLL64.dll') -PathType Leaf)) {
            throw "CH375DLL64.dll not found in $wchDriverDir. See docs/11-firmware-setup.md."
        }

        $previousPath = $env:PATH
        try {
            $env:PATH = "$wchDriverDir;$previousPath"
            # Сначала проверяем модель, затем записываем с верификацией и перезапуском.
            Invoke-Checked $wchIsp @('--usb', '--retry', '5', 'info', '--chip', 'CH592')
            Invoke-Checked $wchIsp @('--usb', 'flash', $hex)
        } finally {
            $env:PATH = $previousPath
        }
    }
    'openocd' {
        Push-Location $wchOpenOcd
        try {
            Invoke-Checked (Join-Path $wchOpenOcd 'openocd.exe') @(
                '-c', 'bindto 127.0.0.1', '-f', 'wch-riscv.cfg')
        } finally {
            Pop-Location
        }
    }
    'gdb' {
        Invoke-Checked (Join-Path $env:SMARTHEAT_WCH_GCC_BIN 'riscv-none-embed-gdb.exe') @(
            (Join-Path $build 'smartheat_satellite.elf'), '-ex', 'target remote localhost:3333')
    }
    'monitor' {
        if ($Port -notmatch '^COM[1-9][0-9]*$') {
            throw 'Specify the USB-UART adapter port with -Port COMn.'
        }
        $python = 'C:\Espressif\python_env\idf5.5_py3.11_env\Scripts\python.exe'
        Invoke-Checked $python @('-m', 'serial.tools.miniterm', $Port, '115200')
    }
}
