"""Unit tests for Wake-on-LAN packets, the hold PC registry and server settings."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from spiking_tool import server_config, wol
from spiking_tool.registry import ClientRegistry
from spiking_tool.server_config import ServerConfig, keys_match, parse_hold_api_keys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class WakeOnLanTests(unittest.TestCase):
    def test_mac_formats(self) -> None:
        for raw in ("AA:BB:CC:DD:EE:0F", "aa-bb-cc-dd-ee-0f", "aabb.ccdd.ee0f", "AABBCCDDEE0F"):
            self.assertEqual(wol.format_mac(raw), "aa:bb:cc:dd:ee:0f")

    def test_bad_macs_are_rejected(self) -> None:
        for raw in ("", "aa:bb:cc", "zz:bb:cc:dd:ee:ff", "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff", "aa:bb:cc:dd:ee:ff:00"):
            with self.assertRaises(ValueError):
                wol.normalize_mac(raw)

    def test_magic_packet_layout(self) -> None:
        packet = wol.build_magic_packet("01:23:45:67:89:ab")
        self.assertEqual(len(packet), 102)
        self.assertEqual(packet[:6], b"\xff" * 6)
        self.assertEqual(packet[6:], bytes.fromhex("0123456789ab") * 16)

    def test_send_broadcasts_the_packet(self) -> None:
        with mock.patch("spiking_tool.wol.socket.socket") as socket_class:
            sock = socket_class.return_value.__enter__.return_value
            wol.send_magic_packet("01:23:45:67:89:ab", broadcast="192.168.1.255", port=9, repeats=2)
        sock.setsockopt.assert_called_once_with(wol.socket.SOL_SOCKET, wol.socket.SO_BROADCAST, 1)
        self.assertEqual(sock.sendto.call_count, 2)
        packet, address = sock.sendto.call_args[0]
        self.assertEqual(address, ("192.168.1.255", 9))
        self.assertEqual(packet, wol.build_magic_packet("0123456789ab"))

    def test_send_through_a_chosen_interface(self) -> None:
        with mock.patch("spiking_tool.wol.socket.socket") as socket_class:
            sock = socket_class.return_value.__enter__.return_value
            wol.send_magic_packet("01:23:45:67:89:ab", interface="hold-wol")
        self.assertEqual(sock.setsockopt.call_args_list[1], mock.call(wol.socket.SOL_SOCKET, wol.socket.SO_BINDTODEVICE, b"hold-wol\0"))
        self.assertEqual(sock.sendto.call_args[0][1], ("255.255.255.255", 9))
        self.assertFalse(wol.interface_exists("no-such-interface-0"))

    def test_wake_settings(self) -> None:
        config = ServerConfig.from_env({"WOL_INTERFACE": " hold-wol , eth1.30 ,", "WOL_BROADCAST": "10.0.20.255"})
        self.assertEqual(config.wol_interfaces, ("hold-wol", "eth1.30"))
        self.assertEqual(config.wol_broadcasts, ("10.0.20.255",))
        self.assertEqual(ServerConfig.from_env({}).wol_interfaces, ())
        with self.assertLogs("spiking_tool.server_config", level="WARNING") as logs:
            ServerConfig(wol_interfaces=("no-such-interface-0",)).log_summary()
        self.assertTrue(any("no such network interface" in line for line in logs.output))


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = os.path.join(self.folder.name, "nested", "clients.json")

    def test_entries_survive_a_restart(self) -> None:
        registry = ClientRegistry(self.path)
        registry.record_connect("HoldOne", name="PC-1", mac="AA-BB-CC-DD-EE-01", broadcast="192.168.1.255", holds_default=True, version="3.6.0", now=100.0)
        reloaded = ClientRegistry(self.path)
        entry = reloaded.get("holdone")
        self.assertEqual((entry.gamertag, entry.name, entry.mac, entry.broadcast, entry.holds, entry.version), ("HoldOne", "PC-1", "aa:bb:cc:dd:ee:01", "192.168.1.255", True, "3.6.0"))
        self.assertTrue(entry.wakeable)

    def test_controller_switch_wins_over_the_client_config_after_first_contact(self) -> None:
        registry = ClientRegistry(self.path)
        registry.record_connect("HoldOne", name="PC-1", holds_default=True, now=1.0)
        registry.set_holds("holdone", False)
        entry = registry.record_connect("HoldOne", name="PC-1", holds_default=True, now=2.0)
        self.assertFalse(entry.holds)
        self.assertFalse(ClientRegistry(self.path).get("holdone").holds)

    def test_a_reconnect_without_a_mac_keeps_the_known_one(self) -> None:
        registry = ClientRegistry(self.path)
        registry.record_connect("HoldOne", name="PC-1", mac="aa:bb:cc:dd:ee:01", now=1.0)
        entry = registry.record_connect("HoldOne", name="PC-1", mac="", now=2.0)
        self.assertEqual(entry.mac, "aa:bb:cc:dd:ee:01")
        entry = registry.record_connect("HoldOne", name="PC-1", mac="garbage", now=3.0)
        self.assertEqual(entry.mac, "aa:bb:cc:dd:ee:01")

    def test_forget(self) -> None:
        registry = ClientRegistry(self.path)
        registry.record_connect("HoldOne", name="PC-1", now=1.0)
        self.assertTrue(registry.forget("holdone"))
        self.assertFalse(registry.forget("holdone"))
        self.assertEqual(ClientRegistry(self.path).entries(), [])

    def test_corrupt_file_starts_empty_instead_of_crashing(self) -> None:
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertLogs("spiking_tool.registry", level="ERROR"):
            registry = ClientRegistry(self.path)
        self.assertEqual(registry.entries(), [])

    def test_unknown_fields_in_the_file_are_ignored(self) -> None:
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"clients": [{"gamertag": "HoldOne", "future_field": 1}, {"no_gamertag": True}, "junk"]}, handle)
        self.assertEqual([entry.gamertag for entry in ClientRegistry(self.path).entries()], ["HoldOne"])

    def test_no_path_means_memory_only(self) -> None:
        registry = ClientRegistry("")
        registry.record_connect("HoldOne", name="PC-1", now=1.0)
        self.assertEqual(len(registry.entries()), 1)


class ConfigTests(unittest.TestCase):
    def test_key_list_formats(self) -> None:
        self.assertEqual(parse_hold_api_keys(None), {})
        self.assertEqual(parse_hold_api_keys("  "), {})
        self.assertEqual(parse_hold_api_keys("bot-a:0123456789abcdef, bot-b:fedcba9876543210"), {"bot-a": "0123456789abcdef", "bot-b": "fedcba9876543210"})
        self.assertEqual(parse_hold_api_keys('{"bot-a": "0123456789abcdef"}'), {"bot-a": "0123456789abcdef"})

    def test_bad_key_lists_fail_loudly(self) -> None:
        for raw in ("just-a-key-without-owner", "bot:short", ":0123456789abcdef", "[1, 2]", "{broken"):
            with self.assertRaises(ValueError):
                parse_hold_api_keys(raw)

    def test_keys_match_tolerates_odd_input(self) -> None:
        self.assertTrue(keys_match("secret", "secret"))
        self.assertFalse(keys_match("secret", "other"))
        self.assertFalse(keys_match(None, "secret"))
        self.assertFalse(keys_match(123, "secret"))
        self.assertFalse(keys_match("", ""))
        self.assertTrue(keys_match("sleutel-é", "sleutel-é"))

    def test_startup_log_gives_key_lengths_and_flags_quotes(self) -> None:
        config = ServerConfig.from_env({"CONTROLLER_KEY": '"quoted-controller-key"', "HOLD_API_KEYS": "bot:0123456789abcdef"})
        with self.assertLogs("spiking_tool.server_config", level="INFO") as logs:
            config.log_summary()
        text = "\n".join(logs.output)
        self.assertIn("CONTROLLER_KEY is set (23 characters)", text)
        self.assertIn("CONTROLLER_KEY starts or ends with a quote character", text)
        self.assertIn("HOLD_API_KEYS[bot] is set (16 characters)", text)
        self.assertNotIn("HOLD_API_KEYS[bot] starts", text)
        self.assertNotIn("quoted-controller-key", text)
        self.assertNotIn("0123456789abcdef", text)

    def test_owner_lookup(self) -> None:
        config = ServerConfig(hold_api_keys={"bot-a": "0123456789abcdef", "bot-b": "fedcba9876543210"})
        self.assertEqual(config.owner_for_api_key("fedcba9876543210"), "bot-b")
        self.assertIsNone(config.owner_for_api_key("nope"))
        self.assertIsNone(config.owner_for_api_key(None))
        self.assertIsNone(ServerConfig().owner_for_api_key("anything"))

    def test_from_env(self) -> None:
        config = ServerConfig.from_env(
            {
                "PORT": "5050",
                "CONTROLLER_KEY": " ctrl ",
                "CLIENT_KEY": "cli",
                "REQUIRE_CLIENT_KEY": "true",
                "HOLD_API_KEYS": "bot:0123456789abcdef",
                "REGISTRY_PATH": "/data/clients.json",
                "HOLD_INVITE_WINDOW_SECONDS": "120",
                "HOLD_MAX_PER_KEY": "4",
                "HOLD_BOOT_TIMEOUT_SECONDS": "not-a-number",
            }
        )
        self.assertEqual((config.port, config.controller_key, config.client_key, config.require_client_key), (5050, "ctrl", "cli", True))
        self.assertEqual(config.registry_path, "/data/clients.json")
        # The fleet settings are kept beside the hold PC list unless a path is given.
        self.assertEqual(config.fleet_state_path, "/data/fleet.json")
        self.assertEqual(ServerConfig.from_env({"REGISTRY_PATH": "/data/clients.json", "FLEET_STATE_PATH": "/elsewhere/f.json"}).fleet_state_path, "/elsewhere/f.json")
        self.assertEqual(config.timings.invite_window, 120.0)
        self.assertEqual(config.timings.max_holds_per_owner, 4)
        self.assertEqual(config.timings.boot_timeout, 300.0)

    def test_defaults_match_todays_server(self) -> None:
        config = ServerConfig.from_env({})
        self.assertEqual((config.host, config.port), ("0.0.0.0", 5000))
        self.assertEqual((config.controller_key, config.client_key, config.require_client_key, config.hold_api_keys), ("", "", False, {}))
        # Without REGISTRY_PATH the state is kept in a data folder beside server.py, not in /data.
        self.assertEqual(config.registry_path, os.path.join(server_config.DEFAULT_STATE_DIR, "clients.json"))
        self.assertEqual(config.fleet_state_path, os.path.join(server_config.DEFAULT_STATE_DIR, "fleet.json"))
        self.assertEqual(os.path.dirname(server_config.DEFAULT_STATE_DIR), ROOT)
        with self.assertLogs("spiking_tool.server_config", level="WARNING") as logs:
            ServerConfig().log_summary()
        self.assertTrue(any("fleet settings" in line for line in logs.output))

    def test_a_path_that_cannot_be_written_falls_back_to_the_default_folder(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            blocker = os.path.join(folder, "not-a-folder")
            with open(blocker, "w", encoding="utf-8") as handle:
                handle.write("x")
            unusable = os.path.join(blocker, "clients.json")
            fallback_dir = os.path.join(folder, "data")
            with mock.patch.object(server_config, "DEFAULT_STATE_DIR", fallback_dir):
                with self.assertLogs("spiking_tool.server_config", level="WARNING") as logs:
                    config = ServerConfig.from_env({"REGISTRY_PATH": unusable}).with_writable_paths()
                self.assertEqual(config.registry_path, os.path.join(fallback_dir, "clients.json"))
                self.assertEqual(config.fleet_state_path, os.path.join(fallback_dir, "fleet.json"))
                self.assertTrue(os.path.isdir(fallback_dir))
                self.assertTrue(any("remove REGISTRY_PATH from .env" in line for line in logs.output))

                # A usable path is left alone, and its folder is created.
                usable = os.path.join(folder, "state", "clients.json")
                kept = ServerConfig.from_env({"REGISTRY_PATH": usable}).with_writable_paths()
                self.assertEqual(kept.registry_path, usable)
                self.assertTrue(os.path.isdir(os.path.join(folder, "state")))


if __name__ == "__main__":
    unittest.main()
