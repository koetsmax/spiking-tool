<#
Gives a hold PC a display when no monitor is attached, using the open-source
Virtual Display Driver (https://github.com/VirtualDrivers/Virtual-Display-Driver).

The client now installs, enables and checks the driver itself at every start
(spiking_tool\virtual_display.py), so this script is only needed for -Status or for a PC
where that is switched off with virtual_display = false.

Screen matching grabs the desktop, and Windows only has a desktop to grab when a display
is active. Run from an administrator PowerShell:

    .\scripts\setup_virtual_display.ps1              # install the driver and the boot task
    .\scripts\setup_virtual_display.ps1 -SkipInstall # only (re)create the boot task
    .\scripts\setup_virtual_display.ps1 -Status      # show what Windows sees right now

The boot task re-enables the virtual display at every start, because the device can come up
disabled after a reboot. Two steps stay manual (see docs\hold-pc-setup.md): setting the
resolution and GPU in C:\VirtualDisplayDriver\vdd_settings.xml, and making the virtual
monitor the main display in Windows display settings.
#>
#Requires -RunAsAdministrator
param(
    [switch]$SkipInstall,
    [switch]$Status,
    [string]$TaskName = "SpikingToolVirtualDisplay"
)

$ErrorActionPreference = "Stop"
$fallbackInstanceId = "ROOT\VDD\0000"

function Get-VirtualDisplayDevice {
    Get-PnpDevice -PresentOnly:$false -ErrorAction SilentlyContinue |
        Where-Object { (($_.HardwareID -join " ") -match "MttVDD") -or $_.InstanceId -like "ROOT\VDD\*" -or $_.FriendlyName -like "*Virtual Display Driver*" } |
        Select-Object -First 1
}

function Show-Status {
    $device = Get-VirtualDisplayDevice
    if ($device) {
        Write-Output "Virtual display device: $($device.FriendlyName)  [$($device.InstanceId)]  status: $($device.Status)"
    } else {
        Write-Output "Virtual display device: not found"
    }
    Write-Output "Monitors Windows reports:"
    Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorBasicDisplayParams -ErrorAction SilentlyContinue |
        ForEach-Object { Write-Output "  $($_.InstanceName)  active: $($_.Active)" }
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Write-Output ("Boot task '{0}': {1}" -f $TaskName, $(if ($task) { $task.State } else { "not registered" }))
}

if ($Status) {
    Show-Status
    return
}

if (-not $SkipInstall) {
    Write-Output "Installing the Virtual Display Driver with winget..."
    winget install --id=VirtualDrivers.Virtual-Display-Driver -e --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "winget reported exit code $LASTEXITCODE. If the driver is already installed this is fine; otherwise install it by hand and re-run with -SkipInstall."
    }
    Start-Sleep -Seconds 5
}

$device = Get-VirtualDisplayDevice
$instanceId = if ($device) { $device.InstanceId } else { $fallbackInstanceId }
if (-not $device) {
    Write-Warning "The virtual display device was not found yet; the boot task will use $fallbackInstanceId. Run with -Status after a reboot to check."
}

$action = New-ScheduledTaskAction -Execute "pnputil.exe" -Argument "/enable-device `"$instanceId`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Force | Out-Null
Write-Output "Boot task '$TaskName' registered: enables $instanceId at every start."

Write-Output ""
Show-Status
Write-Output ""
Write-Output "Next, by hand:"
Write-Output "  1. In C:\VirtualDisplayDriver\vdd_settings.xml keep one monitor at 1920x1080 60 Hz and name this PC's real GPU."
Write-Output "  2. Windows Settings > System > Display: make the virtual monitor the main display."
Write-Output "  3. Reboot, then run this script with -Status. The client logs 'Display check passed' when capture works."
