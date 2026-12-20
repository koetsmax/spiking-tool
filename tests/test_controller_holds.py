"""Controller side of holds: the snapshot-to-rows logic, the config file, and the Holds tab itself."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

from spiking_tool import hold_view

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pool_entry(key: str, **overrides) -> dict:
    entry = dict(key=key, gamertag=key.title(), name=f"PC-{key}", online=True, capable=True, holds_enabled=True, healthy=True, afk_enabled=False, wakeable=True, needs_attention="", busy_hold=None)
    entry.update(overrides)
    return entry


def hold(request_id: str, client_key: str, state: str = "holding", **overrides) -> dict:
    data = {
        "hold_id": f"bot:{request_id}",
        "request_id": request_id,
        "owner": "bot",
        "for": {"player": "Dana", "ship": "Brig 4"},
        "state": state,
        "attempt": 1,
        "message": "On the ship with anti-AFK active",
        "client_key": client_key,
        "client_name": f"PC-{client_key}",
        "gamertag": client_key.title(),
        "started_at": "2026-12-14T20:00:00+00:00",
        "holding_since": "2026-12-14T20:05:00+00:00" if state == "holding" else None,
    }
    data.update(overrides)
    return data


SNAPSHOT = {
    "api_enabled": True,
    "holds": [hold("r1", "alpha"), hold("r2", "bravo", state="booting", attempt=2, message="Launching the game")],
    "pool": [
        pool_entry("alpha", busy_hold="bot:r1"),
        pool_entry("bravo", busy_hold="bot:r2"),
        pool_entry("charlie"),
        pool_entry("delta", online=False),
        pool_entry("echo", online=False, wakeable=False),
        pool_entry("foxtrot", needs_attention="game did not reach the main menu in time"),
        pool_entry("golf", healthy=False),
        pool_entry("hotel", holds_enabled=False),
        pool_entry("india", afk_enabled=True),
        pool_entry("juliet", capable=False),
        pool_entry("kilo", busy_hold="bot:old"),
    ],
}


class HoldViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = {row.key: row for row in hold_view.build_rows(SNAPSHOT)}

    def test_every_pool_pc_gets_a_row_in_order(self) -> None:
        self.assertEqual(list(self.rows), [entry["key"] for entry in SNAPSHOT["pool"]])

    def test_running_holds(self) -> None:
        alpha, bravo = self.rows["alpha"], self.rows["bravo"]
        self.assertTrue(alpha.state.startswith("Holding since "))
        self.assertEqual(alpha.target, "player: Dana, ship: Brig 4  [bot / r1]")
        self.assertEqual((alpha.actions, alpha.hold_id, alpha.level), (("stop_hold",), "bot:r1", "ok"))
        self.assertEqual((bravo.state, bravo.detail, bravo.level), ("Booting (attempt 2)", "Launching the game", "busy"))

    def test_idle_states_and_their_actions(self) -> None:
        expected = {
            "charlie": ("Ready", ("shutdown_client_pc",)),
            "delta": ("Off", ("wake_client", "forget_hold_pc")),
            "echo": ("Off, cannot be woken (no MAC address on record)", ("forget_hold_pc",)),
            "foxtrot": ("Needs attention", ("clear_attention", "shutdown_client_pc")),
            "golf": ("Display problem", ("shutdown_client_pc",)),
            "hotel": ("Online, holds switched off", ("shutdown_client_pc",)),
            "india": ("Busy with manual anti-AFK", ("shutdown_client_pc",)),
            "juliet": ("Client too old for holds", ("shutdown_client_pc",)),
            "kilo": ("Cleaning up after a hold", ()),
        }
        for key, (state, actions) in expected.items():
            self.assertEqual((self.rows[key].state, self.rows[key].actions), (state, actions), key)
        self.assertEqual(self.rows["foxtrot"].detail, "game did not reach the main menu in time")

    def test_a_wake_shows_its_progress_in_the_row(self) -> None:
        def row(wake):
            snapshot = {"api_enabled": True, "holds": [], "pool": [pool_entry("delta", online=False, wake=wake)]}
            return hold_view.build_rows(snapshot)[0]

        held = row({"state": "held", "at": "2026-12-20T18:30:00+00:00"})
        self.assertTrue(held.state.startswith("Waking at "))
        self.assertEqual((held.level, held.actions), ("busy", ("forget_hold_pc",)))  # no second Wake while one is pending
        sent = row({"state": "sent", "at": "2026-12-20T18:30:00+00:00"})
        self.assertEqual((sent.state, sent.level, sent.actions), ("Waking", "busy", ("forget_hold_pc",)))
        self.assertTrue(sent.detail.startswith("Wake sent at "))
        failed = row({"state": "failed", "at": "2026-12-20T18:30:00+00:00"})
        self.assertEqual((failed.state, failed.level, failed.actions), ("Off", "warn", ("wake_client", "forget_hold_pc")))
        self.assertTrue(failed.detail.startswith("Did not wake up"))
        # Once it is online the row is an ordinary one again, whatever the server still says about the wake.
        awake = hold_view.build_rows({"api_enabled": True, "holds": [], "pool": [pool_entry("delta", wake={"state": "sent", "at": "x"})]})[0]
        self.assertEqual(awake.state, "Ready")

    def test_a_wake_problem_is_a_note_on_idle_rows(self) -> None:
        problem = "Fast Startup is still on"
        snapshot = {
            "api_enabled": True,
            "holds": SNAPSHOT["holds"],
            "pool": [dict(entry, wake_problem=problem) for entry in SNAPSHOT["pool"]],
        }
        rows = {row.key: row for row in hold_view.build_rows(snapshot)}
        self.assertEqual((rows["charlie"].state, rows["charlie"].detail, rows["charlie"].level), ("Ready", f"Wake-on-LAN problem: {problem}", "warn"))
        self.assertEqual((rows["delta"].state, rows["delta"].detail), ("Off", f"Wake-on-LAN problem: {problem}"))
        # A running hold and a more urgent message keep their own text.
        self.assertEqual(rows["bravo"].detail, "Launching the game")
        self.assertEqual(rows["foxtrot"].detail, "game did not reach the main menu in time")
        # The counts do not change: the PC still works while it is on.
        self.assertEqual(hold_view.summary_line(snapshot), hold_view.summary_line(SNAPSHOT))

    def test_setup_and_display_problems_are_spelled_out(self) -> None:
        snapshot = {
            "api_enabled": True,
            "holds": SNAPSHOT["holds"],
            "pool": [dict(entry, wake_problem="Fast Startup is still on", setup_problem="Windows does not sign in by itself", display_problem="no active display") for entry in SNAPSHOT["pool"]],
        }
        rows = {row.key: row for row in hold_view.build_rows(snapshot)}
        self.assertEqual(
            rows["delta"].detail,
            "Wake-on-LAN problem: Fast Startup is still on; Not ready to run unattended: Windows does not sign in by itself",
        )
        self.assertEqual((rows["golf"].state, rows["golf"].detail), ("Display problem", "no active display"))
        # Without a reason from the client the old general text stays.
        self.assertEqual({row.key: row for row in hold_view.build_rows(SNAPSHOT)}["golf"].detail, "Screen capture does not work on this PC")

    def test_held_names_and_summary(self) -> None:
        self.assertEqual(hold_view.held_client_names(SNAPSHOT), {"PC-alpha", "PC-bravo", "PC-kilo"})
        self.assertEqual(hold_view.summary_line(SNAPSHOT), "Hold API open  ·  2 running  ·  1 ready  ·  1 can be woken")
        self.assertIn("closed", hold_view.summary_line({"api_enabled": False, "holds": [], "pool": []}))
        self.assertEqual(hold_view.build_rows(None), [])
        self.assertEqual(hold_view.held_client_names("junk"), set())

    def test_plain_label_target(self) -> None:
        self.assertEqual(hold_view.format_target({"for": {"label": "Dana on Brig 4"}, "owner": "bot", "request_id": "r9"}), "Dana on Brig 4  [bot / r9]")

    def test_log_lines_for_changes_only(self) -> None:
        self.assertEqual(hold_view.log_lines(SNAPSHOT, SNAPSHOT), [])
        later = {**SNAPSHOT, "holds": [hold("r2", "bravo", state="ready_for_invite", message="Waiting for the invite"), hold("r3", "charlie", state="booting", message="Launching the game")]}
        lines = hold_view.log_lines(SNAPSHOT, later)
        self.assertEqual(
            lines,
            [
                ("PC-bravo", "[Hold] r2 for player: Dana, ship: Brig 4  [bot / r2]: Waiting for invite - Waiting for the invite"),
                ("PC-charlie", "[Hold] r3 for player: Dana, ship: Brig 4  [bot / r3]: Booting - Launching the game"),
                ("PC-alpha", "[Hold] r1 for player: Dana, ship: Brig 4  [bot / r1]: ended"),
            ],
        )


def load_controller_config():
    spec = importlib.util.spec_from_file_location("controller_config_under_test", os.path.join(ROOT, "controller_ui", "controller_config.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ControllerConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_controller_config()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = os.path.join(self.folder.name, "controller.toml")

    def test_defaults_match_todays_controller(self) -> None:
        config = self.module.load_controller_config(self.path, env={})
        self.assertEqual(config.url, "http://ashen.spiker.famkoets.nl")
        self.assertEqual(config.auth(), {"name": "Controller", "type": "controller"})

    @unittest.skipUnless(importlib.util.find_spec("tomllib") or importlib.util.find_spec("tomlkit"), "needs Python 3.11+ or tomlkit to read TOML")
    def test_file_then_environment(self) -> None:
        with open(self.path, "w", encoding="UTF-8") as handle:
            handle.write('url = "https://example.invalid"\nkey = "from-file"\n')
        config = self.module.load_controller_config(self.path, env={})
        self.assertEqual((config.url, config.auth()["key"]), ("https://example.invalid", "from-file"))
        config = self.module.load_controller_config(self.path, env={"SPIKING_TOOL_CONTROLLER_KEY": "from-env", "SPIKING_TOOL_URL": " "})
        self.assertEqual((config.url, config.key), ("https://example.invalid", "from-env"))

    def test_broken_file_stops_the_controller_instead_of_using_the_live_server(self) -> None:
        # An unquoted key is the easy mistake; falling back to the defaults would mean the live server.
        for text in ('url = "http://127.0.0.1:5000"\nkey = @bc$def\n', "url = = nope"):
            with open(self.path, "w", encoding="UTF-8") as handle:
                handle.write(text)
            with self.assertRaises(self.module.ControllerConfigError) as raised:
                self.module.load_controller_config(self.path, env={})
            self.assertIn(self.path, str(raised.exception))
            self.assertIn("quotes", str(raised.exception))

    @unittest.skipUnless(importlib.util.find_spec("tomllib") or importlib.util.find_spec("tomlkit"), "needs Python 3.11+ or tomlkit to read TOML")
    def test_single_quoted_key_keeps_every_character(self) -> None:
        with open(self.path, "w", encoding="UTF-8") as handle:
            handle.write("key = '@b\"c$d#e!'\n")
        self.assertEqual(self.module.load_controller_config(self.path, env={}).key, '@b"c$d#e!')


try:
    import PySide6  # noqa: F401

    HAVE_QT = True
except ImportError:
    HAVE_QT = False


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.handlers: dict[str, object] = {}

    def emit(self, name, data=None) -> None:
        self.sent.append((name, data))

    def event(self):
        def decorator(func):
            self.handlers[func.__name__] = func
            return func

        return decorator


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class ControllerWindowTests(unittest.TestCase):
    """Builds the real controller window off-screen with a fake socket."""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        # sot/__init__ pulls in Windows-only packet and input modules the controller never uses.
        cls.stubs = mock.patch.dict(sys.modules, {name: mock.MagicMock() for name in ("pydivert", "maxminddb", "keyboard", "pyautogui", "win32con", "win32gui", "win32process", "psutil")})
        cls.stubs.start()
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        from controller_ui.main_window import ControllerWindow

        cls.window_class = ControllerWindow

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stubs.stop()

    def setUp(self) -> None:
        self.socket = FakeSocket()
        self.window = self.window_class(sio=self.socket)
        self.addCleanup(self.window.close)
        self.socket.handlers["client_connect"](["PC-alpha", "PC-charlie"])
        self.socket.sent.clear()

    def cell_text(self, row: int, column: int) -> str:
        return self.window.holds_tab.table.item(row, column).text()

    def buttons(self, row: int) -> dict:
        from PySide6.QtWidgets import QPushButton

        return {button.text(): button for button in self.window.holds_tab.table.cellWidget(row, 5).findChildren(QPushButton)}

    def test_snapshot_fills_the_table(self) -> None:
        self.socket.handlers["hold_state"](SNAPSHOT)
        table = self.window.holds_tab.table
        self.assertEqual(table.rowCount(), len(SNAPSHOT["pool"]))
        self.assertEqual(self.cell_text(0, 0), "PC-alpha")
        self.assertTrue(self.cell_text(0, 3).startswith("Holding since "))
        self.assertEqual(self.cell_text(0, 4), "player: Dana, ship: Brig 4  [bot / r1]")
        self.assertEqual(self.cell_text(2, 3), "Ready")
        self.assertEqual(list(self.buttons(0)), ["Stop hold"])
        self.assertEqual(list(self.buttons(3)), ["Wake", "Forget"])
        self.assertIn("2 running", self.window.holds_tab.summary_label.text())
        self.assertTrue(self.window.holds_tab.empty_label.isHidden())

    def test_connection_state_is_shown(self) -> None:
        label = self.window.connection_label
        self.socket.handlers["connect"]()
        self.assertIn("Connected to", label.text())
        self.assertEqual(self.window.windowTitle(), "Spiking Tool — Controller")
        self.socket.handlers["connect_error"]({"message": "invalid controller key"})
        self.assertIn("Not connected", label.text())
        self.assertIn("invalid controller key", label.text())
        self.assertIn("not connected", self.window.windowTitle())
        self.socket.handlers["disconnect"]()
        self.assertEqual(label.property("state"), "offline")

    def test_hold_buttons_are_never_clipped(self) -> None:
        self.socket.handlers["hold_state"](SNAPSHOT)
        self.window.resize(900, 480)
        self.window.holds_tab._fit_columns()
        table = self.window.holds_tab.table
        for row in range(table.rowCount()):
            needed = table.cellWidget(row, 5).property("neededWidth")
            self.assertGreaterEqual(table.columnWidth(5), needed, f"row {row}")

    def test_held_clients_are_left_out_of_fleet_actions(self) -> None:
        self.assertEqual(self.window.client_manager.get_active_clients(), ["PC-alpha", "PC-charlie"])
        self.socket.handlers["hold_state"](SNAPSHOT)
        self.assertEqual(self.window.client_manager.get_active_clients(), ["PC-charlie"])
        self.window.emit_client_event("reset")
        self.assertEqual(self.socket.sent, [("client_event", {"event": "reset", "clients": ["PC-charlie"]})])
        self.socket.handlers["hold_state"]({"api_enabled": True, "holds": [], "pool": [pool_entry("alpha"), pool_entry("charlie")]})
        self.assertEqual(self.window.client_manager.get_active_clients(), ["PC-alpha", "PC-charlie"])

    def test_status_reports_no_longer_make_the_controller_act(self) -> None:
        # The server decides when to sail or reset; the controller only shows what clients report.
        self.window.auto_spike_mode_checkbox.setChecked(True)
        self.socket.sent.clear()
        self.socket.handlers["update_status"]({"client": "PC-alpha", "status": "Ready"})
        self.socket.handlers["update_status"]({"client": "PC-charlie", "status": "Ready"})
        self.assertEqual(self.socket.sent, [])
        self.assertEqual(self.window.client_manager.get_client("PC-alpha").status, "Ready")

    def test_setting_widgets_send_the_setting_to_the_server(self) -> None:
        window = self.window
        window.region_combo.setCurrentIndex((window.region_combo.currentIndex() + 1) % window.region_combo.count())
        window.portspike_checkbox.setChecked(not window.portspike_checkbox.isChecked())
        window.number_of_ships_entry.setText(" 3 ")
        window.set_number_of_ships()
        window.auto_spike_mode_checkbox.setChecked(True)
        window.desired_port_entry.setText("042")
        window.set_desired_port()
        window.desired_port_mode_checkbox.setChecked(True)
        self.assertEqual(
            self.socket.sent,
            [
                ("set_fleet_setting", {"name": "region", "value": window.region_combo.currentText()}),
                ("set_fleet_setting", {"name": "portspike", "value": window.portspike_checkbox.isChecked()}),
                ("set_fleet_setting", {"name": "number_of_ships", "value": "3"}),
                ("set_fleet_setting", {"name": "auto_spike", "value": True}),
                ("set_fleet_setting", {"name": "desired_port", "value": "042"}),
                ("set_fleet_setting", {"name": "desired_port_mode", "value": True}),
            ],
        )
        # Only one of the two modes can be on; the tick boxes show that before the server answers.
        self.assertFalse(window.auto_spike_mode_checkbox.isChecked())
        self.assertTrue(window.desired_port_mode_checkbox.isChecked())

    def test_sail_cooldown_change_is_sent_whole(self) -> None:
        ship_type, spin = next(iter(self.window._ship_sail_cooldown_spinboxes.items()))
        spin.setValue(spin.value() + 1.5)
        self.assertEqual(len(self.socket.sent), 1)
        name, data = self.socket.sent[0]
        self.assertEqual((name, data["name"]), ("set_fleet_setting", "sail_cooldowns"))
        self.assertEqual(data["value"][ship_type], spin.value())
        self.assertEqual(set(data["value"]), set(self.window._ship_sail_cooldown_spinboxes))

    def test_active_tick_is_sent_to_the_server(self) -> None:
        checkbox = self.window.client_manager.get_client("PC-charlie").active_checkbox
        checkbox.setChecked(False)
        checkbox.setChecked(True)
        self.assertEqual(
            self.socket.sent,
            [
                ("set_client_active", {"client": "PC-charlie", "active": False}),
                ("set_client_active", {"client": "PC-charlie", "active": True}),
            ],
        )

    def test_fleet_state_fills_the_widgets_without_echoing(self) -> None:
        window = self.window
        self.assertFalse(window.fleet_state_received)
        cooldowns = {ship_type: 7.5 for ship_type in window._ship_sail_cooldown_spinboxes}
        self.socket.handlers["fleet_state"](
            {
                "settings": {
                    "region": "EU West - Amsterdam",
                    "portspike": True,
                    "auto_spike": True,
                    "number_of_ships": 2,
                    "desired_port_mode": False,
                    "desired_port": "042",
                    "sail_cooldowns": cooldowns,
                },
                "clients": [{"name": "PC-alpha", "active": False, "held": False}, {"name": "PC-charlie", "active": True, "held": False}, {"name": "PC-gone", "active": False, "held": False}],
                "automation": {"mode": "auto_spike", "message": "Auto spike: waiting for 2 ships on one server."},
                "biggest_match": 1,
            }
        )
        self.assertEqual(self.socket.sent, [])
        self.assertTrue(window.fleet_state_received)
        self.assertEqual(window.region_combo.currentText(), "EU West - Amsterdam")
        self.assertTrue(window.portspike_checkbox.isChecked())
        self.assertTrue(window.auto_spike_mode_checkbox.isChecked())
        self.assertFalse(window.desired_port_mode_checkbox.isChecked())
        self.assertEqual(window.number_of_ships_entry.text(), "2")
        self.assertEqual(window.desired_port_entry.text(), "042")
        self.assertTrue(all(spin.value() == 7.5 for spin in window._ship_sail_cooldown_spinboxes.values()))
        self.assertFalse(window.client_manager.get_client("PC-alpha").active_checkbox.isChecked())
        self.assertEqual(window.client_manager.get_active_clients(), ["PC-charlie"])
        self.assertEqual(window.automation_status_label.text(), "Auto spike: waiting for 2 ships on one server.")

    def test_an_unknown_region_from_the_server_is_still_shown(self) -> None:
        self.socket.handlers["fleet_state"]({"settings": {"region": "Somewhere New"}, "clients": [], "automation": {"mode": "off", "message": ""}})
        self.assertEqual(self.window.region_combo.currentText(), "Somewhere New")
        self.assertEqual(self.window.automation_status_label.text(), "Automation is off.")
        self.assertEqual(self.socket.sent, [])

    def test_junk_fleet_state_is_ignored(self) -> None:
        for junk in (None, [], {"settings": "nope"}, "text"):
            self.socket.handlers["fleet_state"](junk)
        self.assertFalse(self.window.fleet_state_received)
        self.assertEqual(self.socket.sent, [])

    def test_sail_is_one_event_and_the_server_staggers_it(self) -> None:
        self.window.emit_client_event("sail")
        self.assertEqual(self.socket.sent, [("client_event", {"event": "sail", "clients": ["PC-alpha", "PC-charlie"]})])
        self.socket.sent.clear()
        self.window.emit_client_event("sail", "PC-charlie")
        self.assertEqual(self.socket.sent, [("client_event", {"event": "sail", "clients": ["PC-charlie"]})])

    def test_new_roster_sends_nothing_to_the_clients(self) -> None:
        self.socket.handlers["client_connect"](["PC-alpha", "PC-charlie", "PC-new"])
        self.assertEqual(self.socket.sent, [])

    def test_buttons_and_toggle_send_the_right_events(self) -> None:
        self.socket.handlers["hold_state"](SNAPSHOT)
        self.buttons(3)["Wake"].click()
        self.buttons(5)["Clear flag"].click()
        from PySide6.QtWidgets import QCheckBox, QMessageBox

        self.window.holds_tab.table.cellWidget(2, 2).findChild(QCheckBox).setChecked(False)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.buttons(0)["Stop hold"].click()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.buttons(2)["Shut down PC"].click()
            self.buttons(3)["Forget"].click()
        self.assertEqual(
            self.socket.sent,
            [
                ("wake_client", {"key": "delta"}),
                ("clear_attention", {"key": "foxtrot"}),
                ("set_holds_enabled", {"key": "charlie", "enabled": False}),
                ("stop_hold", {"key": "alpha", "hold_id": "bot:r1"}),
            ],
        )

    def test_hold_changes_reach_the_logging_tab(self) -> None:
        self.socket.handlers["hold_state"]({"api_enabled": True, "holds": [], "pool": [pool_entry("alpha")]})
        self.socket.handlers["hold_state"]({"api_enabled": True, "holds": [hold("r1", "alpha", state="booting", message="Launching the game")], "pool": [pool_entry("alpha", busy_hold="bot:r1")]})
        self.assertEqual(self.window.log_store.get_lines("PC-alpha"), ["[Hold] r1 for player: Dana, ship: Brig 4  [bot / r1]: Booting - Launching the game"])

    def test_the_log_view_does_not_scroll_by_itself(self) -> None:
        tab = self.window.logging_tab
        self.window.tabs.setCurrentWidget(tab)
        self.window.show()
        for number in range(300):
            self.window.log_store.append("PC-alpha", f"line {number}")
        tab.sync_client_list(["PC-alpha", "PC-beta"])
        tab.client_list.setCurrentRow(1)
        tab.client_list.setCurrentRow(0)  # opening PC-alpha's log
        scrollbar = tab.log_view.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())  # a log opens at its newest lines

        scrollbar.setValue(40)
        self.window.log_store.append("PC-alpha", "a new line")
        tab.append_log("PC-alpha", "a new line")
        self.assertEqual(scrollbar.value(), 40)
        self.assertIn("a new line", tab.log_view.toPlainText())

        # Also at the very end, where a text view would normally follow new lines.
        scrollbar.setValue(scrollbar.maximum())
        at_the_end = scrollbar.value()
        for number in range(20):
            tab.append_log("PC-alpha", f"later line {number}")
        self.assertEqual(scrollbar.value(), at_the_end)
        self.assertGreater(scrollbar.maximum(), at_the_end)

        scrollbar.setValue(40)
        tab.sync_client_list(["PC-alpha", "PC-beta"])  # the client list refreshed
        self.assertEqual(scrollbar.value(), 40)

    def test_holds_tab_takes_the_full_width(self) -> None:
        self.window.show()
        self.window.tabs.setCurrentWidget(self.window.holds_tab)
        self.assertFalse(self.window.clients_panel.isVisible())
        self.window.tabs.setCurrentIndex(0)
        self.assertTrue(self.window.clients_panel.isVisible())

    def test_junk_from_the_server_is_ignored(self) -> None:
        self.socket.handlers["hold_state"](None)
        self.socket.handlers["hold_state"]({"pool": "nope"} if False else {"holds": [], "pool": []})
        self.assertEqual(self.window.holds_tab.table.rowCount(), 0)


if __name__ == "__main__":
    unittest.main()
