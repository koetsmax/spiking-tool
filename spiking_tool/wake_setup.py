"""Makes Windows ready for Wake-on-LAN on a hold PC, and says what is still wrong.

A PC only answers a wake packet when three things are right: Wake-on-LAN in the BIOS, the
network adapter's wake settings, and Fast Startup switched off (a PC "shut down" with Fast
Startup is really hibernating and usually ignores the packet). The client sets what it can
itself, at startup, because it runs with administrator rights anyway:

  - the adapter that reaches the server: Wake on Magic Packet on, waking on other traffic
    off, "allow this device to wake the computer" on, and wake from shutdown where the
    driver has that setting,
  - Fast Startup off,
  - on HP business PCs, the BIOS: HP exposes its BIOS settings to Windows (the WMI
    namespace root/HP/InstrumentedBIOS), so wake from shutdown is switched on there too.
    The names differ per model, so the settings are matched by name (``plan_bios_changes``).
    On other makes the BIOS still has to be set by hand.

What cannot be fixed (a Wi-Fi connection, an adapter without Wake on Magic Packet, a BIOS
protected by a setup password) is reported to the server, which shows it in the
controller's Holds tab.

The Windows work is done by PowerShell scripts that answer in JSON; ``summarise`` and
``plan_bios_changes`` turn those answers into a verdict and are plain Python, tested everywhere.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_CREATE_NO_WINDOW = 0x08000000
_TIMEOUT_SECONDS = 90
MAX_PROBLEM_LENGTH = 200

# The MAC address comes in through the environment, so nothing is pasted into the script.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$result = [ordered]@{ adapter = ''; wired = $false; magic_packet = ''; fast_startup = $false; changes = @(); errors = @(); bios = $null }
try {
    $mac = ($env:SPIKING_TOOL_WAKE_MAC -replace '[:-]', '').ToUpper()
    $adapter = Get-NetAdapter | Where-Object { ($_.MacAddress -replace '[:-]', '').ToUpper() -eq $mac } | Select-Object -First 1
    if (-not $adapter) {
        $result.errors += "no network adapter with address $($env:SPIKING_TOOL_WAKE_MAC) was found"
    } else {
        $name = $adapter.Name
        $result.adapter = "$name ($($adapter.InterfaceDescription))"
        $result.wired = ("$($adapter.MediaType)" -eq '802.3')
        $power = Get-NetAdapterPowerManagement -Name $name
        if ("$($power.WakeOnMagicPacket)" -eq 'Disabled') {
            try {
                Set-NetAdapterPowerManagement -Name $name -WakeOnMagicPacket Enabled
                $result.changes += 'switched on Wake on Magic Packet'
            } catch { $result.errors += "could not switch on Wake on Magic Packet: $($_.Exception.Message)" }
        }
        if ("$($power.WakeOnPattern)" -eq 'Enabled') {
            try {
                Set-NetAdapterPowerManagement -Name $name -WakeOnPattern Disabled
                $result.changes += 'limited waking to magic packets'
            } catch { }
        }
        $shutdownWake = Get-NetAdapterAdvancedProperty -Name $name -RegistryKeyword 'S5WakeOnLan' -ErrorAction SilentlyContinue
        if ($shutdownWake -and "$($shutdownWake.RegistryValue)" -ne '1') {
            try {
                Set-NetAdapterAdvancedProperty -Name $name -RegistryKeyword 'S5WakeOnLan' -RegistryValue 1
                $result.changes += 'switched on wake from shutdown'
            } catch { }
        }
        $armed = @(powercfg /devicequery wake_armed)
        if ($armed -notcontains $adapter.InterfaceDescription) {
            powercfg /deviceenablewake "$($adapter.InterfaceDescription)" | Out-Null
            if ($LASTEXITCODE -eq 0) { $result.changes += 'allowed the adapter to wake the computer' }
        }
        $result.magic_packet = "$((Get-NetAdapterPowerManagement -Name $name).WakeOnMagicPacket)"
    }
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power'
    $fast = (Get-ItemProperty -Path $key -Name HiberbootEnabled -ErrorAction SilentlyContinue).HiberbootEnabled
    if ($fast) {
        try {
            Set-ItemProperty -Path $key -Name HiberbootEnabled -Value 0 -Type DWord
            $result.changes += 'switched off Fast Startup'
        } catch { $result.errors += "could not switch off Fast Startup: $($_.Exception.Message)" }
        $fast = (Get-ItemProperty -Path $key -Name HiberbootEnabled -ErrorAction SilentlyContinue).HiberbootEnabled
    }
    $result.fast_startup = [bool]$fast
} catch {
    $result.errors += "$($_.Exception.Message)"
}
try {
    $maker = "$((Get-WmiObject -Class Win32_ComputerSystem).Manufacturer)"
    if ($maker -match '^(HP|Hewlett)') {
        $bios = [ordered]@{ available = $false; password = $false; settings = @(); error = '' }
        try {
            $all = @(Get-WmiObject -Namespace root\HP\InstrumentedBIOS -Class HP_BIOSEnumeration -ErrorAction Stop)
            $bios.available = $true
            foreach ($item in $all) {
                if ("$($item.Name)" -match 'Wake|WOL|Power Savings|Deep Sleep') {
                    $bios.settings += [ordered]@{ name = "$($item.Name)"; current = "$($item.CurrentValue)"; possible = @($item.PossibleValues | ForEach-Object { "$_" }); value = "$($item.Value)" }
                }
            }
            $setup = Get-WmiObject -Namespace root\HP\InstrumentedBIOS -Class HP_BIOSSetting -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq 'Setup Password' } | Select-Object -First 1
            $bios.password = [bool]($setup -and $setup.IsSet)
        } catch { $bios.error = "$($_.Exception.Message)" }
        $result.bios = $bios
    }
} catch { }
$result | ConvertTo-Json -Compress -Depth 6
"""

# Applies BIOS changes on an HP PC. The changes arrive as JSON in the environment.
_BIOS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$results = @()
try {
    $interface = Get-WmiObject -Namespace root\HP\InstrumentedBIOS -Class HP_BIOSSettingInterface
    foreach ($change in @(ConvertFrom-Json $env:SPIKING_TOOL_BIOS_CHANGES)) {
        try {
            $code = [int]($interface.SetBIOSSetting("$($change.name)", "$($change.value)")).Return
        } catch { $code = -1 }
        $results += [ordered]@{ name = "$($change.name)"; value = "$($change.value)"; code = $code }
    }
} catch { }
ConvertTo-Json -Compress -InputObject @{ results = $results }
"""

# What HP's SetBIOSSetting answers.
_BIOS_RETURN_CODES = {
    1: "not supported",
    2: "unspecified error",
    3: "timeout",
    4: "failed",
    5: "invalid value",
    6: "access denied (BIOS setup password?)",
}
_OFF_VALUES = ("disable", "disabled", "off")
# Setting name (lower case, as a pattern) -> the values wanted, best first, and whether a
# current value that is merely "not off" is good enough to leave alone.
_BIOS_RULES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    (r"(s4/)?s5 wake on lan", ("Enable", "Enabled", "On"), False),
    # "Boot to Network" also wakes the PC; it is left alone if someone chose it.
    (r"wake on lan", ("Boot to Hard Drive", "Boot to Normal Boot Order", "Enable", "Enabled", "On"), True),
    (r"s5 maximum power savings", ("Disable", "Disabled", "Off"), False),
    (r"deep sleep", ("Off", "Disable", "Disabled"), False),
)
# The rules above that are the wake switch itself (the others only get in its way).
_WAKE_RULES = (0, 1)


@dataclass(frozen=True)
class WakeSetup:
    problem: str  # "" when Windows is ready to be woken
    changes: tuple[str, ...] = ()
    adapter: str = ""
    # The BIOS settings that were read, as "name = value, ..." ("" when the BIOS cannot be
    # read, which is every PC that is not an HP: its setting is then simply not known).
    bios_read: str = ""

    @property
    def ok(self) -> bool:
        return not self.problem


def _texts(value: Any) -> list[str]:
    # PowerShell writes a one-item list as a bare string.
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def summarise(report: Any) -> WakeSetup:
    """The verdict for what the script found and did. The first problem named is the main one."""
    if not isinstance(report, dict):
        return WakeSetup(problem="the Wake-on-LAN check gave no usable answer")
    problems: list[str] = []
    errors = _texts(report.get("errors"))
    adapter = str(report.get("adapter") or "")
    magic = str(report.get("magic_packet") or "")
    if adapter:
        if not report.get("wired"):
            problems.append("this PC reaches the server over Wi-Fi; Wake-on-LAN needs wired Ethernet")
        elif magic == "Unsupported":
            problems.append("the network adapter does not support Wake on Magic Packet")
        elif magic != "Enabled" and not errors:
            problems.append("Wake on Magic Packet is not switched on for the network adapter")
    if report.get("fast_startup") and not any("Fast Startup" in error for error in errors):
        problems.append("Fast Startup is still on")
    problems.extend(errors)
    return WakeSetup(problem="; ".join(problems)[:MAX_PROBLEM_LENGTH], changes=tuple(_texts(report.get("changes"))), adapter=adapter)


def _bios_values(setting: dict) -> tuple[str, list[str]]:
    """(current value, possible values) of one HP BIOS setting."""
    current = str(setting.get("current") or "").strip()
    possible = [text.strip() for text in _texts(setting.get("possible"))]
    if not current or not possible:
        # Older BIOSes only give one text, with the selected value starred: "*Enable, Disable".
        parts = [part.strip() for part in str(setting.get("value") or "").split(",") if part.strip()]
        starred = [part[1:].strip() for part in parts if part.startswith("*")]
        current = current or (starred[0] if starred else "")
        possible = possible or [part.lstrip("*").strip() for part in parts]
    return current, possible


@dataclass(frozen=True)
class BiosReview:
    changes: tuple[tuple[str, str], ...] = ()  # (setting name, new value)
    seen: tuple[str, ...] = ()  # every setting read, as "name = value", for the log
    wake_setting_found: bool = False  # a setting that switches waking on or off was among them
    unclear: tuple[str, ...] = ()  # settings that look wrong but offer no value this code knows


def review_bios(settings: Any) -> BiosReview:
    """Compare the HP BIOS settings that were read with what waking from shutdown needs."""
    if isinstance(settings, dict):  # PowerShell writes a one-item list as a bare object
        settings = [settings]
    changes: list[tuple[str, str]] = []
    seen: list[str] = []
    unclear: list[str] = []
    wake_setting_found = False
    for setting in settings if isinstance(settings, list) else []:
        if not isinstance(setting, dict):
            continue
        name = str(setting.get("name") or "").strip()
        current, possible = _bios_values(setting)
        seen.append(f"{name} = {current or '(unknown)'}")
        index = next((number for number, rule in enumerate(_BIOS_RULES) if re.fullmatch(rule[0], name.lower())), None)
        if index is None:
            continue
        _pattern, wanted, any_on_value_is_fine = _BIOS_RULES[index]
        if index in _WAKE_RULES:
            wake_setting_found = True
        if current.lower() in (value.lower() for value in wanted):
            continue
        if any_on_value_is_fine and current and current.lower() not in _OFF_VALUES:
            continue
        by_lower = {value.lower(): value for value in possible}
        target = next((by_lower[value.lower()] for value in wanted if value.lower() in by_lower), None)
        if target is not None:
            changes.append((name, target))
        else:
            unclear.append(f"{name} = {current or '(unknown)'} (choices: {', '.join(possible) or 'none listed'})")
    return BiosReview(tuple(changes), tuple(seen), wake_setting_found, tuple(unclear))


def plan_bios_changes(settings: Any) -> list[tuple[str, str]]:
    """Which HP BIOS settings to change so the PC wakes from shutdown: (name, new value)."""
    return list(review_bios(settings).changes)


def bios_outcome(bios: Any, apply: Callable[[list[tuple[str, str]]], Any]) -> tuple[list[str], list[str], str]:
    """
    Set the HP BIOS up for waking. ``bios`` is the script's BIOS section (None on other makes),
    ``apply`` carries the changes out.

    Returns (changes made, problems, what was read). The last is "" when the BIOS was not
    read; nothing is ever called fine without a wake setting actually having been seen.
    """
    if not isinstance(bios, dict):
        return [], [], ""
    if not bios.get("available"):
        error = str(bios.get("error") or "").strip()
        return [], [f"the HP BIOS settings could not be read ({error})" if error else "the HP BIOS settings could not be read"], ""
    review = review_bios(bios.get("settings"))
    read = ", ".join(review.seen) or "no wake or power setting at all"
    problems: list[str] = []
    if not review.wake_setting_found:
        problems.append("no Wake-on-LAN setting was found in the HP BIOS; check it by hand")
    problems.extend(f"the BIOS setting {text} could not be set automatically" for text in review.unclear)
    plan = list(review.changes)
    if not plan:
        return [], problems, read
    names = ", ".join(name for name, _value in plan)
    if bios.get("password"):
        return [], [f"the BIOS has a setup password, so Wake-on-LAN could not be switched on there ({names})", *problems], read
    answer = apply(plan)
    results = answer.get("results") if isinstance(answer, dict) else None
    if isinstance(results, dict):  # PowerShell writes a one-item list as a bare object
        results = [results]
    codes = {str(item.get("name")): item.get("code") for item in results or [] if isinstance(item, dict)}
    changes: list[str] = []
    for name, value in plan:
        code = codes.get(name)
        if code == 0:
            changes.append(f"set the BIOS setting {name!r} to {value!r} (takes effect after the next restart)")
        else:
            reason = _BIOS_RETURN_CODES.get(code, "no answer" if code is None else f"code {code}")
            problems.append(f"the BIOS refused {name!r} = {value!r}: {reason}")
    return changes, problems, read


def parse_report(output: str) -> Any:
    """The JSON object in the script's output (anything printed before it is skipped)."""
    start = output.find("{")
    end = output.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(output[start : end + 1])
    except ValueError:
        return None


def _run_powershell(script: str, extra_env: dict[str, str]) -> tuple[Any, str]:
    """Run a script that answers in JSON. Returns (the answer or None, what went wrong)."""
    completed = subprocess.run(
        # Encoded, because a script given on standard input is read like typed lines.
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
        capture_output=True,
        timeout=_TIMEOUT_SECONDS,
        env={**os.environ, **extra_env},
        creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    encoding = "oem" if sys.platform == "win32" else "utf-8"
    report = parse_report(completed.stdout.decode(encoding, errors="replace"))
    if report is None:
        stderr = " ".join(completed.stderr.decode(encoding, errors="replace").split())
        return None, f"exit code {completed.returncode} {stderr}".strip()
    return report, ""


def ensure_wake_on_lan(mac: str, run: Optional[Callable[[str, dict[str, str]], tuple[Any, str]]] = None) -> WakeSetup:
    """Check and set up Wake-on-LAN for the adapter with this MAC (and an HP BIOS). Never raises."""
    run = run or _run_powershell
    try:
        report, error = run(_SCRIPT, {"SPIKING_TOOL_WAKE_MAC": mac})
        if report is None:
            return WakeSetup(problem=f"the Wake-on-LAN check failed ({error})"[:MAX_PROBLEM_LENGTH])
        setup = summarise(report)

        def apply(plan: list[tuple[str, str]]) -> Any:
            changes = json.dumps([{"name": name, "value": value} for name, value in plan])
            return run(_BIOS_SCRIPT, {"SPIKING_TOOL_BIOS_CHANGES": changes})[0]

        bios = report.get("bios") if isinstance(report, dict) else None
        bios_changes, bios_problems, bios_read = bios_outcome(bios, apply)
        problem = "; ".join(text for text in (setup.problem, *bios_problems) if text)
        return WakeSetup(
            problem=problem[:MAX_PROBLEM_LENGTH],
            changes=setup.changes + tuple(bios_changes),
            adapter=setup.adapter,
            bios_read=bios_read,
        )
    except Exception as error:  # pylint: disable=broad-except
        return WakeSetup(problem=f"the Wake-on-LAN check could not run ({type(error).__name__}: {error})"[:MAX_PROBLEM_LENGTH])
