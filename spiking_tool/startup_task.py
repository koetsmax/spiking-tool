"""The scheduled task that starts the packaged client without a UAC prompt.

The client needs administrator rights (WinDivert). Windows asks for permission every time a
program elevates itself, but a scheduled task that runs "with the highest privileges" starts
elevated without asking. The first elevated run of the packaged client registers that task;
from then on a normal start of the program hands over to the task (``start_through_task``),
and on a hold PC the task also starts the client when the user signs in.

The XML and the comparison are plain Python, so they are tested on any system. Everything
that talks to Windows goes through ``schtasks.exe``.
"""

from __future__ import annotations

import logging
import ntpath
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional
from xml.sax.saxutils import escape, unescape

logger = logging.getLogger(__name__)

TASK_NAME = "SpikingToolClient"
DEFAULT_LOGON_DELAY_SECONDS = 30
_TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_CREATE_NO_WINDOW = 0x08000000

# (exit code, output). ``schtasks`` prints the task XML on standard output.
Runner = Callable[[list[str]], tuple[int, str]]


class StartupTaskError(Exception):
    """The task could not be created or changed."""


@dataclass(frozen=True)
class TaskInfo:
    command: str
    working_directory: str
    highest: bool
    logon_trigger: bool
    enabled: bool


def build_task_xml(
    exe_path: str,
    user: str,
    *,
    start_at_logon: bool,
    delay_seconds: int = DEFAULT_LOGON_DELAY_SECONDS,
) -> str:
    """Task definition for ``schtasks /Create /XML``. The element order is fixed by the schema."""
    triggers = ""
    if start_at_logon:
        # The delay gives the network and the desktop time to come up after sign-in.
        triggers = (
            "    <LogonTrigger>\n"
            "      <Enabled>true</Enabled>\n"
            f"      <UserId>{escape(user)}</UserId>\n"
            f"      <Delay>PT{max(0, int(delay_seconds))}S</Delay>\n"
            "    </LogonTrigger>\n"
        )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{_TASK_NAMESPACE}">\n'
        "  <RegistrationInfo>\n"
        "    <Description>Starts the Spiking Tool client with administrator rights, without a UAC prompt.</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        f"{triggers}"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{escape(user)}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>HighestAvailable</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>false</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        # No time limit (the default stops a task after three days), normal priority (the
        # default for tasks is below normal, which would slow screen matching down).
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>4</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{escape(exe_path)}</Command>\n"
        f"      <WorkingDirectory>{escape(ntpath.dirname(exe_path))}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _element(xml_text: str, name: str) -> Optional[str]:
    """Text of the first ``<name>`` element. The task format is flat enough to read this way."""
    match = re.search(rf"<{name}(?:\s[^>]*)?>(.*?)</{name}>", xml_text, re.DOTALL)
    return unescape(match.group(1)).strip() if match else None


def parse_task_xml(xml_text: str) -> Optional[TaskInfo]:
    """What an existing task does, or None when the text is not a task definition."""
    xml_text = xml_text or ""
    exec_block = _element(xml_text, "Exec") or ""
    command = _element(exec_block, "Command")
    if not command:
        return None
    settings = _element(xml_text, "Settings") or ""
    return TaskInfo(
        command=command,
        working_directory=_element(exec_block, "WorkingDirectory") or "",
        highest=_element(xml_text, "RunLevel") == "HighestAvailable",
        logon_trigger=re.search(r"<LogonTrigger[\s>]", xml_text) is not None,
        # <Enabled> also appears inside every trigger, so only the one in <Settings> counts.
        enabled=(_element(settings, "Enabled") or "true").lower() != "false",
    )


def _normalised(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path.strip().strip('"')))


def same_program(first: str, second: str) -> bool:
    return bool(first.strip()) and _normalised(first) == _normalised(second)


def task_starts(info: Optional[TaskInfo], exe_path: str) -> bool:
    """True when running the task starts this program elevated."""
    return info is not None and info.enabled and info.highest and same_program(info.command, exe_path)


def task_needs_update(info: Optional[TaskInfo], exe_path: str, *, start_at_logon: bool) -> bool:
    if not task_starts(info, exe_path):
        return True
    if not same_program(info.working_directory, ntpath.dirname(exe_path)):
        return True
    # A trigger that is already there is kept (it may have been added on purpose with
    # scripts\install_startup.ps1); a missing one is only added when it is wanted.
    return start_at_logon and not info.logon_trigger


def _run_schtasks(arguments: list[str]) -> tuple[int, str]:
    completed = subprocess.run(
        ["schtasks.exe", *arguments],
        capture_output=True,
        timeout=30,
        creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    encoding = "oem" if sys.platform == "win32" else "utf-8"
    output = completed.stdout.decode(encoding, errors="replace")
    if completed.returncode != 0:
        output = output + completed.stderr.decode(encoding, errors="replace")
    return completed.returncode, output


def current_user() -> str:
    """DOMAIN\\user of this process, the form the task wants."""
    try:
        import win32api
        import win32con

        return win32api.GetUserNameEx(win32con.NameSamCompatible)
    except Exception:  # pylint: disable=broad-except
        domain = os.environ.get("USERDOMAIN", "")
        name = os.environ.get("USERNAME", "")
        return f"{domain}\\{name}" if domain else name


def query_task(run: Runner = _run_schtasks) -> Optional[TaskInfo]:
    """The registered task, or None when there is none (or it cannot be read)."""
    try:
        code, output = run(["/Query", "/TN", TASK_NAME, "/XML"])
    except (OSError, subprocess.SubprocessError) as error:
        logger.debug("Could not query the startup task: %s", error)
        return None
    if code != 0:
        return None
    return parse_task_xml(output)


def ensure_task(
    exe_path: str,
    *,
    start_at_logon: bool,
    run: Runner = _run_schtasks,
    user: Optional[str] = None,
) -> str:
    """
    Register or correct the task. Needs administrator rights.

    Returns "unchanged", "created" or "updated"; raises StartupTaskError when Windows refuses.
    """
    existing = query_task(run)
    if not task_needs_update(existing, exe_path, start_at_logon=start_at_logon):
        return "unchanged"

    keep_trigger = existing is not None and existing.logon_trigger
    xml_text = build_task_xml(exe_path, user or current_user(), start_at_logon=start_at_logon or keep_trigger)
    handle, xml_path = tempfile.mkstemp(prefix="spiking-tool-task-", suffix=".xml")
    try:
        with os.fdopen(handle, "w", encoding="utf-16", newline="\r\n") as xml_file:
            xml_file.write(xml_text)
        try:
            code, output = run(["/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"])
        except (OSError, subprocess.SubprocessError) as error:
            raise StartupTaskError(str(error)) from None
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass
    if code != 0:
        raise StartupTaskError(" ".join(output.split()) or f"schtasks exited with code {code}")
    return "created" if existing is None else "updated"


def start_through_task(exe_path: str, run: Runner = _run_schtasks) -> bool:
    """
    Start this program elevated through its task. Works without administrator rights.

    False when there is no task for this program (the caller then asks for elevation the
    normal way). A task whose client is already running starts nothing new and counts as
    success, so a second start of the program does not create a second client.
    """
    if not task_starts(query_task(run), exe_path):
        return False
    try:
        code, _output = run(["/Run", "/TN", TASK_NAME])
    except (OSError, subprocess.SubprocessError):
        return False
    return code == 0
