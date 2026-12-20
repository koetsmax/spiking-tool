"""Gives a hold PC a screen when no monitor is attached, and checks that it is set up right.

Screen matching grabs the desktop, and Windows only has a desktop to grab when a display is
active. A hold PC has no monitor, so it gets one from the open-source Virtual Display Driver
(https://github.com/VirtualDrivers/Virtual-Display-Driver). The client looks after that
itself at every start, because it runs with administrator rights anyway:

  - the driver is missing: download it, check the download against a known checksum, trust
    its publisher certificate and install it (the same steps as the project's own
    silent-install script, which uses NefCon to create the device),
  - the device is switched off, which can happen after a restart: switch it on,
  - its settings file asks for no monitor, or has no 1920x1080 mode: correct the file and
    restart the device,
  - the virtual screen runs at another size: set it to 1920x1080,
  - another screen is the main display (a PC without a monitor still has a 1024x768 one
    from its graphics card): make the virtual screen the main display, because the game
    opens on the main display and that is also the one screen matching captures.

The screen itself can only be looked at while the desktop is on the PC. During a Remote
Desktop visit Windows shows the visitor's screen instead, so that part waits until the
desktop is back (``spiking_tool.console_session``).

What cannot be fixed is returned as ``problem`` and ends up in the controller's Holds tab.
The Windows work is a PowerShell script that answers in JSON plus a few display calls; the
decisions are plain Python and tested everywhere.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import shutil
import time
import zipfile
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MAX_PROBLEM_LENGTH = 200
TARGET_WIDTH = 1920
TARGET_HEIGHT = 1080
# How long Windows gets to show the new screen after the driver was installed or restarted.
SCREEN_WAIT_SECONDS = 15.0
DEVICE_DISABLED = 22  # CM_PROB_DISABLED


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    url: str
    sha256: str


# Pinned, and checked against these checksums after the download. 25.7.23 is the release the
# driver project's own silent-install script and its winget package install.
DRIVER = Package(
    name="driver",
    version="25.7.23",
    url="https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/25.7.23/VirtualDisplayDriver-x86.Driver.Only.zip",
    sha256="e24210692b442b39af763536330ce78b423f19342b7a7792c26de3944e418b3a",
)
NEFCON = Package(
    name="nefcon",
    version="1.14.0",
    url="https://github.com/nefarius/nefcon/releases/download/v1.14.0/nefcon_v1.14.0.zip",
    sha256="a15557da24a9efca203158de3b43b0eaf982db231f0194031f1ed428bc13e669",
)

# The action and the package folder come in through the environment, so nothing is pasted
# into the script.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$result = [ordered]@{ devices = @(); settings_path = ''; changes = @(); errors = @(); output = ''; reboot = $false }
function Get-Vdd {
    @(Get-PnpDevice -Class Display -ErrorAction SilentlyContinue | Where-Object {
        (($_.HardwareID -join ' ') -match 'MttVDD') -or ("$($_.FriendlyName)" -like '*Virtual Display Driver*')
    })
}
function Describe($device) {
    $code = 0
    try { $code = [int]$device.ConfigManagerErrorCode } catch { }
    [ordered]@{ instance_id = "$($device.InstanceId)"; name = "$($device.FriendlyName)"; status = "$($device.Status)"; code = $code; problem = "$($device.Problem)" }
}
try {
    $action = "$($env:SPIKING_TOOL_VDD_ACTION)"
    $folder = 'C:\VirtualDisplayDriver'
    try {
        $configured = (Get-ItemProperty -Path 'HKLM:\SOFTWARE\MikeTheTech\VirtualDisplayDriver' -Name VDDPATH -ErrorAction Stop).VDDPATH
        if ($configured) { $folder = "$configured".TrimEnd('\') }
    } catch { }
    $result.settings_path = "$folder\vdd_settings.xml"

    $devices = Get-Vdd
    if ($action -eq 'install' -and $devices.Count -eq 0) {
        $package = "$($env:SPIKING_TOOL_VDD_FOLDER)"
        $inf = Get-ChildItem -LiteralPath (Join-Path $package 'driver') -Recurse -Filter 'MttVDD.inf' | Select-Object -First 1
        $nefcon = Join-Path $package 'nefcon\x64\nefconc.exe'
        if (-not $inf) { throw 'MttVDD.inf is not in the downloaded driver package' }
        if (-not (Test-Path -LiteralPath $nefcon)) { throw 'nefconc.exe is not in the downloaded NefCon package' }

        # Trust the driver's publisher, otherwise Windows asks "install this device software?".
        $cat = Get-ChildItem -LiteralPath $inf.DirectoryName -Filter '*.cat' | Select-Object -First 1
        $signer = $null
        if ($cat) { $signer = (Get-AuthenticodeSignature -LiteralPath $cat.FullName).SignerCertificate }
        if ($signer) {
            $store = New-Object System.Security.Cryptography.X509Certificates.X509Store('TrustedPublisher', 'LocalMachine')
            $store.Open('ReadWrite')
            $store.Add($signer)
            $store.Close()
        } else {
            $result.errors += 'the publisher certificate of the driver could not be read, so Windows may ask before installing it'
        }

        # The driver reads its settings from this folder; it has to exist before the install.
        if (-not (Test-Path -LiteralPath $result.settings_path)) {
            New-Item -ItemType Directory -Force -Path $folder | Out-Null
            $defaults = Join-Path $inf.DirectoryName 'vdd_settings.xml'
            if (Test-Path -LiteralPath $defaults) { Copy-Item -LiteralPath $defaults -Destination $result.settings_path }
        }

        Push-Location $package
        try {
            $ErrorActionPreference = 'Continue'
            $output = (& $nefcon install $inf.FullName 'Root\MttVDD' 2>&1 | Out-String)
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = 'Stop'
            Pop-Location
        }
        $output = "exit code $code " + (($output -split '\s+') -join ' ')
        $result.output = $output.Substring(0, [Math]::Min(600, $output.Length)).Trim()
        if ($code -eq 3010) { $result.reboot = $true }
        if ($code -ne 0 -and $code -ne 3010) {
            $result.errors += "NefCon could not install the driver (exit code $code)"
        } else {
            $result.changes += 'installed'
        }
        Start-Sleep -Seconds 6
    } elseif ($action -eq 'enable') {
        foreach ($device in $devices) { Enable-PnpDevice -InstanceId $device.InstanceId -Confirm:$false }
        $result.changes += 'enabled'
        Start-Sleep -Seconds 4
    } elseif ($action -eq 'restart') {
        foreach ($device in $devices) {
            try { Disable-PnpDevice -InstanceId $device.InstanceId -Confirm:$false } catch { }
            Start-Sleep -Seconds 2
            Enable-PnpDevice -InstanceId $device.InstanceId -Confirm:$false
        }
        $result.changes += 'restarted'
        Start-Sleep -Seconds 4
    }
    $result.devices = @(Get-Vdd | ForEach-Object { Describe $_ })
} catch {
    $result.errors += "$($_.Exception.Message)"
}
$result | ConvertTo-Json -Depth 5 -Compress
"""


# --------------------------------------------------------------------- the screen


@dataclass(frozen=True)
class Screen:
    """One display Windows is using right now."""

    device: str  # \\.\DISPLAY1
    adapter: str
    monitor: str = ""
    monitor_id: str = ""
    primary: bool = False
    width: int = 0
    height: int = 0

    @property
    def is_virtual(self) -> bool:
        text = f"{self.adapter} {self.monitor} {self.monitor_id}".lower()
        return any(marker in text for marker in ("virtual display", "mttvdd", "mtt1337", "vdd by mtt"))

    def describe(self) -> str:
        name = self.adapter or self.monitor or self.device
        return f"{name} {self.width}x{self.height}{' (main)' if self.primary else ''}"


def read_screens() -> list[Screen]:
    """The displays that are part of the desktop (Windows only)."""
    import win32api
    import win32con

    attached = 0x00000001  # DISPLAY_DEVICE_ATTACHED_TO_DESKTOP
    primary = 0x00000004  # DISPLAY_DEVICE_PRIMARY_DEVICE
    screens: list[Screen] = []
    index = 0
    while True:
        try:
            adapter = win32api.EnumDisplayDevices(None, index)
        except win32api.error:
            break
        index += 1
        if not adapter.DeviceName or not adapter.StateFlags & attached:
            continue
        monitor_name, monitor_id = "", ""
        try:
            monitor = win32api.EnumDisplayDevices(adapter.DeviceName, 0)
            monitor_name, monitor_id = monitor.DeviceString or "", monitor.DeviceID or ""
        except win32api.error:
            pass
        width = height = 0
        try:
            mode = win32api.EnumDisplaySettings(adapter.DeviceName, win32con.ENUM_CURRENT_SETTINGS)
            width, height = int(mode.PelsWidth), int(mode.PelsHeight)
        except win32api.error:
            pass
        screens.append(
            Screen(
                device=adapter.DeviceName,
                adapter=adapter.DeviceString or "",
                monitor=monitor_name,
                monitor_id=monitor_id,
                primary=bool(adapter.StateFlags & primary),
                width=width,
                height=height,
            )
        )
    return screens


def set_screen_size(device: str, width: int, height: int) -> str:
    """Change one display's resolution. Empty when it worked, otherwise why not."""
    import win32api
    import win32con

    mode = win32api.EnumDisplaySettings(device, win32con.ENUM_CURRENT_SETTINGS)
    mode.PelsWidth = width
    mode.PelsHeight = height
    mode.Fields = win32con.DM_PELSWIDTH | win32con.DM_PELSHEIGHT
    result = win32api.ChangeDisplaySettingsEx(device, mode, win32con.CDS_UPDATEREGISTRY)
    if result == win32con.DISP_CHANGE_SUCCESSFUL:
        return ""
    return f"Windows refused the change (code {result})"


def set_primary_screen(device: str) -> str:
    """Make one display the main display. Empty when it worked, otherwise why not.

    The main display is the one at position (0, 0), so every display moves by the same
    amount: the layout stays as it was and the chosen display lands on the origin.
    """
    import win32api
    import win32con

    attached = 0x00000001  # DISPLAY_DEVICE_ATTACHED_TO_DESKTOP
    dm_position = 0x00000020
    cds_update_registry, cds_set_primary, cds_noreset = 0x00000001, 0x00000010, 0x10000000

    target = win32api.EnumDisplaySettings(device, win32con.ENUM_CURRENT_SETTINGS)
    offset_x, offset_y = int(target.Position_x), int(target.Position_y)
    devices = [device]
    index = 0
    while True:
        try:
            adapter = win32api.EnumDisplayDevices(None, index)
        except win32api.error:
            break
        index += 1
        if adapter.DeviceName and adapter.StateFlags & attached and adapter.DeviceName != device:
            devices.append(adapter.DeviceName)
    # The new main display first, the rest after it; nothing changes until the last call.
    for name in devices:
        mode = win32api.EnumDisplaySettings(name, win32con.ENUM_CURRENT_SETTINGS)
        mode.Position_x = int(mode.Position_x) - offset_x
        mode.Position_y = int(mode.Position_y) - offset_y
        mode.Fields = dm_position
        flags = cds_update_registry | cds_noreset | (cds_set_primary if name == device else 0)
        result = win32api.ChangeDisplaySettingsEx(name, mode, flags)
        if result != win32con.DISP_CHANGE_SUCCESSFUL:
            return f"Windows refused the new position of {name} (code {result})"
    result = win32api.ChangeDisplaySettingsEx(None, None, 0)
    if result != win32con.DISP_CHANGE_SUCCESSFUL:
        return f"Windows refused to apply the new layout (code {result})"
    return ""


# ------------------------------------------------------------------ settings file


def plan_settings_fixes(text: str) -> tuple[str, list[str]]:
    """What has to change in vdd_settings.xml: (the corrected text, what was changed)."""
    fixes: list[str] = []
    count = re.search(r"(<monitors>\s*<count>\s*)(\d+)(\s*</count>)", text)
    if count and int(count.group(2)) < 1:
        text = text[: count.start(2)] + "1" + text[count.end(2) :]
        fixes.append("set the number of virtual monitors to 1")

    def has_target(block: str) -> bool:
        width = re.search(r"<width>\s*(\d+)\s*</width>", block)
        height = re.search(r"<height>\s*(\d+)\s*</height>", block)
        return bool(width and height and int(width.group(1)) == TARGET_WIDTH and int(height.group(1)) == TARGET_HEIGHT)

    section = re.search(r"<resolutions>(.*?)</resolutions>", text, re.S)
    if section and not any(has_target(block) for block in re.findall(r"<resolution>.*?</resolution>", section.group(1), re.S)):
        block = (
            f"    <resolution>\n            <width>{TARGET_WIDTH}</width>\n            <height>{TARGET_HEIGHT}</height>\n"
            "            <refresh_rate>60</refresh_rate>\n        </resolution>\n    "
        )
        end = section.end(1)
        text = text[:end] + block + text[end:]
        fixes.append(f"added the {TARGET_WIDTH}x{TARGET_HEIGHT} mode")
    return text, fixes


def _fix_settings_file(path: str) -> list[str]:
    """Correct the settings file in place. Returns what changed (empty: nothing, or no file)."""
    if not path or not os.path.isfile(path):
        return []
    # surrogateescape: whatever bytes are in the comments go back out unchanged.
    with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as handle:
        text = handle.read()
    new_text, fixes = plan_settings_fixes(text)
    if fixes:
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
            handle.write(new_text)
    return fixes


# ------------------------------------------------------------------------ download


def _download(url: str) -> bytes:
    import requests

    with requests.get(url, timeout=120) as response:
        response.raise_for_status()
        return response.content


def fetch_packages(work_dir: str, download: Callable[[str], bytes] = _download) -> str:
    """Download the driver and NefCon into ``work_dir``/vdd and unpack them. Returns that folder."""
    folder = os.path.join(work_dir, "vdd")
    shutil.rmtree(folder, ignore_errors=True)
    for package in (DRIVER, NEFCON):
        data = download(package.url)
        digest = hashlib.sha256(data).hexdigest()
        if digest != package.sha256:
            raise ValueError(f"the download of {package.name} {package.version} is not the expected file (checksum {digest[:12]}...)")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(os.path.join(folder, package.name))
    return folder


# ------------------------------------------------------------------------- verdict


@dataclass(frozen=True)
class DisplaySetup:
    problem: str = ""
    changes: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problem


def _devices(report: Any) -> list[dict[str, Any]]:
    devices = report.get("devices") if isinstance(report, dict) else None
    if isinstance(devices, dict):
        devices = [devices]
    return [device for device in devices or [] if isinstance(device, dict)]


def _errors(report: Any) -> list[str]:
    errors = report.get("errors") if isinstance(report, dict) else None
    if isinstance(errors, str):
        errors = [errors]
    return [str(error) for error in errors or [] if error]


def _device_problem(device: dict[str, Any]) -> str:
    """Empty when the device works, otherwise how Windows describes what is wrong."""
    try:
        code = int(device.get("code") or 0)
    except (TypeError, ValueError):
        code = 0
    status = str(device.get("status") or "")
    if code == 0 and status.upper() in ("OK", ""):
        return ""
    return str(device.get("problem") or "") or f"status {status or 'unknown'}, code {code}"


def check_screens(
    read: Callable[[], list[Screen]],
    resize: Callable[[str, int, int], str],
    make_primary: Callable[[str], str],
    *,
    change_layout: bool = True,
    wait_seconds: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> DisplaySetup:
    """Look at the screens Windows uses; make the virtual one 1920x1080 and the main display.

    With ``change_layout`` off nothing is changed, only reported: moving the main display
    under a running game leaves its window on the wrong screen.
    """
    deadline = wait_seconds
    while True:
        screens = read()
        virtual = [screen for screen in screens if screen.is_virtual]
        if virtual or deadline <= 0:
            break
        sleep(1.0)
        deadline -= 1.0

    def listing(current: list[Screen]) -> str:
        return "; ".join(screen.describe() for screen in current) or "none"

    if not virtual:
        if screens:
            # A real monitor is attached; the screen can be captured without the virtual one.
            return DisplaySetup(notes=(f"Windows is not using the virtual screen (screens in use: {listing(screens)})",))
        return DisplaySetup(problem="the virtual display driver is installed, but Windows shows no screen from it (a restart of the PC may be needed)")
    screen = virtual[0]
    changes: list[str] = []
    if not change_layout:
        if (screen.width, screen.height) != (TARGET_WIDTH, TARGET_HEIGHT) or not screen.primary:
            return DisplaySetup(notes=(f"the screen layout is corrected once the game is closed (screens in use: {listing(screens)})",))
        return DisplaySetup(notes=(f"screens in use: {listing(screens)}",))
    if (screen.width, screen.height) != (TARGET_WIDTH, TARGET_HEIGHT):
        failure = resize(screen.device, TARGET_WIDTH, TARGET_HEIGHT)
        if failure:
            return DisplaySetup(problem=f"the virtual screen is {screen.width}x{screen.height} and could not be set to {TARGET_WIDTH}x{TARGET_HEIGHT} ({failure})")
        changes.append(f"set the virtual screen from {screen.width}x{screen.height} to {TARGET_WIDTH}x{TARGET_HEIGHT}")
    if not screen.primary:
        before = listing(screens)
        failure = make_primary(screen.device)
        screens = read()
        now_primary = any(current.is_virtual and current.primary for current in screens)
        if failure or not now_primary:
            return DisplaySetup(
                problem=f"the virtual screen is not the main display and could not be made it ({failure or 'Windows kept the old one'}); screens in use: {before}",
                changes=tuple(changes),
            )
        changes.append(f"made the virtual screen the main display (it was: {before})")
    return DisplaySetup(changes=tuple(changes), notes=(f"screens in use: {listing(read() if changes else screens)}",))


def ensure_virtual_display(
    work_dir: str,
    *,
    remote_session: bool = False,
    change_layout: bool = True,
    run: Optional[Callable[[str, dict[str, str]], tuple[Any, str]]] = None,
    fetch: Callable[[str], str] = fetch_packages,
    fix_settings: Callable[[str], list[str]] = _fix_settings_file,
    read: Callable[[], list[Screen]] = read_screens,
    resize: Callable[[str, int, int], str] = set_screen_size,
    make_primary: Callable[[str], str] = set_primary_screen,
    sleep: Callable[[float], None] = time.sleep,
) -> DisplaySetup:
    """Install, switch on and check the virtual display. Never raises."""
    if run is None:
        from spiking_tool.wake_setup import _run_powershell

        run = _run_powershell
    changes: list[str] = []
    notes: list[str] = []

    def finish(problem: str = "") -> DisplaySetup:
        return DisplaySetup(problem=problem[:MAX_PROBLEM_LENGTH], changes=tuple(changes), notes=tuple(notes))

    def script(action: str, folder: str = "") -> Any:
        report, error = run(_SCRIPT, {"SPIKING_TOOL_VDD_ACTION": action, "SPIKING_TOOL_VDD_FOLDER": folder})
        if report is None:
            raise RuntimeError(f"the PowerShell step '{action}' gave no answer ({error})")
        return report

    try:
        report = script("status")
        changed_device = False
        if not _devices(report):
            if _errors(report):
                return finish(f"the virtual display could not be checked ({'; '.join(_errors(report))})")
            try:
                folder = fetch(work_dir)
            except Exception as error:  # pylint: disable=broad-except
                return finish(f"the virtual display driver is not installed and could not be downloaded ({type(error).__name__}: {error})")
            try:
                report = script("install", folder)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            if report.get("output"):
                notes.append(f"NefCon: {report['output']}")
            if not _devices(report):
                reason = "; ".join(_errors(report)) or "no device appeared"
                return finish(f"installing the virtual display driver failed ({reason})")
            changes.append(f"installed the Virtual Display Driver {DRIVER.version}")
            notes.extend(_errors(report))
            if report.get("reboot"):
                notes.append("Windows asks for a restart to finish the driver installation")
            changed_device = True

        device = _devices(report)[0]
        if _device_problem(device):
            disabled = int(device.get("code") or 0) == DEVICE_DISABLED
            report = script("enable" if disabled else "restart")
            still_wrong = _device_problem(_devices(report)[0]) if _devices(report) else "the device disappeared"
            if still_wrong:
                detail = "; ".join(_errors(report))
                return finish(f"the virtual display device does not work ({still_wrong}{'; ' + detail if detail else ''}); a restart of the PC may fix it")
            changes.append("switched the virtual display device on" if disabled else "restarted the virtual display device")
            changed_device = True

        try:
            fixes = fix_settings(str(report.get("settings_path") or ""))
        except OSError as error:
            return finish(f"the virtual display settings file could not be corrected ({error})")
        if fixes:
            changes.append(f"virtual display settings: {', '.join(fixes)}")
            script("restart")
            changed_device = True

        if remote_session:
            notes.append("connected through Remote Desktop, so the virtual screen itself is checked once the desktop is back on this PC")
            return finish()
        screens = check_screens(read, resize, make_primary, change_layout=change_layout, wait_seconds=SCREEN_WAIT_SECONDS if changed_device else 0.0, sleep=sleep)
        changes.extend(screens.changes)
        notes.extend(screens.notes)
        return finish(screens.problem)
    except Exception as error:  # pylint: disable=broad-except
        return finish(f"the virtual display check could not run ({type(error).__name__}: {error})")
