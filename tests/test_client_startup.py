"""Client start-up pieces that are plain Python: the startup task, the Wake-on-LAN verdict,
automatic sign-in, the Remote Desktop hand-back, the virtual display, the audio mute and the updater's decisions."""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest

from spiking_tool import audio_mute, auto_signin, bundled_templates, client_update, console_session, startup_task, virtual_display, wake_setup
from spiking_tool.client_update import Attempt, Release
from spiking_tool.virtual_display import Screen

EXE = r"C:\SpikingTool\client.exe"
USER = r"HOLD-PC\max"


def runner(responses: dict[str, tuple[int, str]], calls: list[list[str]]):
    """A stand-in for schtasks.exe: answers by the first argument (/Query, /Create, /Run)."""

    def run(arguments: list[str]) -> tuple[int, str]:
        calls.append(arguments)
        return responses.get(arguments[0], (1, "ERROR: The system cannot find the file specified."))

    return run


class TaskXmlTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        info = startup_task.parse_task_xml(startup_task.build_task_xml(EXE, USER, start_at_logon=True))
        self.assertEqual(info.command, EXE)
        self.assertEqual(info.working_directory, r"C:\SpikingTool")
        self.assertTrue(info.highest)
        self.assertTrue(info.logon_trigger)
        self.assertTrue(info.enabled)

    def test_without_logon_trigger(self) -> None:
        xml_text = startup_task.build_task_xml(EXE, USER, start_at_logon=False)
        self.assertNotIn("LogonTrigger", xml_text)
        self.assertFalse(startup_task.parse_task_xml(xml_text).logon_trigger)

    def test_special_characters_survive(self) -> None:
        exe = r"C:\Tools & Games\<spike>\client.exe"
        info = startup_task.parse_task_xml(startup_task.build_task_xml(exe, "PC\\o'brien & co", start_at_logon=True))
        self.assertEqual(info.command, exe)

    def test_a_disabled_task_is_read_from_settings_not_from_the_trigger(self) -> None:
        xml_text = startup_task.build_task_xml(EXE, USER, start_at_logon=True)
        disabled = xml_text.replace("<AllowStartOnDemand>true</AllowStartOnDemand>\n    <Enabled>true</Enabled>", "<AllowStartOnDemand>true</AllowStartOnDemand>\n    <Enabled>false</Enabled>")
        self.assertNotEqual(xml_text, disabled)
        self.assertFalse(startup_task.parse_task_xml(disabled).enabled)
        self.assertTrue(startup_task.parse_task_xml(xml_text).enabled)

    def test_what_powershell_registers_is_understood(self) -> None:
        # The shape Register-ScheduledTask (scripts/install_startup.ps1) exports.
        xml_text = (
            '<?xml version="1.0" encoding="UTF-16"?>\r\n'
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\r\n'
            "  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>HOLD-PC\\max</UserId><Delay>PT30S</Delay></LogonTrigger></Triggers>\r\n"
            '  <Principals><Principal id="Author"><UserId>S-1-5-21-1</UserId><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>\r\n'
            "  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><Enabled>true</Enabled></Settings>\r\n"
            '  <Actions Context="Author"><Exec><Command>C:\\SpikingTool\\client.exe</Command><WorkingDirectory>C:\\SpikingTool</WorkingDirectory></Exec></Actions>\r\n'
            "</Task>"
        )
        info = startup_task.parse_task_xml(xml_text)
        self.assertTrue(startup_task.task_starts(info, EXE))
        self.assertFalse(startup_task.task_needs_update(info, EXE, start_at_logon=True))

    def test_not_a_task(self) -> None:
        self.assertIsNone(startup_task.parse_task_xml(""))
        self.assertIsNone(startup_task.parse_task_xml("ERROR: The system cannot find the file specified."))


class TaskDecisionTests(unittest.TestCase):
    def info(self, **overrides) -> startup_task.TaskInfo:
        values = dict(command=EXE, working_directory=r"C:\SpikingTool", highest=True, logon_trigger=False, enabled=True)
        values.update(overrides)
        return startup_task.TaskInfo(**values)

    def test_paths_compare_like_windows(self) -> None:
        self.assertTrue(startup_task.same_program('"c:/spikingtool/CLIENT.EXE"', EXE))
        self.assertFalse(startup_task.same_program(r"C:\Other\client.exe", EXE))
        self.assertFalse(startup_task.same_program("", EXE))

    def test_when_the_task_is_rewritten(self) -> None:
        needs = startup_task.task_needs_update
        self.assertTrue(needs(None, EXE, start_at_logon=False))
        self.assertFalse(needs(self.info(), EXE, start_at_logon=False))
        self.assertTrue(needs(self.info(command=r"C:\Old\client.exe"), EXE, start_at_logon=False))
        self.assertTrue(needs(self.info(highest=False), EXE, start_at_logon=False))
        self.assertTrue(needs(self.info(enabled=False), EXE, start_at_logon=False))
        self.assertTrue(needs(self.info(working_directory=r"C:\Windows\System32"), EXE, start_at_logon=False))
        self.assertTrue(needs(self.info(), EXE, start_at_logon=True))
        # A trigger that is already there is left alone.
        self.assertFalse(needs(self.info(logon_trigger=True), EXE, start_at_logon=False))

    def test_ensure_creates_updates_and_leaves_alone(self) -> None:
        calls: list[list[str]] = []
        self.assertEqual(startup_task.ensure_task(EXE, start_at_logon=True, user=USER, run=runner({"/Create": (0, "SUCCESS")}, calls)), "created")
        self.assertEqual([call[0] for call in calls], ["/Query", "/Create"])
        self.assertIn("/F", calls[1])

        current = startup_task.build_task_xml(EXE, USER, start_at_logon=True)
        calls.clear()
        self.assertEqual(startup_task.ensure_task(EXE, start_at_logon=True, user=USER, run=runner({"/Query": (0, current)}, calls)), "unchanged")
        self.assertEqual([call[0] for call in calls], ["/Query"])

        moved = startup_task.build_task_xml(r"C:\Old\client.exe", USER, start_at_logon=True)
        calls.clear()
        self.assertEqual(startup_task.ensure_task(EXE, start_at_logon=False, user=USER, run=runner({"/Query": (0, moved), "/Create": (0, "SUCCESS")}, calls)), "updated")

    def test_an_existing_logon_trigger_is_kept_when_the_task_is_rewritten(self) -> None:
        written: list[str] = []

        def run(arguments: list[str]) -> tuple[int, str]:
            if arguments[0] == "/Query":
                return 0, startup_task.build_task_xml(r"C:\Old\client.exe", USER, start_at_logon=True)
            with open(arguments[arguments.index("/XML") + 1], encoding="utf-16") as xml_file:
                written.append(xml_file.read())
            return 0, "SUCCESS"

        startup_task.ensure_task(EXE, start_at_logon=False, user=USER, run=run)
        info = startup_task.parse_task_xml(written[0])
        self.assertTrue(info.logon_trigger)
        self.assertEqual(info.command, EXE)

    def test_a_refusal_is_reported(self) -> None:
        with self.assertRaises(startup_task.StartupTaskError) as raised:
            startup_task.ensure_task(EXE, start_at_logon=True, user=USER, run=runner({"/Create": (1, "ERROR: Access is denied.\r\n")}, []))
        self.assertIn("Access is denied", str(raised.exception))

    def test_starting_through_the_task(self) -> None:
        current = startup_task.build_task_xml(EXE, USER, start_at_logon=False)
        calls: list[list[str]] = []
        self.assertTrue(startup_task.start_through_task(EXE, run=runner({"/Query": (0, current), "/Run": (0, "SUCCESS")}, calls)))
        self.assertEqual(calls[-1], ["/Run", "/TN", startup_task.TASK_NAME])

        # No task, a task for another program, or a refused run: the caller elevates normally.
        calls.clear()
        self.assertFalse(startup_task.start_through_task(EXE, run=runner({}, calls)))
        self.assertFalse(startup_task.start_through_task(r"C:\Elsewhere\client.exe", run=runner({"/Query": (0, current), "/Run": (0, "")}, calls)))
        self.assertNotIn("/Run", [call[0] for call in calls])
        self.assertFalse(startup_task.start_through_task(EXE, run=runner({"/Query": (0, current), "/Run": (1, "denied")}, calls)))


class WakeSetupTests(unittest.TestCase):
    def report(self, **overrides) -> dict:
        values = dict(adapter="Ethernet (Intel I225-V)", wired=True, magic_packet="Enabled", fast_startup=False, changes=[], errors=[])
        values.update(overrides)
        return values

    def test_ready(self) -> None:
        setup = wake_setup.summarise(self.report(changes=["switched on Wake on Magic Packet", "switched off Fast Startup"]))
        self.assertTrue(setup.ok)
        self.assertEqual(setup.changes, ("switched on Wake on Magic Packet", "switched off Fast Startup"))
        self.assertEqual(setup.adapter, "Ethernet (Intel I225-V)")

    def test_what_cannot_be_fixed_is_named(self) -> None:
        self.assertIn("Wi-Fi", wake_setup.summarise(self.report(wired=False)).problem)
        self.assertIn("does not support", wake_setup.summarise(self.report(magic_packet="Unsupported")).problem)
        self.assertIn("not switched on", wake_setup.summarise(self.report(magic_packet="Disabled")).problem)
        self.assertIn("Fast Startup is still on", wake_setup.summarise(self.report(fast_startup=True)).problem)
        self.assertIn("no network adapter", wake_setup.summarise(self.report(adapter="", errors=["no network adapter with address aa:bb was found"])).problem)

    def test_an_error_is_not_reported_twice(self) -> None:
        problem = wake_setup.summarise(self.report(magic_packet="Disabled", fast_startup=True, errors=["could not switch on Wake on Magic Packet: denied", "could not switch off Fast Startup: denied"])).problem
        self.assertEqual(problem.count("Magic Packet"), 1)
        self.assertEqual(problem.count("Fast Startup"), 1)

    def test_powershell_quirks(self) -> None:
        # A one-item list arrives as a bare string, and text may precede the JSON.
        setup = wake_setup.summarise(self.report(changes="switched off Fast Startup", errors=""))
        self.assertEqual(setup.changes, ("switched off Fast Startup",))
        self.assertTrue(setup.ok)
        parsed = wake_setup.parse_report('WARNING: something\r\n{"adapter":"Ethernet (x)","wired":true,"magic_packet":"Enabled","fast_startup":false,"changes":[],"errors":[]}\r\n')
        self.assertTrue(wake_setup.summarise(parsed).ok)
        self.assertIsNone(wake_setup.parse_report("nothing useful"))
        self.assertFalse(wake_setup.summarise(None).ok)
        self.assertLessEqual(len(wake_setup.summarise(self.report(errors=["x" * 500])).problem), wake_setup.MAX_PROBLEM_LENGTH)


class HpBiosTests(unittest.TestCase):
    # What a ProDesk 400 G4/G6 mini reports: wake is one setting with several "on" values.
    G6 = [
        {"name": "Wake On LAN", "current": "Disabled", "possible": ["Disabled", "Boot to Network", "Boot to Hard Drive", "Boot to Normal Boot Order"]},
        {"name": "S5 Maximum Power Savings", "current": "Enable", "possible": ["Disable", "Enable"]},
    ]

    def bios(self, settings, **overrides) -> dict:
        values = {"available": True, "password": False, "settings": settings, "error": ""}
        values.update(overrides)
        return values

    def test_plan_for_a_prodesk_mini(self) -> None:
        self.assertEqual(wake_setup.plan_bios_changes(self.G6), [("Wake On LAN", "Boot to Hard Drive"), ("S5 Maximum Power Savings", "Disable")])

    def test_settings_that_are_fine_are_left_alone(self) -> None:
        fine = [
            {"name": "Wake On LAN", "current": "Boot to Network", "possible": ["Disabled", "Boot to Network", "Boot to Hard Drive"]},
            {"name": "S5 Maximum Power Savings", "current": "Disable", "possible": ["Disable", "Enable"]},
            {"name": "Some Other Setting", "current": "Disable", "possible": ["Disable", "Enable"]},
        ]
        self.assertEqual(wake_setup.plan_bios_changes(fine), [])
        self.assertEqual(wake_setup.plan_bios_changes(None), [])

    def test_older_names_and_the_starred_value_text(self) -> None:
        older = [
            {"name": "S5 Wake on LAN", "current": "", "possible": [], "value": "Enable, *Disable"},
            {"name": "Deep Sleep", "current": "", "possible": "", "value": "*On, Off"},
        ]
        self.assertEqual(wake_setup.plan_bios_changes(older), [("S5 Wake on LAN", "Enable"), ("Deep Sleep", "Off")])
        # A value this code does not know is not guessed at.
        self.assertEqual(wake_setup.plan_bios_changes([{"name": "Wake On LAN", "current": "Disabled", "possible": ["Disabled", "Something New"]}]), [])

    def test_outcome(self) -> None:
        applied: list = []

        def apply(plan):
            applied.append(plan)
            return {"results": [{"name": "Wake On LAN", "value": "Boot to Hard Drive", "code": 0}, {"name": "S5 Maximum Power Savings", "value": "Disable", "code": 6}]}

        changes, problems, read = wake_setup.bios_outcome(self.bios(self.G6), apply)
        self.assertEqual(len(applied), 1)
        self.assertIn("after the next restart", changes[0])
        self.assertIn("access denied", problems[0])
        self.assertEqual(read, "Wake On LAN = Disabled, S5 Maximum Power Savings = Enable")

    def test_fine_is_only_said_when_a_wake_setting_was_really_seen(self) -> None:
        def never(_plan):
            raise AssertionError("must not be called")

        # Nothing read, or only a side setting: not "fine".
        self.assertIn("no Wake-on-LAN setting", wake_setup.bios_outcome(self.bios([]), never)[1][0])
        side_only = [{"name": "S5 Maximum Power Savings", "current": "Disable", "possible": ["Disable", "Enable"]}]
        self.assertIn("no Wake-on-LAN setting", wake_setup.bios_outcome(self.bios(side_only), never)[1][0])
        # A name this code has no rule for is listed, not taken for the wake switch.
        odd = [{"name": "Wake on LAN Power-on Password Policy", "current": "Bypass", "possible": ["Bypass", "Enforce"]}]
        changes, problems, read = wake_setup.bios_outcome(self.bios(odd), never)
        self.assertEqual((changes, read), ([], "Wake on LAN Power-on Password Policy = Bypass"))
        self.assertIn("no Wake-on-LAN setting", problems[0])
        # Off, but with choices this code does not know: reported, not passed over.
        unknown = [{"name": "Wake On LAN", "current": "Disabled", "possible": ["Disabled", "Something New"]}]
        self.assertIn("could not be set automatically", wake_setup.bios_outcome(self.bios(unknown), never)[1][0])
        # Really fine: the values are given back for the log.
        good = [
            {"name": "Wake On LAN", "current": "Boot to Hard Drive", "possible": ["Disabled", "Boot to Network", "Boot to Hard Drive"]},
            {"name": "S5 Maximum Power Savings", "current": "Disable", "possible": ["Disable", "Enable"]},
        ]
        self.assertEqual(wake_setup.bios_outcome(self.bios(good), never), ([], [], "Wake On LAN = Boot to Hard Drive, S5 Maximum Power Savings = Disable"))
        # One setting arrives as a bare object.
        self.assertEqual(wake_setup.bios_outcome(self.bios(good[0]), never)[1], [])

    def test_nothing_is_tried_without_need_or_against_a_password(self) -> None:
        def never(_plan):
            raise AssertionError("must not be called")

        self.assertEqual(wake_setup.bios_outcome(None, never), ([], [], ""))  # not an HP
        changes, problems, _read = wake_setup.bios_outcome(self.bios(self.G6, password=True), never)
        self.assertEqual(changes, [])
        self.assertIn("setup password", problems[0])
        self.assertIn("could not be read", wake_setup.bios_outcome(self.bios([], available=False, error="Invalid namespace"), never)[1][0])

    def test_the_whole_check_with_a_stand_in_for_powershell(self) -> None:
        calls: list[dict] = []
        report = {"adapter": "Ethernet (Intel I219-LM)", "wired": True, "magic_packet": "Enabled", "fast_startup": False, "changes": ["switched off Fast Startup"], "errors": [], "bios": self.bios(self.G6)}

        def run(_script, env):
            calls.append(env)
            if "SPIKING_TOOL_WAKE_MAC" in env:
                return report, ""
            # One change comes back as a bare object, the way PowerShell writes a one-item list.
            return {"results": {"name": "Wake On LAN", "value": "Boot to Hard Drive", "code": 0}}, ""

        setup = wake_setup.ensure_wake_on_lan("aa:bb:cc:dd:ee:01", run=run)
        self.assertEqual(calls[0], {"SPIKING_TOOL_WAKE_MAC": "aa:bb:cc:dd:ee:01"})
        self.assertIn('"Boot to Hard Drive"', calls[1]["SPIKING_TOOL_BIOS_CHANGES"])
        self.assertEqual(len(setup.changes), 2)
        self.assertEqual(setup.bios_read, "Wake On LAN = Disabled, S5 Maximum Power Savings = Enable")
        self.assertIn("S5 Maximum Power Savings", setup.problem)  # no answer for the second change
        self.assertFalse(wake_setup.ensure_wake_on_lan("aa", run=lambda _script, _env: (None, "exit code 1")).ok)


class FakeSignIn:
    """Stands in for the Windows side of automatic sign-in."""

    def __init__(self, state: auto_signin.SignInState, *, accepts: str = "secret") -> None:
        self.state = state
        self.accepts = accepts
        self.calls: list[str] = []

    def has_blank_password(self, user, domain):
        self.calls.append("blank?")
        return self.accepts == ""

    def enable_without_password(self, user, domain):
        self.calls.append("enable-blank")
        self.state = auto_signin.SignInState(enabled=True, user=user, domain=domain, password_stored=True, registry_password=True)

    def current_user(self):
        return "sot", "HOLD-PC"

    def read_state(self):
        return self.state

    def check_password(self, user, domain, password):
        self.calls.append("check")
        return "" if password == self.accepts else "error 1326: The user name or password is incorrect."

    def enable(self, user, domain, password):
        self.calls.append("enable")
        self.state = auto_signin.SignInState(enabled=True, user=user, domain=domain, password_stored=True)


class AutoSignInTests(unittest.TestCase):
    ON = auto_signin.SignInState(enabled=True, user="sot", domain="HOLD-PC", password_stored=True)
    OFF = auto_signin.SignInState()

    def test_review(self) -> None:
        self.assertEqual(auto_signin.review(self.ON, "SOT"), "")
        self.assertEqual(auto_signin.review(auto_signin.SignInState(enabled=True, user=r"HOLD-PC\sot"), "sot"), "")
        self.assertIn("does not sign in by itself", auto_signin.review(self.OFF, "sot"))
        self.assertIn("as admin by itself, not as sot", auto_signin.review(auto_signin.SignInState(enabled=True, user="admin"), "sot"))
        self.assertIn("no password", auto_signin.review(auto_signin.SignInState(enabled=True, user="sot", password_stored=False), "sot"))

    def test_already_on_changes_nothing(self) -> None:
        api = FakeSignIn(self.ON)
        result = auto_signin.ensure_auto_signin(api=api)
        self.assertTrue(result.ok)
        self.assertEqual((result.changes, api.calls), ((), []))

    def test_an_account_without_a_password_needs_nothing_from_the_user(self) -> None:
        api = FakeSignIn(self.OFF, accepts="")
        result = auto_signin.ensure_auto_signin(api=api)
        self.assertTrue(result.ok)
        self.assertEqual(api.calls, ["blank?", "enable-blank"])
        self.assertIn("has no password", result.changes[0])
        self.assertFalse(result.password_consumed)
        # Next start: nothing left to do, and Windows is not asked about the password again.
        api.calls.clear()
        self.assertTrue(auto_signin.ensure_auto_signin(api=api).ok)
        self.assertEqual(api.calls, [])

    def test_windows_undoing_the_passwordless_setup_is_reported(self) -> None:
        undone = auto_signin.SignInState(enabled=False, user="sot", domain="HOLD-PC", password_stored=True, registry_password=True)
        api = FakeSignIn(undone, accepts="")
        result = auto_signin.ensure_auto_signin(api=api)
        self.assertEqual(api.calls, ["blank?", "enable-blank"])
        self.assertIn("switched automatic sign-in off again", result.problem)
        self.assertLessEqual(len(result.problem), auto_signin.MAX_PROBLEM_LENGTH)

    def test_off_without_a_password_says_what_to_do(self) -> None:
        api = FakeSignIn(self.OFF)
        result = auto_signin.ensure_auto_signin(api=api)
        self.assertEqual(api.calls, ["blank?"])
        self.assertIn("windows_password", result.problem)
        self.assertFalse(result.password_consumed)
        self.assertLessEqual(len(result.problem), auto_signin.MAX_PROBLEM_LENGTH)

    def test_a_password_switches_it_on(self) -> None:
        api = FakeSignIn(self.OFF)
        result = auto_signin.ensure_auto_signin("secret", api=api)
        self.assertTrue(result.ok)
        self.assertTrue(result.password_consumed)
        self.assertEqual(api.calls, ["check", "enable"])
        self.assertIn(r"HOLD-PC\sot", result.changes[0])
        self.assertNotIn("secret", result.changes[0])

    def test_a_wrong_password_is_never_stored(self) -> None:
        api = FakeSignIn(self.OFF)
        result = auto_signin.ensure_auto_signin("wrong", api=api)
        self.assertEqual(api.calls, ["check"])
        self.assertIn("not accepted", result.problem)
        self.assertTrue(result.password_consumed)
        self.assertNotIn("wrong", result.problem)
        # Sign-in that already works stays untouched and is not reported as broken.
        api = FakeSignIn(self.ON)
        with self.assertLogs("spiking_tool.auto_signin", level="WARNING") as logs:
            result = auto_signin.ensure_auto_signin("wrong", api=api)
        self.assertTrue(result.ok)
        self.assertEqual(api.calls, ["check"])
        self.assertNotIn("wrong", logs.output[0])

    def test_a_failing_windows_call_is_a_problem_not_a_crash(self) -> None:
        class Broken(FakeSignIn):
            def enable(self, user, domain, password):
                raise OSError("LsaStorePrivateData failed (Windows error 5)")

        result = auto_signin.ensure_auto_signin("secret", api=Broken(self.OFF))
        self.assertIn("Windows error 5", result.problem)
        self.assertTrue(result.password_consumed)


class ConsoleSessionTests(unittest.TestCase):
    def keeper(self, state, *, reconnect=lambda session: (True, ""), restored=None):
        self.reconnected: list[int] = []
        self.state = state

        def do_reconnect(session: int):
            self.reconnected.append(session)
            return reconnect(session)

        return console_session.ConsoleSessionKeeper(on_restored=restored, read_state=lambda: self.state, read_session=lambda: 3, reconnect=do_reconnect)

    def test_an_active_session_is_left_alone(self) -> None:
        self.assertEqual(self.keeper(console_session.WTS_ACTIVE).check_once(), "ok")
        self.assertEqual(self.reconnected, [])
        self.assertEqual(self.keeper(None).check_once(), "unknown")

    def test_a_disconnected_session_goes_back_to_the_console(self) -> None:
        told: list[str] = []
        keeper = self.keeper(console_session.WTS_DISCONNECTED, restored=lambda: told.append("restored"))
        # The first look only notes it: a session reads "disconnected" for a moment while
        # Remote Desktop is still connecting.
        self.assertEqual(keeper.check_once(), "pending")
        self.assertEqual(keeper.next_wait("pending"), console_session.CONFIRM_SECONDS)
        self.assertEqual(self.reconnected, [])
        self.assertEqual(keeper.check_once(), "restored")
        self.assertEqual((self.reconnected, told), ([3], ["restored"]))

    def test_a_session_that_was_only_changing_hands_is_left_alone(self) -> None:
        keeper = self.keeper(console_session.WTS_DISCONNECTED)
        self.assertEqual(keeper.check_once(), "pending")
        self.state = console_session.WTS_ACTIVE  # Remote Desktop finished connecting
        self.assertEqual(keeper.check_once(), "ok")
        self.state = console_session.WTS_DISCONNECTED
        self.assertEqual(keeper.check_once(), "pending")
        self.assertEqual(self.reconnected, [])

    def test_a_failed_hand_back_is_retried_soon_and_does_not_raise(self) -> None:
        told: list[str] = []
        answers = [(False, "Error [6]:The handle is invalid."), (False, "Error [6]:The handle is invalid."), (True, "")]
        keeper = self.keeper(console_session.WTS_DISCONNECTED, reconnect=lambda session: answers.pop(0), restored=lambda: told.append("x"))
        self.assertEqual(keeper.check_once(), "pending")
        with self.assertLogs("spiking_tool.console_session", level="WARNING") as logs:
            self.assertEqual(keeper.check_once(), "failed")
        self.assertIn("handle is invalid", logs.output[0])
        self.assertEqual(keeper.next_wait("failed"), console_session.RETRY_SECONDS)
        self.assertEqual(keeper.check_once(), "failed")  # the second failure in a row is not logged again
        self.assertEqual(keeper.next_wait("failed"), console_session.RETRY_SECONDS * 2)
        self.assertEqual(told, [])
        with self.assertLogs("spiking_tool.console_session", level="INFO") as logs:
            self.assertEqual(keeper.check_once(), "restored")
        self.assertIn("after 2 failed tries", logs.output[0])
        self.assertEqual((told, self.reconnected), (["x"], [3, 3, 3]))
        self.assertEqual(keeper.next_wait("restored"), console_session.POLL_SECONDS)

        def explode(_session):
            raise OSError("tscon.exe not found")

        keeper = self.keeper(console_session.WTS_DISCONNECTED, reconnect=explode)
        keeper.check_once()
        with self.assertLogs("spiking_tool.console_session", level="WARNING"):
            self.assertEqual(keeper.check_once(), "failed")
        for _ in range(12):
            keeper._failures += 1
        self.assertEqual(keeper.next_wait("failed"), console_session.MAX_RETRY_SECONDS)


SETTINGS = """<?xml version='1.0' encoding='utf-8'?>
<vdd_settings>
    <monitors>
        <count>{count}</count>
    </monitors>
    <resolutions>
        <resolution>
            <width>{width}</width>
            <height>{height}</height>
            <refresh_rate>30</refresh_rate>
        </resolution>
    </resolutions>
</vdd_settings>"""

DEVICE_OK = {"instance_id": r"ROOT\DISPLAY\0000", "name": "Virtual Display Driver", "status": "OK", "code": 0, "problem": "CM_PROB_NONE"}
DEVICE_OFF = dict(DEVICE_OK, status="Error", code=22, problem="CM_PROB_DISABLED")
VIRTUAL = Screen(device=r"\\.\DISPLAY5", adapter="Virtual Display Driver", monitor="Generic Monitor", monitor_id=r"MONITOR\MTT1337\{x}", primary=True, width=1920, height=1080)
REAL = Screen(device=r"\\.\DISPLAY1", adapter="Intel(R) UHD Graphics 630", monitor="Generic PnP Monitor", monitor_id=r"MONITOR\HPN360C\{y}", primary=True, width=2560, height=1440)


class VirtualDisplayTests(unittest.TestCase):
    primary_fails = False

    def run_setup(self, answers: dict, *, screens=(VIRTUAL,), remote=False, fetch=None, fixes=()):
        """ensure_virtual_display with stand-ins; ``answers`` maps a script action to its report."""
        self.actions: list[str] = []
        self.resized: list[tuple] = []
        self.made_primary: list[str] = []
        screens = list(screens)
        self.screens = screens

        def run(_script, env):
            action = env["SPIKING_TOOL_VDD_ACTION"]
            self.actions.append(action)
            answer = answers.get(action, answers["status"])
            return (answer, "") if answer is not None else (None, "exit code 1")

        def resize(device, width, height):
            self.resized.append((device, width, height))
            return ""

        def make_primary(device):
            self.made_primary.append(device)
            if self.primary_fails:
                return "Windows refused the new position (code -1)"
            screens[:] = [Screen(s.device, s.adapter, s.monitor, s.monitor_id, s.device == device, s.width, s.height) for s in screens]
            return ""

        def no_download(_work_dir):
            raise AssertionError("must not download")

        return virtual_display.ensure_virtual_display(
            "work",
            remote_session=remote,
            run=run,
            fetch=fetch or no_download,
            fix_settings=lambda _path: list(fixes),
            read=lambda: list(screens),
            resize=resize,
            make_primary=make_primary,
            sleep=lambda _seconds: None,
        )

    def report(self, *devices, **extra) -> dict:
        return {"devices": list(devices), "settings_path": r"C:\VirtualDisplayDriver\vdd_settings.xml", "changes": [], "errors": [], "output": "", "reboot": False, **extra}

    def test_everything_in_place_changes_nothing(self) -> None:
        result = self.run_setup({"status": self.report(DEVICE_OK)})
        self.assertTrue(result.ok)
        self.assertEqual((result.changes, self.actions, self.resized), ((), ["status"], []))

    def test_a_missing_driver_is_installed(self) -> None:
        fetched: list[str] = []

        def fetch(work_dir):
            fetched.append(work_dir)
            return "work/vdd"

        answers = {"status": self.report(), "install": self.report(DEVICE_OK, output="exit code 0 Device and driver installed")}
        result = self.run_setup(answers, fetch=fetch)
        self.assertTrue(result.ok)
        self.assertEqual((self.actions, fetched), (["status", "install"], ["work"]))
        self.assertIn("installed the Virtual Display Driver 25.7.23", result.changes[0])
        self.assertIn("NefCon: exit code 0", result.notes[0])

    def test_a_failed_download_or_install_is_a_problem(self) -> None:
        def offline(_work_dir):
            raise OSError("no route to host")

        result = self.run_setup({"status": self.report()}, fetch=offline)
        self.assertIn("could not be downloaded", result.problem)
        self.assertEqual(self.actions, ["status"])
        answers = {"status": self.report(), "install": self.report(errors=["NefCon could not install the driver (exit code 1)"])}
        result = self.run_setup(answers, fetch=lambda _work_dir: "work/vdd")
        self.assertIn("exit code 1", result.problem)

    def test_a_disabled_device_is_switched_on(self) -> None:
        result = self.run_setup({"status": self.report(DEVICE_OFF), "enable": self.report(DEVICE_OK)})
        self.assertTrue(result.ok)
        self.assertEqual(self.actions, ["status", "enable"])
        self.assertEqual(result.changes, ("switched the virtual display device on",))
        # One PowerShell quirk: a single device comes back as a bare object, not a list.
        result = self.run_setup({"status": {**self.report(), "devices": DEVICE_OFF}, "enable": {**self.report(), "devices": DEVICE_OK}})
        self.assertTrue(result.ok)

    def test_a_device_that_stays_broken_is_a_problem(self) -> None:
        broken = dict(DEVICE_OK, status="Error", code=31, problem="CM_PROB_FAILED_ADD")
        result = self.run_setup({"status": self.report(broken), "restart": self.report(broken)})
        self.assertEqual(self.actions, ["status", "restart"])
        self.assertIn("CM_PROB_FAILED_ADD", result.problem)

    def test_settings_fixes_restart_the_device(self) -> None:
        result = self.run_setup({"status": self.report(DEVICE_OK)}, fixes=["set the number of virtual monitors to 1"])
        self.assertTrue(result.ok)
        self.assertEqual(self.actions, ["status", "restart"])
        self.assertIn("number of virtual monitors", result.changes[0])

    def test_the_virtual_screen_is_brought_to_1080p(self) -> None:
        small = Screen(device=r"\\.\DISPLAY5", adapter="Virtual Display Driver", primary=True, width=800, height=600)
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=[small])
        self.assertTrue(result.ok)
        self.assertEqual(self.resized, [(r"\\.\DISPLAY5", 1920, 1080)])
        self.assertIn("from 800x600 to 1920x1080", result.changes[0])

    def test_the_virtual_screen_becomes_the_main_display(self) -> None:
        # What a PC without a monitor shows: the graphics card's own 1024x768 screen is main.
        ghost = Screen(device=r"\\.\DISPLAY1", adapter="Intel(R) UHD Graphics 630", primary=True, width=1024, height=768)
        second = Screen(device=r"\\.\DISPLAY5", adapter="Virtual Display Driver", primary=False, width=1920, height=1080)
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=[ghost, second])
        self.assertTrue(result.ok)
        self.assertEqual(self.made_primary, [r"\\.\DISPLAY5"])
        self.assertIn("made the virtual screen the main display", result.changes[0])
        self.assertIn("Intel(R) UHD Graphics 630 1024x768 (main)", result.changes[0])
        self.assertIn("Virtual Display Driver 1920x1080 (main)", result.notes[0])
        # Already the main display: nothing to do.
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=self.screens)
        self.assertEqual((result.changes, self.made_primary), ((), []))

    def test_the_layout_is_left_alone_while_the_game_runs(self) -> None:
        ghost = Screen(device=r"\\.\DISPLAY1", adapter="Intel(R) UHD Graphics 630", primary=True, width=1024, height=768)
        second = Screen(device=r"\\.\DISPLAY5", adapter="Virtual Display Driver", primary=False, width=800, height=600)
        result = virtual_display.check_screens(lambda: [ghost, second], lambda *_: self.fail("resized"), lambda _device: self.fail("moved"), change_layout=False)
        self.assertTrue(result.ok)
        self.assertEqual(result.changes, ())
        self.assertIn("once the game is closed", result.notes[0])

    def test_a_main_display_that_cannot_be_changed_is_a_problem(self) -> None:
        self.primary_fails = True
        ghost = Screen(device=r"\\.\DISPLAY1", adapter="Intel(R) UHD Graphics 630", primary=True, width=1024, height=768)
        second = Screen(device=r"\\.\DISPLAY5", adapter="Virtual Display Driver", primary=False, width=1920, height=1080)
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=[ghost, second])
        self.assertIn("not the main display", result.problem)

    def test_no_virtual_screen(self) -> None:
        # Nothing on screen at all: the driver is there but gives no picture.
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=[])
        self.assertIn("no screen", result.problem)
        # A real monitor is attached: capture works without the virtual screen.
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=[REAL])
        self.assertTrue(result.ok)
        self.assertIn("Intel(R) UHD Graphics 630 2560x1440 (main)", result.notes[0])
        self.assertEqual(self.resized, [])

    def test_remote_desktop_postpones_the_screen_check(self) -> None:
        result = self.run_setup({"status": self.report(DEVICE_OK)}, screens=[], remote=True)
        self.assertTrue(result.ok)
        self.assertIn("Remote Desktop", result.notes[0])

    def test_a_check_that_cannot_run_is_a_problem(self) -> None:
        self.assertIn("gave no answer", self.run_setup({"status": None}).problem)

    def test_settings_file_fixes(self) -> None:
        text, fixes = virtual_display.plan_settings_fixes(SETTINGS.format(count=1, width=1920, height=1080))
        self.assertEqual(fixes, [])
        text, fixes = virtual_display.plan_settings_fixes(SETTINGS.format(count=0, width=800, height=600))
        self.assertEqual(len(fixes), 2)
        self.assertIn("<count>1</count>", text)
        self.assertEqual(virtual_display.plan_settings_fixes(text), (text, []))  # fixing twice changes nothing more
        self.assertIn("<width>800</width>", text)
        self.assertEqual(text.count("<resolution>"), text.count("</resolution>"))
        # A file without the sections is left alone.
        self.assertEqual(virtual_display.plan_settings_fixes("<vdd_settings></vdd_settings>")[1], [])

    def test_a_download_with_the_wrong_checksum_is_refused(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                virtual_display.fetch_packages(folder, download=lambda _url: b"not the driver")

    def test_virtual_screens_are_recognised(self) -> None:
        self.assertTrue(VIRTUAL.is_virtual)
        self.assertTrue(Screen(device="d", adapter="Something", monitor_id=r"MONITOR\MTT1337\{x}").is_virtual)
        self.assertFalse(REAL.is_virtual)



class FakeOutput:
    def __init__(self, muted: bool = False, error: str = "") -> None:
        self.muted = muted
        self.error = error

    def is_muted(self) -> bool:
        if self.error:
            raise OSError(self.error)
        return self.muted

    def mute(self) -> None:
        self.muted = True


class AudioMuteTests(unittest.TestCase):
    def mute(self, outputs):
        return audio_mute.mute_outputs(lambda: contextlib.nullcontext(outputs))

    def test_every_audible_output_is_muted(self) -> None:
        outputs = [FakeOutput(), FakeOutput(muted=True), FakeOutput()]
        result = self.mute(outputs)
        self.assertEqual((result.total, result.muted, result.errors), (3, 2, []))
        self.assertTrue(all(output.muted for output in outputs))
        again = self.mute(outputs)
        self.assertEqual((again.total, again.muted), (3, 0))
        self.assertTrue(again.ok)

    def test_one_broken_output_does_not_keep_the_others_audible(self) -> None:
        outputs = [FakeOutput(error="Reading the mute of an audio output failed (0x80070005)"), FakeOutput()]
        result = self.mute(outputs)
        self.assertEqual((result.total, result.muted), (2, 1))
        self.assertEqual(result.errors, ["Reading the mute of an audio output failed (0x80070005)"])
        self.assertTrue(outputs[1].muted)

    def test_failing_to_reach_windows_audio_is_reported_not_raised(self) -> None:
        @contextlib.contextmanager
        def broken():
            raise OSError("The Windows audio devices could not be opened (0x80040154)")
            yield []  # pylint: disable=unreachable

        result = audio_mute.mute_outputs(broken)
        self.assertFalse(result.ok)
        self.assertIn("could not be opened", result.errors[0])

    def test_interface_ids_are_laid_out_the_windows_way(self) -> None:
        guid = audio_mute._guid("5CDF2C82-841E-4546-9722-0CF74078229A")
        self.assertEqual((guid.Data1, guid.Data2, guid.Data3, bytes(guid.Data4).hex()), (0x5CDF2C82, 0x841E, 0x4546, "97220cf74078229a"))



def api_release(tag: str, *, prerelease: bool = True, draft: bool = False, assets=None, published: str = "") -> dict:
    if assets is None:
        assets = [{"name": "client.exe", "browser_download_url": f"https://example.invalid/{tag}/client.exe", "size": 40_000_000, "digest": "sha256:" + "AB" * 32}]
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft, "assets": assets, "published_at": published}


class UpdateTests(unittest.TestCase):
    RUNNING = "11" * 32
    OTHER = "22" * 32

    def decide(self, release: Release, *, running: str = "2026.51.3", last: Attempt = Attempt()):
        return client_update.decide(release, running=running, last=last)

    def test_a_release_is_read_from_the_github_answer(self) -> None:
        release = client_update.parse_release(api_release("2026.51.1"))
        self.assertEqual(release, Release(tag="2026.51.1", url="https://example.invalid/2026.51.1/client.exe", size=40_000_000, sha256="ab" * 32, prerelease=True))
        self.assertIsNone(client_update.parse_release(api_release("2026.51", draft=True)))
        self.assertIsNone(client_update.parse_release(api_release("2026.51", assets=[{"name": "notes.txt", "browser_download_url": "x"}])))
        # An answer without size or digest still gives a release; the download check is then weaker.
        bare = client_update.parse_release(api_release("2026.51", assets=[{"name": "Client.exe", "browser_download_url": "u"}]))
        self.assertEqual((bare.size, bare.sha256), (0, ""))

    def test_versions_are_ordered_as_numbers_not_as_text(self) -> None:
        in_order = ["3.5.2", "3.6.0", "3.10", "2026.51", "2026.51.2", "2026.51.9", "2026.51.10", "v2026.52", "2027.1"]
        for older, newer in zip(in_order, in_order[1:]):
            self.assertTrue(client_update.is_newer_version(newer, older), f"{newer} should be newer than {older}")
            self.assertFalse(client_update.is_newer_version(older, newer), f"{older} should not be newer than {newer}")
        self.assertFalse(client_update.is_newer_version("2026.51", "2026.51.0"))
        self.assertFalse(client_update.is_newer_version("2026.51.4", "2026.51.4"))
        for not_a_version in ("nightly", "3.6.0-test9", "2026.51.", ""):
            self.assertIsNone(client_update.is_newer_version(not_a_version, "2026.51"))

    def test_the_release_with_the_highest_version_is_taken_whatever_the_order(self) -> None:
        # GitHub's list is not in order of version: this is how 3.6.0-test9 came to stand before test12.
        releases = [api_release(tag) for tag in ("3.6.0-test9", "3.6.0-test12", "2026.51.9", "2026.51.2", "2026.51.10", "2026.51", "3.5.2")]
        self.assertEqual(client_update.highest_release(releases).tag, "2026.51.10")
        # A draft, or a release whose client.exe is not there yet, does not count.
        unfinished = [api_release("2026.52", draft=True), api_release("2026.51.11", assets=[])]
        self.assertEqual(client_update.highest_release(unfinished + releases).tag, "2026.51.10")
        self.assertIsNone(client_update.highest_release([api_release("3.6.0-test9")]))
        self.assertIsNone(client_update.highest_release({"message": "rate limited"}))

    def test_only_a_higher_version_is_installed(self) -> None:
        self.assertTrue(self.decide(Release("2026.51.4", "u"))[0])
        self.assertTrue(self.decide(Release("2026.51.10", "u"))[0])
        self.assertTrue(self.decide(Release("2026.52", "u"))[0])
        self.assertTrue(self.decide(Release("2026.51", "u"), running="3.6.0")[0])  # from the old numbers to the new ones
        self.assertFalse(self.decide(Release("2026.51.3", "u"))[0])
        # Never back to an older build, which is what happened with 3.6.0-test12 and test9.
        self.assertFalse(self.decide(Release("2026.51.2", "u"))[0])
        self.assertFalse(self.decide(Release("3.5.2", "u"))[0])
        update, why = self.decide(Release("3.6.0-test9", "u"))
        self.assertFalse(update)
        self.assertIn("cannot compare", why)

    def test_an_update_that_did_not_work_is_not_tried_again_for_the_same_release(self) -> None:
        failed = Attempt("2026.51.4")  # it was started, and this PC still runs 2026.51.3
        update, why = self.decide(Release("2026.51.4", "u"), last=failed)
        self.assertFalse(update)
        self.assertIn("did not work last time", why)
        self.assertTrue(self.decide(Release("2026.51.5", "u"), last=failed)[0])

    def test_a_download_is_checked_against_the_release(self) -> None:
        release = Release("3.6.1", "u", size=40_000_000, sha256=self.OTHER)
        self.assertEqual(client_update.check_download(release, 40_000_000, self.OTHER), "")
        self.assertIn("bytes", client_update.check_download(release, 39_999_999, self.OTHER))
        self.assertIn("SHA-256", client_update.check_download(release, 40_000_000, self.RUNNING))
        self.assertIn("only", client_update.check_download(Release("3.6.1", "u"), 1_000, self.OTHER))
        self.assertEqual(client_update.check_download(Release("3.6.1", "u"), 40_000_000, self.OTHER), "")

    def test_the_note_of_the_last_update_survives_a_broken_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "last_update.json")
            self.assertEqual(client_update.read_attempt(path), Attempt())
            client_update.write_attempt(path, Attempt("3.6.1"))
            self.assertEqual(client_update.read_attempt(path), Attempt("3.6.1"))
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("[not what was written")
            self.assertEqual(client_update.read_attempt(path), Attempt())

    def test_what_the_swap_did_reaches_the_client_log_once(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "update.log"), "w", encoding="utf-8-sig") as handle:
                handle.write("2026-12-20 19:00:00 Updating C:\\SpikingTool\\client.exe\n2026-12-20 19:00:05 The update failed, the old client stays: access denied\n")
            with self.assertLogs("spiking_tool.client_update", level="INFO") as logged:
                client_update.report_last_update(folder)
            self.assertEqual([record.levelname for record in logged.records], ["INFO", "ERROR"])
            self.assertIn("access denied", logged.records[1].getMessage())
            client_update.report_last_update(folder)  # nothing left to report
            self.assertFalse(os.path.exists(os.path.join(folder, "update.log")))


def write_file(folder: str, name: str, content: bytes) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def read_file(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


class BundledTemplateTests(unittest.TestCase):
    def test_a_pc_without_templates_gets_all_of_them(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            packed, local = os.path.join(folder, "packed"), os.path.join(folder, "client", "img")
            write_file(packed, "start_screen.png", b"start")
            write_file(packed, "accept_invite.png", b"invite")
            self.assertEqual(bundled_templates.unpack_templates(packed, local), ["accept_invite.png", "start_screen.png"])
            self.assertEqual(read_file(os.path.join(local, "start_screen.png")), b"start")
            self.assertEqual(sorted(os.listdir(local)), ["accept_invite.png", "start_screen.png"])

    def test_the_build_replaces_an_older_template_and_leaves_the_rest_alone(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            packed, local = os.path.join(folder, "packed"), os.path.join(folder, "img")
            write_file(packed, "start_screen.png", b"new crop")
            write_file(packed, "sail_screen.png", b"sail")
            write_file(local, "start_screen.png", b"old crop")
            same = write_file(local, "sail_screen.png", b"sail")
            os.utime(same, (1_000_000, 1_000_000))
            write_file(local, "error_continue.png", b"only on this pc")
            self.assertEqual(bundled_templates.unpack_templates(packed, local), ["start_screen.png"])
            self.assertEqual(read_file(os.path.join(local, "start_screen.png")), b"new crop")
            self.assertEqual(os.path.getmtime(same), 1_000_000)
            self.assertEqual(read_file(os.path.join(local, "error_continue.png")), b"only on this pc")
            self.assertEqual(sorted(os.listdir(local)), ["error_continue.png", "sail_screen.png", "start_screen.png"])

    def test_a_folder_that_cannot_be_written_does_not_stop_the_client(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            packed = os.path.join(folder, "packed")
            write_file(packed, "start_screen.png", b"start")
            in_the_way = write_file(folder, "img", b"a file where the folder should be")
            with self.assertLogs(bundled_templates.logger, "WARNING"):
                self.assertEqual(bundled_templates.unpack_templates(packed, in_the_way), [])


if __name__ == "__main__":
    unittest.main()
