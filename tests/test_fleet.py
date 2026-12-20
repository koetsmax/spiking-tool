"""The fleet automation that moved from the controller into the server (spiking_tool/fleet.py)."""

from __future__ import annotations

import unittest

from spiking_tool.fleet import DEFAULT_REGION, SAIL_RESEND_SECONDS, Command, FleetManager, SettingError


def match(port: int, region: str = "Amsterdam, Netherlands") -> dict:
    return {"game_ip": "1.2.3.4", "game_port": 30000, "management_ip": "1.2.3.5", "management_port": port, "region": region}


class FleetTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.fleet = FleetManager(clock=lambda: self.now)

    def add(self, *names: str) -> None:
        for name in names:
            self.fleet.add_client(name)
        self.fleet.drain()

    def join(self, name: str, port: int) -> None:
        self.fleet.report_status(name, port, match(port))

    def sent(self, event: str | None = None) -> list[tuple[str, str]]:
        """(client, event) of everything the fleet decided since the last look."""
        return [(command.client, command.event) for command in self.fleet.drain() if event is None or command.event == event]


class SettingsTests(FleetTestCase):
    def test_a_new_client_is_given_the_region_and_port_spike_setting(self) -> None:
        self.fleet.set_setting("region", "Amsterdam")
        self.fleet.set_setting("portspike", True)
        self.fleet.add_client("A")
        self.assertEqual(self.fleet.drain(), [Command("A", "region", "Amsterdam"), Command("A", "portspiking", True)])

    def test_region_and_port_spike_changes_reach_every_free_client(self) -> None:
        self.add("A", "B", "H")
        self.fleet.set_held({"H"})
        self.fleet.drain()
        self.fleet.set_setting("region", "London")
        self.fleet.set_setting("portspike", True)
        self.assertEqual(
            self.fleet.drain(),
            [Command("A", "region", "London"), Command("B", "region", "London"), Command("A", "portspiking", True), Command("B", "portspiking", True)],
        )
        # The held client hears about it when its hold is over.
        self.fleet.set_held(set())
        self.assertEqual(self.fleet.drain(), [Command("H", "region", "London"), Command("H", "portspiking", True)])

    def test_the_two_automation_modes_exclude_each_other(self) -> None:
        self.fleet.set_setting("auto_spike", True)
        self.assertEqual(self.fleet.mode, "auto_spike")
        self.fleet.set_setting("desired_port_mode", True)
        self.assertEqual((self.fleet.mode, self.fleet.settings.auto_spike), ("desired_port", False))
        self.fleet.set_setting("auto_spike", True)
        self.assertEqual((self.fleet.mode, self.fleet.settings.desired_port_mode), ("auto_spike", False))
        self.fleet.set_setting("auto_spike", False)
        self.assertEqual(self.fleet.mode, "off")

    def test_values_are_checked(self) -> None:
        for name, value in (
            ("region", ""),
            ("region", 5),
            ("portspike", "yes"),
            ("auto_spike", 1),
            ("number_of_ships", "four"),
            ("number_of_ships", 0),
            ("number_of_ships", True),
            ("desired_port", "1234"),
            ("desired_port", "4a"),
            ("sail_cooldowns", {"Rowboat": 1}),
            ("sail_cooldowns", {"Sloop": -1}),
            ("sail_cooldowns", {"Sloop": 500}),
            ("sail_cooldowns", [1, 2]),
            ("volume", 11),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(SettingError):
                self.fleet.set_setting(name, value)
        self.assertEqual(self.fleet.settings.region, DEFAULT_REGION)

    def test_values_are_normalised(self) -> None:
        self.fleet.set_setting("number_of_ships", " 4 ")
        self.fleet.set_setting("desired_port", "42")
        self.fleet.set_setting("sail_cooldowns", {"Sloop": 7})
        settings = self.fleet.settings
        self.assertEqual((settings.number_of_ships, settings.desired_port), (4, "042"))
        self.assertEqual(settings.sail_cooldowns, {"Galleon": 5.0, "Brigantine": 5.0, "Sloop": 7.0})
        self.fleet.set_setting("number_of_ships", "")
        self.fleet.set_setting("desired_port", None)
        self.assertEqual((settings.number_of_ships, settings.desired_port), (None, None))

    def test_settings_survive_a_restart_but_the_modes_start_off(self) -> None:
        self.add("A", "B")
        self.fleet.set_setting("region", "London")
        self.fleet.set_setting("portspike", True)
        self.fleet.set_setting("number_of_ships", 3)
        self.fleet.set_setting("sail_cooldowns", {"Galleon": 9})
        self.fleet.set_setting("auto_spike", True)
        self.fleet.set_active("B", False)

        restarted = FleetManager()
        restarted.restore(self.fleet.saved())
        self.assertEqual(restarted.drain(), [])
        settings = restarted.settings
        self.assertEqual((settings.region, settings.portspike, settings.number_of_ships, settings.sail_cooldowns["Galleon"]), ("London", True, 3, 9.0))
        self.assertEqual((settings.auto_spike, settings.desired_port_mode), (False, False))
        restarted.add_client("A")
        restarted.add_client("B")
        self.assertEqual([client.name for client in restarted.fleet()], ["A"])

    def test_broken_saved_settings_are_ignored(self) -> None:
        for saved in (None, [], "x", {"region": 5, "portspike": "no", "number_of_ships": -2, "sail_cooldowns": 3, "inactive_clients": "A"}):
            fleet = FleetManager()
            with self.assertLogs("spiking_tool.fleet", level="WARNING") if isinstance(saved, dict) else self.assertNoLogs("spiking_tool.fleet"):
                fleet.restore(saved)
            self.assertEqual((fleet.settings.region, fleet.settings.portspike, fleet.settings.number_of_ships), (DEFAULT_REGION, False, None))

    def test_snapshot(self) -> None:
        self.add("A", "B")
        self.fleet.set_active("B", False)
        self.join("A", 30042)
        snapshot = self.fleet.snapshot()
        self.assertEqual(snapshot["clients"], [{"name": "A", "active": True, "held": False}, {"name": "B", "active": False, "held": False}])
        self.assertEqual(snapshot["biggest_match"], {"size": 1, "port": "042", "clients": ["A"]})
        self.assertEqual(snapshot["automation"], {"mode": "off", "message": ""})
        self.assertEqual(snapshot["settings"]["region"], DEFAULT_REGION)


class AutoSpikeTests(FleetTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add("A", "B", "C")
        self.fleet.set_setting("number_of_ships", 3)
        self.fleet.set_setting("auto_spike", True)
        self.fleet.drain()

    def everyone(self, status: str) -> None:
        for name in ("A", "B", "C"):
            self.fleet.report_status(name, status)

    def test_sails_only_when_every_client_is_ready(self) -> None:
        self.fleet.report_status("A", "Ready")
        self.fleet.report_status("B", "Ready")
        self.assertEqual(self.sent(), [])
        self.fleet.report_status("C", "Ready")
        self.assertEqual(self.sent(), [("A", "sail"), ("B", "sail"), ("C", "sail")])

    def test_bigger_ships_sail_first(self) -> None:
        self.fleet.set_ship("A", "Sloop")
        self.fleet.set_ship("B", "Galleon")
        self.fleet.set_setting("sail_cooldowns", {"Galleon": 8, "Brigantine": 3})
        self.everyone("Ready")
        delays = {command.client: command.data["sail_delay_seconds"] for command in self.fleet.drain()}
        self.assertEqual(delays, {"A": 8.0, "B": 0.0, "C": 8.0})

    def test_a_match_that_is_too_small_resets_the_whole_fleet_and_tries_again(self) -> None:
        self.everyone("Ready")
        self.fleet.drain()
        self.join("A", 30042)
        self.join("B", 30042)
        self.assertEqual(self.sent(), [])  # C has not landed anywhere yet
        self.join("C", 30777)
        self.assertEqual(self.sent(), [("A", "reset"), ("B", "reset"), ("C", "reset")])
        self.assertIsNone(self.fleet.biggest_match())
        self.assertTrue(self.fleet.settings.auto_spike)

        self.everyone("Leaving Game")
        self.assertEqual(self.sent(), [])
        self.everyone("Ready")
        self.assertEqual(self.sent(), [("A", "sail"), ("B", "sail"), ("C", "sail")])

    def test_a_big_enough_match_ends_auto_spike_and_is_left_alone(self) -> None:
        self.fleet.set_setting("number_of_ships", 2)
        self.join("A", 30042)
        self.join("B", 30042)
        self.join("C", 30777)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.fleet.settings.auto_spike)
        self.assertEqual(self.fleet.status_line(), "Match of 2 found on port 042 (A, B)")
        # Later reports change nothing: the automation is off.
        self.fleet.report_status("C", "Ready")
        self.fleet.report_status("A", "042 - Loaded")
        self.assertEqual(self.sent(), [])

    def test_inactive_and_held_clients_are_not_part_of_it(self) -> None:
        self.fleet.set_active("C", False)
        self.fleet.add_client("H")
        self.fleet.set_held({"H"})
        self.fleet.drain()
        self.fleet.report_status("H", "Ready")  # ignored: it is holding
        self.fleet.report_status("C", "Searching the seas")
        self.fleet.report_status("A", "Ready")
        self.fleet.report_status("B", "Ready")
        self.assertEqual(self.sent(), [("A", "sail"), ("B", "sail")])

    def test_nothing_happens_without_a_ship_count_or_a_fleet(self) -> None:
        self.fleet.set_setting("number_of_ships", None)
        self.everyone("Ready")
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.fleet.status_line(), "Auto spike: enter the number of ships to start")
        self.fleet.set_setting("number_of_ships", 5)
        self.assertIn("only 3 active clients", self.fleet.status_line())
        for name in ("A", "B", "C"):
            self.fleet.set_active(name, False)
        self.fleet.drain()
        self.fleet.set_setting("number_of_ships", 1)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.fleet.status_line(), "Auto spike: no active clients")

    def test_sail_is_not_repeated_while_clients_get_going(self) -> None:
        self.everyone("Ready")
        self.assertEqual(len(self.sent("sail")), 3)
        # Reports that repeat "Ready" (a re-sync) must not make the fleet sail twice.
        self.everyone("Ready")
        self.assertEqual(self.sent(), [])
        # A client that is still Ready much later is told again.
        self.now += SAIL_RESEND_SECONDS + 1
        self.fleet.report_status("A", "Ready")
        self.assertEqual(self.sent(), [("A", "sail"), ("B", "sail"), ("C", "sail")])

    def test_switching_auto_spike_on_acts_on_the_fleet_as_it_is(self) -> None:
        self.fleet.set_setting("auto_spike", False)
        self.everyone("Ready")
        self.assertEqual(self.sent(), [])
        self.fleet.set_setting("auto_spike", True)
        self.assertEqual(len(self.sent("sail")), 3)

    def test_status_line_counts_progress(self) -> None:
        self.join("A", 30042)
        self.join("B", 30042)
        self.assertEqual(self.fleet.status_line(), "Auto spike: 2 of 3 clients matched, biggest match 2 of the 3 wanted")

    def test_unreadable_match_details_still_count_the_port(self) -> None:
        with self.assertLogs("spiking_tool.fleet", level="WARNING"):
            self.fleet.report_status("A", 30042, {"management_port": 30042})
        self.assertEqual(self.fleet.clients["A"].port, "042")
        with self.assertLogs("spiking_tool.fleet", level="WARNING"):
            self.fleet.report_status("A", ["nonsense"], {"x": 1})
        self.fleet.report_status("nobody", "Ready")


class DesiredPortTests(FleetTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add("A", "B")
        self.fleet.set_setting("desired_port_mode", True)
        self.fleet.set_setting("desired_port", "042")
        self.fleet.drain()

    def test_each_client_is_reset_until_one_lands_on_the_port(self) -> None:
        self.fleet.report_status("A", "Ready")
        self.assertEqual(self.sent(), [("A", "sail")])
        self.join("A", 30777)
        self.assertEqual(self.sent(), [("A", "reset")])
        self.join("B", 30123)
        self.assertEqual(self.sent(), [("B", "reset")])
        self.fleet.report_status("A", "Leaving Game")
        self.fleet.report_status("A", "Ready")
        self.assertEqual(self.sent(), [("A", "sail")])
        self.join("A", 30042)
        self.assertEqual(self.sent(), [])
        settings = self.fleet.settings
        self.assertEqual((settings.desired_port_mode, settings.desired_port), (False, None))
        self.assertEqual(self.fleet.status_line(), "Port 042 found on A")
        # The mode is off: B is no longer reset.
        self.join("B", 30555)
        self.assertEqual(self.sent(), [])

    def test_a_lone_client_sails_without_a_stagger(self) -> None:
        self.fleet.set_ship("A", "Sloop")
        self.fleet.report_status("A", "Ready")
        (command,) = self.fleet.drain()
        self.assertEqual(command.data, {"clients": ["A"], "sail_delay_seconds": 0.0})

    def test_arming_the_mode_acts_on_the_fleet_as_it_is(self) -> None:
        self.fleet.set_setting("desired_port_mode", False)
        self.fleet.report_status("A", "Ready")
        self.join("B", 30777)
        self.assertEqual(self.sent(), [])
        self.fleet.set_setting("desired_port_mode", True)
        self.assertEqual(self.sent(), [("A", "sail"), ("B", "reset")])

    def test_nothing_happens_until_a_port_is_entered(self) -> None:
        self.fleet.set_setting("desired_port", "")
        self.fleet.report_status("A", "Ready")
        self.join("B", 30777)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.fleet.status_line(), "Desired port mode: enter a port to start")

    def test_inactive_clients_are_left_alone(self) -> None:
        self.fleet.set_active("B", False)
        self.join("B", 30777)
        self.fleet.report_status("B", "Ready")
        self.assertEqual(self.sent(), [])


class ManualEventTests(FleetTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add("A", "B", "C")
        self.fleet.set_ship("A", "Galleon")
        self.fleet.set_ship("B", "Sloop")

    def test_sail_is_staggered_unless_the_controller_gives_a_delay(self) -> None:
        self.assertEqual(self.fleet.manual_event("sail"), ["A", "B", "C"])
        delays = [command.data["sail_delay_seconds"] for command in self.fleet.drain()]
        self.assertEqual(delays, [0.0, 5.0, 5.0])
        self.fleet.manual_event("sail", ["B"], sail_delay=2)
        self.assertEqual(self.fleet.drain(), [Command("B", "sail", {"clients": ["B"], "sail_delay_seconds": 2})])

    def test_default_targets_are_the_active_free_clients(self) -> None:
        self.fleet.set_active("B", False)
        self.fleet.set_held({"C"})
        self.fleet.drain()
        self.assertEqual(self.fleet.manual_event("kill_game"), ["A"])
        self.assertEqual(self.fleet.drain(), [Command("A", "kill_game", ["A"])])
        # Naming a client reaches it even when it is unticked, but never while it is holding.
        self.assertEqual(self.fleet.manual_event("launch_game", ["B", "C", "ghost"]), ["B"])
        self.assertEqual(self.fleet.manual_event("launch_game", []), [])

    def test_reset_and_forget_match_drop_what_was_known_about_the_server(self) -> None:
        self.join("A", 30042)
        self.join("B", 30042)
        self.fleet.manual_event("reset", ["A"])
        self.assertEqual(self.fleet.biggest_match(), {"size": 1, "port": "042", "clients": ["B"]})
        self.fleet.manual_event("forget_match", ["B"])
        self.assertIsNone(self.fleet.biggest_match())
        self.assertEqual(self.fleet.clients["B"].status, "Pending...")
        self.assertEqual(self.sent(), [("A", "reset"), ("B", "forget_match")])

    def test_a_client_that_left_is_forgotten_but_its_active_tick_is_not(self) -> None:
        self.fleet.set_active("A", False)
        self.fleet.remove_client("A")
        self.assertNotIn("A", self.fleet.clients)
        self.fleet.add_client("A")
        self.assertFalse(self.fleet.clients["A"].active)
        self.fleet.set_active("A", True)
        self.fleet.remove_client("A")
        self.fleet.add_client("A")
        self.assertTrue(self.fleet.clients["A"].active)


if __name__ == "__main__":
    unittest.main()
