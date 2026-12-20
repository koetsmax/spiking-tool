<#
Windows settings for an unattended hold PC. Run once from an administrator PowerShell.

  - never sleep, hibernate or switch the display off (a sleeping PC drops its hold)
  - hibernate off, which also turns off Fast Startup (a PC shut down with Fast Startup
    often does not answer Wake-on-LAN)
  - no screensaver and no lock when the display would have gone idle
  - Wake on Magic Packet on the wired network adapters

It prints the MAC addresses at the end. Wake-on-LAN must also be switched on in the BIOS,
and Windows has to sign in automatically (see docs\hold-pc-setup.md); the client looks after both
where it can (HP BIOS, and automatic sign-in from windows_password in config.toml).
#>
#Requires -RunAsAdministrator
$ErrorActionPreference = "Stop"

Write-Output "Power: never sleep, hibernate or turn the display off..."
foreach ($setting in "standby-timeout-ac", "standby-timeout-dc", "hibernate-timeout-ac", "hibernate-timeout-dc", "monitor-timeout-ac", "monitor-timeout-dc") {
    powercfg /change $setting 0
}
powercfg /hibernate off

Write-Output "Screensaver and idle lock off for this user..."
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name ScreenSaveActive -Value "0"
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name ScreenSaverIsSecure -Value "0"

Write-Output "Wake on Magic Packet on wired adapters..."
$adapters = Get-NetAdapter -Physical | Where-Object { $_.MediaType -eq "802.3" }
if (-not $adapters) {
    Write-Warning "No wired network adapter found. Wake-on-LAN needs wired Ethernet."
}
foreach ($adapter in $adapters) {
    try {
        Set-NetAdapterPowerManagement -Name $adapter.Name -WakeOnMagicPacket Enabled
        Write-Output "  $($adapter.Name): enabled, MAC $($adapter.MacAddress)"
    } catch {
        Write-Warning "  $($adapter.Name): could not enable Wake on Magic Packet ($($_.Exception.Message)). Check the adapter's Power Management tab in Device Manager."
    }
}

Write-Output ""
Write-Output "Done. Wake-on-LAN in the BIOS and automatic sign-in are handled by the client; see docs\hold-pc-setup.md."
