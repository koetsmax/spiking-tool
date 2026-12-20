"""Client start-up pieces that are plain Python: the startup task and the Wake-on-LAN verdict."""

from __future__ import annotations

import unittest

from spiking_tool import startup_task, wake_setup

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

        changes, problems = wake_setup.bios_outcome(self.bios(self.G6), apply)
        self.assertEqual(len(applied), 1)
        self.assertIn("after the next restart", changes[0])
        self.assertIn("access denied", problems[0])

    def test_nothing_is_tried_without_need_or_against_a_password(self) -> None:
        def never(_plan):
            raise AssertionError("must not be called")

        self.assertEqual(wake_setup.bios_outcome(None, never), ([], []))  # not an HP
        self.assertEqual(wake_setup.bios_outcome(self.bios([]), never), ([], []))
        changes, problems = wake_setup.bios_outcome(self.bios(self.G6, password=True), never)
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
        self.assertTrue(setup.bios_checked)
        self.assertIn("S5 Maximum Power Savings", setup.problem)  # no answer for the second change
        self.assertFalse(wake_setup.ensure_wake_on_lan("aa", run=lambda _script, _env: (None, "exit code 1")).ok)


if __name__ == "__main__":
    unittest.main()
