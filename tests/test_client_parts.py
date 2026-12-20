"""Client helpers that are plain Python: display verdicts, Wake-on-LAN identity, invite routes."""

from __future__ import annotations

import importlib.util
import os
import socket
import sys
import tempfile
import unittest
from collections import namedtuple

from spiking_tool.display_check import DisplayDiagnostics
from spiking_tool.net_identity import local_ip_towards, pick_interface, wake_identity

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_invite_accept():
    """sot/__init__ imports Windows-only modules, so load this one file directly."""
    spec = importlib.util.spec_from_file_location("invite_accept_under_test", os.path.join(ROOT, "sot", "invite_accept.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


invite_accept = load_invite_accept()
Address = namedtuple("Address", "family address netmask broadcast")
AF_LINK = -1


def diagnostics(**overrides) -> DisplayDiagnostics:
    values = dict(session_locked=False, input_desktop="Default", primary_width=1920, primary_height=1080, monitor_count=1, active_displays=("Virtual Display Driver",), grab_ok=True, grab_error="")
    values.update(overrides)
    return DisplayDiagnostics(**values)


class DisplayVerdictTests(unittest.TestCase):
    def test_healthy_virtual_display(self) -> None:
        result = diagnostics()
        self.assertTrue(result.ok)
        self.assertEqual(result.problem, "")
        self.assertTrue(result.virtual_display_detected)
        self.assertIn("grab=ok", result.summary())

    def test_each_failure_is_named(self) -> None:
        self.assertIn("locked", diagnostics(session_locked=True, input_desktop="Winlogon").problem)
        self.assertIn("no active display", diagnostics(monitor_count=0, active_displays=()).problem)
        self.assertIn("no active display", diagnostics(active_displays=()).problem)
        self.assertIn("640x480", diagnostics(primary_width=640, primary_height=480).problem)
        self.assertIn("screen grab failed", diagnostics(grab_ok=False, grab_error="screen grab failed").problem)
        self.assertFalse(diagnostics(grab_ok=False).ok)

    def test_a_locked_session_is_reported_before_its_side_effects(self) -> None:
        result = diagnostics(session_locked=True, grab_ok=False, monitor_count=0, active_displays=())
        self.assertIn("locked", result.problem)


class WakeIdentityTests(unittest.TestCase):
    INTERFACES = {
        "Loopback": [Address(socket.AF_INET, "127.0.0.1", "255.0.0.0", None)],
        "Wi-Fi": [Address(AF_LINK, "11-22-33-44-55-66", None, None), Address(socket.AF_INET, "10.0.0.7", "255.255.255.0", None)],
        "Ethernet": [
            Address(AF_LINK, "AA-BB-CC-DD-EE-01", None, None),
            Address(socket.AF_INET6, "fe80::1", None, None),
            Address(socket.AF_INET, "192.168.1.40", "255.255.255.0", None),
        ],
    }

    def test_picks_the_card_that_owns_the_address(self) -> None:
        self.assertEqual(pick_interface("192.168.1.40", self.INTERFACES), ("aa:bb:cc:dd:ee:01", "192.168.1.255"))
        self.assertEqual(pick_interface("10.0.0.7", self.INTERFACES), ("11:22:33:44:55:66", "10.0.0.255"))

    def test_reported_broadcast_is_preferred_over_the_computed_one(self) -> None:
        interfaces = {"Ethernet": [Address(AF_LINK, "aa:bb:cc:dd:ee:01", None, None), Address(socket.AF_INET, "192.168.1.40", "255.255.0.0", "192.168.1.255")]}
        self.assertEqual(pick_interface("192.168.1.40", interfaces)[1], "192.168.1.255")

    def test_unknown_address_or_missing_mac(self) -> None:
        self.assertEqual(pick_interface("", self.INTERFACES), ("", ""))
        self.assertEqual(pick_interface("172.16.0.1", self.INTERFACES), ("", ""))
        self.assertEqual(pick_interface("127.0.0.1", self.INTERFACES), ("", "127.255.255.255"))

    def test_local_ip_lookup_never_raises(self) -> None:
        self.assertEqual(local_ip_towards(""), "")
        self.assertEqual(local_ip_towards("http://127.0.0.1:5000"), "127.0.0.1")
        self.assertIsInstance(local_ip_towards("http://name.invalid"), str)
        self.assertEqual(wake_identity("http://127.0.0.1:5000", self.INTERFACES), ("", "127.255.255.255"))
        self.assertEqual(wake_identity("http://127.0.0.1:5000", {"broken": [object()]}), ("", ""))


class InviteRouteTests(unittest.TestCase):
    def test_default_is_automatic(self) -> None:
        self.assertEqual(invite_accept.parse_method(None), "auto")
        self.assertEqual(invite_accept.parse_method("  "), "auto")
        self.assertEqual(invite_accept.parse_method("Manual"), "manual")

    def test_unknown_and_removed_routes_fall_back_to_manual(self) -> None:
        for setting in ("telepathy", "guide", "keys: enter"):
            with self.assertRaises(ValueError, msg=setting):
                invite_accept.parse_method(setting)
            logged: list[tuple[str, str]] = []
            acceptor = invite_accept.InviteAcceptor(setting, log=lambda message, level: logged.append((message, level)))
            self.assertEqual(acceptor.method, "manual")
            self.assertEqual(logged[0][1], "ERROR")
            self.assertIn(setting, logged[0][0])

    def test_the_built_in_template_ships_with_the_code(self) -> None:
        self.assertTrue(os.path.isfile(invite_accept.BUILT_IN_INVITE_IMAGE))
        with open(os.path.join(ROOT, "client.spec"), encoding="utf-8") as spec:
            self.assertIn("'sot', 'templates', 'accept_invite.png'", spec.read())

    def test_a_template_in_img_replaces_the_built_in_one(self) -> None:
        here = os.getcwd()
        with tempfile.TemporaryDirectory() as folder:
            os.chdir(folder)
            try:
                self.assertEqual(invite_accept.invite_image_path(), invite_accept.BUILT_IN_INVITE_IMAGE)
                os.mkdir("img")
                with open(invite_accept.INVITE_IMAGE, "wb") as image:
                    image.write(b"png")
                self.assertEqual(invite_accept.invite_image_path(), invite_accept.INVITE_IMAGE)
            finally:
                os.chdir(here)


class FakeScreen:
    def __init__(self, visible: bool = False) -> None:
        self.visible = visible
        self.looked_for: list[str] = []

    def screen_visible(self, image_path: str) -> bool:
        self.looked_for.append(image_path)
        return self.visible


class InviteAcceptorTests(unittest.IsolatedAsyncioTestCase):
    def acceptor(self, setting, screen, image="invite.png"):
        self.pressed = 0
        self.logged: list[tuple[str, str]] = []

        def press() -> None:
            self.pressed += 1

        return invite_accept.InviteAcceptor(setting, log=lambda message, level: self.logged.append((message, level)), screen=screen, press_enter=press, find_image=lambda: image)

    async def test_manual_route_touches_nothing(self) -> None:
        screen = FakeScreen(visible=True)
        acceptor = self.acceptor("manual", screen)
        await acceptor.prepare()
        await acceptor.attempt()
        acceptor.close()
        self.assertEqual((self.pressed, screen.looked_for), (0, []))
        self.assertEqual(self.logged[0][1], "WARNING")

    async def test_enter_is_pressed_only_while_the_invite_is_on_screen(self) -> None:
        screen = FakeScreen(visible=False)
        acceptor = self.acceptor(None, screen)
        await acceptor.prepare()
        await acceptor.attempt()
        self.assertEqual((self.pressed, screen.looked_for), (0, ["invite.png"]))
        screen.visible = True
        await acceptor.attempt()
        self.assertEqual(self.pressed, 1)
        self.assertIn("pressing Enter", self.logged[-1][0])
        screen.visible = False
        await acceptor.attempt()
        self.assertEqual(self.pressed, 1)

    async def test_nothing_is_pressed_outside_the_wait_for_the_invite(self) -> None:
        screen = FakeScreen(visible=True)
        acceptor = self.acceptor("auto", screen)
        await acceptor.attempt()
        await acceptor.prepare()
        acceptor.close()
        await acceptor.attempt()
        self.assertEqual((self.pressed, screen.looked_for), (0, []))

    async def test_a_missing_template_means_someone_accepts_by_hand(self) -> None:
        screen = FakeScreen(visible=True)
        acceptor = self.acceptor("auto", screen, image=None)
        await acceptor.prepare()
        await acceptor.attempt()
        self.assertEqual(self.pressed, 0)
        self.assertEqual(self.logged[0][1], "WARNING")
        self.assertIn("template is missing", self.logged[0][0])


if __name__ == "__main__":
    unittest.main()
