<#
Starts the spiking tool client automatically when this Windows user logs on.

The client needs administrator rights (WinDivert), so a shortcut in the Startup folder would
stop at a UAC prompt. A scheduled task that runs "with highest privileges" does not.
Run this once, from an administrator PowerShell, logged in as the user that plays the game:

    .\scripts\install_startup.ps1                       # uses client.exe next to the scripts folder
    .\scripts\install_startup.ps1 -ClientPath C:\SpikingTool\client.exe
    .\scripts\install_startup.ps1 -Remove

The client's working folder is the folder of the program, where config.toml and img\ live.
Automatic Windows sign-in is a separate step (see docs\hold-pc-setup.md).
#>
#Requires -RunAsAdministrator
param(
    [string]$ClientPath = (Join-Path $PSScriptRoot "..\client.exe"),
    [int]$DelaySeconds = 30,
    [string]$TaskName = "SpikingToolClient",
    [switch]$Remove
)

$ErrorActionPreference = "Stop"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Removed scheduled task '$TaskName'."
    return
}

if (-not (Test-Path $ClientPath)) {
    throw "Client not found at '$ClientPath'. Pass -ClientPath with the full path to client.exe (or run_client_admin.bat)."
}
$ClientPath = (Resolve-Path $ClientPath).Path
$workingFolder = Split-Path $ClientPath -Parent
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

if ($ClientPath.ToLower().EndsWith(".bat") -or $ClientPath.ToLower().EndsWith(".cmd")) {
    $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$ClientPath`"" -WorkingDirectory $workingFolder
} else {
    $action = New-ScheduledTaskAction -Execute $ClientPath -WorkingDirectory $workingFolder
}

# A short delay gives the network and the desktop time to come up after sign-in.
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$trigger.Delay = "PT$($DelaySeconds)S"

$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

Write-Output "Scheduled task '$TaskName' registered for $user."
Write-Output "  Program:        $ClientPath"
Write-Output "  Working folder: $workingFolder"
Write-Output "  Starts $DelaySeconds seconds after log on, with administrator rights."
Write-Output "Test it now with:  Start-ScheduledTask -TaskName $TaskName"
