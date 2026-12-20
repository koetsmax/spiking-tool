"""Unit tests for the hold state machine (no network, no clock)."""

from __future__ import annotations

import unittest

from spiking_tool.holds import (
    PHASE_BOOTING,
    PHASE_FAILED,
    PHASE_HOLDING,
    PHASE_JOINING,
    PHASE_READY,
    PHASE_RELEASED,
    HoldManager,
    HoldTimings,
    iso_time,
)

TIMINGS = HoldTimings(
    max_boot_attempts=3,
    wake_timeout=240,
    wake_grace=60,
    boot_timeout=300,
    pre_gamertag_deadline=1200,
    invite_window=300,
    join_timeout=300,
    reconnect_grace=120,
    cleanup_timeout=300,
    max_holds_per_owner=2,
    shutdown_after_hold=600,
    finished_retention=3600,
)


def online(manager: HoldManager, gamertag: str, now: float = 0.0, **overrides) -> None:
    options = dict(name=gamertag, capable=True, holds_enabled=True, healthy=True, afk_enabled=False, wakeable=True, now=now)
    options.update(overrides)
    manager.client_online(gamertag, **options)


def bot_updates(effects) -> list[dict]:
    return [effect.data for effect in effects if effect.kind == "bot"]


def client_events(effects, event: str) -> list:
    return [effect for effect in effects if effect.kind == "client" and effect.event == event]


class HoldFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = HoldManager(TIMINGS)

    def start(self, request_id: str = "r1", owner: str = "bot", now: float = 10.0) -> dict:
        return self.manager.request(owner, request_id, {"player": "Dana"}, now)

    def test_happy_path_reports_every_state_in_order(self) -> None:
        online(self.manager, "HoldOne")
        self.manager.drain()

        ack = self.start()
        self.assertTrue(ack["accepted"])
        self.assertEqual(ack["state"], "booting")
        effects = self.manager.drain()
        starts = client_events(effects, "hold_start")
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0].target, "holdone")
        self.assertEqual(starts[0].data["hold_id"], "bot:r1")
        self.assertEqual(starts[0].data["for"], {"player": "Dana"})

        self.manager.client_progress("holdone", "bot:r1", PHASE_READY, {"gamertag": "HoldOne"}, 100.0)
        ready = bot_updates(self.manager.drain())[-1]
        self.assertEqual(ready["state"], "ready_for_invite")
        self.assertEqual(ready["gamertag"], "HoldOne")
        self.assertIn("invite_deadline_at", ready)

        self.manager.client_progress("holdone", "bot:r1", PHASE_JOINING, {}, 150.0)
        self.assertEqual(bot_updates(self.manager.drain())[-1]["state"], "joining")

        self.manager.client_progress("holdone", "bot:r1", PHASE_HOLDING, {}, 200.0)
        self.assertEqual(bot_updates(self.manager.drain())[-1]["state"], "holding")

        # No maximum hold time: a week of ticks changes nothing.
        self.manager.tick(200.0 + 7 * 86400)
        self.assertEqual(bot_updates(self.manager.drain()), [])
        self.assertEqual(self.manager.holds["bot:r1"].state, "holding")

        release = self.manager.release("bot", "r1", 700000.0)
        self.assertTrue(release["ok"])
        effects = self.manager.drain()
        done = bot_updates(effects)[-1]
        self.assertEqual((done["state"], done["reason"]), ("done", "released"))
        self.assertEqual(len(client_events(effects, "hold_end")), 1)

        # The PC stays reserved until it says it has cleaned up.
        self.assertFalse(self.start("r2", now=700001.0)["accepted"])
        self.manager.client_progress("holdone", "bot:r1", PHASE_RELEASED, {}, 700010.0)
        self.assertTrue(self.start("r2", now=700011.0)["accepted"])

    def test_gamertag_is_only_shown_from_ready_onwards(self) -> None:
        online(self.manager, "HoldOne")
        ack = self.start()
        self.assertNotIn("gamertag", ack)
        self.assertTrue(ack["slot"].startswith("pc-"))
        self.assertNotIn("holdone", ack["slot"])

    def test_request_refused_when_no_client_is_free(self) -> None:
        ack = self.start()
        self.assertEqual((ack["accepted"], ack["reason"]), (False, "no_free_client"))
        self.assertEqual(self.manager.holds, {})
        self.assertEqual(self.manager.drain(), [])

    def test_unusable_clients_are_not_picked(self) -> None:
        online(self.manager, "NoHolds", holds_enabled=False)
        online(self.manager, "OldClient", capable=False)
        online(self.manager, "NoDisplay", healthy=False)
        online(self.manager, "ManualAfk", afk_enabled=True)
        self.assertEqual(self.start()["reason"], "no_free_client")

    def test_invalid_requests(self) -> None:
        online(self.manager, "HoldOne")
        self.assertEqual(self.manager.request("bot", "", {"a": "b"}, 1.0)["reason"], "invalid_request")
        self.assertEqual(self.manager.request("bot", 5, {"a": "b"}, 1.0)["reason"], "invalid_request")
        self.assertEqual(self.manager.request("bot", "r1", None, 1.0)["reason"], "invalid_request")
        self.assertEqual(self.manager.request("bot", "r1", {"a": {"nested": 1}}, 1.0)["reason"], "invalid_request")
        self.assertEqual(self.manager.request("bot", "r1", {"a": "x" * 500}, 1.0)["reason"], "invalid_request")
        self.assertTrue(self.manager.request("bot", "r1", "plain label", 1.0)["accepted"])

    def test_duplicate_request_returns_the_same_hold(self) -> None:
        online(self.manager, "HoldOne")
        online(self.manager, "HoldTwo")
        self.start()
        self.manager.drain()
        again = self.start()
        self.assertTrue(again["accepted"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(len(self.manager.holds), 1)
        self.assertEqual(client_events(self.manager.drain(), "hold_start"), [])

    def test_per_key_limit(self) -> None:
        for name in ("A", "B", "C"):
            online(self.manager, name)
        self.assertTrue(self.start("r1")["accepted"])
        self.assertTrue(self.start("r2")["accepted"])
        self.assertEqual(self.start("r3")["reason"], "limit_reached")
        # Another key has its own allowance.
        self.assertTrue(self.start("r1", owner="other")["accepted"])

    def test_owners_cannot_touch_each_others_holds(self) -> None:
        online(self.manager, "HoldOne")
        self.start()
        self.assertEqual(self.manager.release("other", "r1", 20.0), {"ok": False, "reason": "unknown_request"})
        self.assertEqual(self.manager.sync("other"), [])
        self.assertEqual(len(self.manager.sync("bot")), 1)
        self.assertEqual(self.manager.holds["bot:r1"].state, "booting")

    def test_boot_failure_retries_on_another_client(self) -> None:
        online(self.manager, "A")
        online(self.manager, "B")
        self.start()
        self.manager.drain()

        self.manager.client_progress("a", "bot:r1", PHASE_FAILED, {"message": "game crashed"}, 60.0)
        effects = self.manager.drain()
        self.assertEqual(client_events(effects, "hold_start")[0].target, "b")
        update = bot_updates(effects)[-1]
        self.assertEqual((update["state"], update["attempt"]), ("booting", 2))
        self.assertEqual(self.manager.clients["a"].needs_attention, "game crashed")

        # A needs attention, so a new request cannot land there even once it has cleaned up.
        self.manager.client_progress("a", "bot:r1", PHASE_RELEASED, {}, 61.0)
        self.assertEqual(self.start("r2")["reason"], "no_free_client")
        self.manager.clear_attention("a")
        self.assertTrue(self.start("r2")["accepted"])

    def test_boot_timeout_then_no_other_client_fails_the_hold(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.drain()
        self.manager.tick(299.0)
        self.assertEqual(bot_updates(self.manager.drain()), [])
        self.manager.tick(300.0)
        effects = self.manager.drain()
        failed = bot_updates(effects)[-1]
        self.assertEqual((failed["state"], failed["reason"]), ("failed", "boot_failed"))
        self.assertEqual(len(client_events(effects, "hold_end")), 1)

    def test_attempts_are_capped(self) -> None:
        for name in ("A", "B", "C", "D"):
            online(self.manager, name)
        self.start(now=0.0)
        for attempt, key in enumerate(("a", "b", "c"), start=1):
            self.assertEqual(self.manager.holds["bot:r1"].client_key, key)
            self.assertEqual(self.manager.holds["bot:r1"].attempt, attempt)
            self.manager.client_progress(key, "bot:r1", PHASE_FAILED, {"message": "nope"}, float(attempt))
        hold = self.manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.reason), ("failed", "boot_failed"))
        self.assertIsNone(self.manager.clients["d"].busy_hold)

    def test_overall_deadline_before_a_gamertag(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        hold = self.manager.holds["bot:r1"]
        hold.phase_deadline = 99999.0  # only the overall deadline can fire
        self.manager.tick(1199.0)
        self.assertEqual(hold.state, "booting")
        self.manager.tick(1200.0)
        self.assertEqual((hold.state, hold.reason), ("failed", "boot_failed"))

    def test_no_retry_after_the_gamertag_went_out(self) -> None:
        online(self.manager, "A")
        online(self.manager, "B")
        self.start(now=0.0)
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 100.0)
        self.manager.drain()
        self.manager.tick(399.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "ready_for_invite")
        self.manager.tick(400.0)
        effects = self.manager.drain()
        failed = bot_updates(effects)[-1]
        self.assertEqual((failed["state"], failed["reason"]), ("failed", "invite_timeout"))
        self.assertEqual(client_events(effects, "hold_start"), [])
        self.assertIsNone(self.manager.clients["b"].busy_hold)

    def test_join_timeout_and_client_reported_reasons(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 10.0)
        self.manager.client_progress("a", "bot:r1", PHASE_JOINING, {}, 20.0)
        self.manager.tick(320.0)
        hold = self.manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.reason), ("failed", "join_timeout"))

        online(self.manager, "B")
        self.start("r2", now=400.0)
        self.manager.client_progress("b", "bot:r2", PHASE_READY, {}, 410.0)
        self.manager.client_progress("b", "bot:r2", PHASE_FAILED, {"reason": "beard_error", "message": "Lavenderbeard"}, 420.0)
        hold = self.manager.holds["bot:r2"]
        self.assertEqual((hold.state, hold.reason, hold.message), ("failed", "beard_error", "Lavenderbeard"))

    def test_client_cannot_invent_a_failure_reason(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 10.0)
        self.manager.client_progress("a", "bot:r1", PHASE_HOLDING, {}, 20.0)
        self.manager.client_progress("a", "bot:r1", PHASE_FAILED, {"reason": "released"}, 30.0)
        self.assertEqual(self.manager.holds["bot:r1"].reason, "afk_error")

    def test_progress_for_a_hold_the_client_does_not_own_is_rejected(self) -> None:
        online(self.manager, "A")
        online(self.manager, "B")
        self.start(now=0.0)
        self.manager.drain()
        self.manager.client_progress("b", "bot:r1", PHASE_READY, {"gamertag": "B"}, 10.0)
        effects = self.manager.drain()
        self.assertEqual(self.manager.holds["bot:r1"].state, "booting")
        self.assertEqual(client_events(effects, "hold_end")[0].target, "b")
        self.assertEqual(bot_updates(effects), [])

    def test_out_of_order_phases_are_ignored(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.client_progress("a", "bot:r1", PHASE_JOINING, {}, 5.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "booting")
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 10.0)
        self.manager.client_progress("a", "bot:r1", PHASE_HOLDING, {}, 20.0)
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 30.0)
        self.manager.client_progress("a", "bot:r1", PHASE_BOOTING, {"message": "late"}, 31.0)
        hold = self.manager.holds["bot:r1"]
        self.assertEqual(hold.state, "holding")
        self.assertNotEqual(hold.message, "late")

    def test_release_while_booting_and_release_twice(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        first = self.manager.release("bot", "r1", 5.0)
        self.assertEqual((first["state"], first["reason"]), ("done", "released"))
        self.manager.drain()
        second = self.manager.release("bot", "r1", 6.0)
        self.assertEqual((second["ok"], second["state"]), (True, "done"))
        self.assertEqual(self.manager.drain(), [])

    def test_exactly_one_terminal_update(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 10.0)
        self.manager.release("bot", "r1", 20.0)
        self.manager.client_progress("a", "bot:r1", PHASE_FAILED, {"reason": "invite_timeout"}, 21.0)
        self.manager.operator_stop(hold_id="bot:r1", now=22.0)
        self.manager.tick(5000.0)
        terminal = [update for update in bot_updates(self.manager.drain()) if update["state"] in ("done", "failed")]
        self.assertEqual(len(terminal), 1)

    def test_operator_stop(self) -> None:
        online(self.manager, "A")
        online(self.manager, "B")
        self.start("r1", now=0.0)
        self.start("r2", now=0.0)
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 10.0)
        self.manager.client_progress("a", "bot:r1", PHASE_HOLDING, {}, 20.0)
        self.assertTrue(self.manager.operator_stop(key="a", now=30.0))
        self.assertTrue(self.manager.operator_stop(hold_id="bot:r2", now=30.0))
        self.assertFalse(self.manager.operator_stop(hold_id="bot:r2", now=31.0))
        first, second = self.manager.holds["bot:r1"], self.manager.holds["bot:r2"]
        self.assertEqual((first.state, first.reason), ("done", "released_by_operator"))
        self.assertEqual((second.state, second.reason), ("failed", "cancelled_by_operator"))

    def test_cleanup_timeout_frees_a_silent_client(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.release("bot", "r1", 10.0)
        self.assertEqual(self.manager.clients["a"].busy_hold, "bot:r1")
        self.manager.tick(309.0)
        self.assertEqual(self.manager.clients["a"].busy_hold, "bot:r1")
        self.manager.tick(310.0)
        self.assertIsNone(self.manager.clients["a"].busy_hold)

    def test_finished_holds_are_forgotten_after_retention(self) -> None:
        online(self.manager, "A")
        self.start(now=0.0)
        self.manager.release("bot", "r1", 10.0)
        self.manager.tick(3000.0)
        self.assertIn("bot:r1", self.manager.holds)
        self.manager.tick(3610.0)
        self.assertNotIn("bot:r1", self.manager.holds)


class DisconnectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = HoldManager(TIMINGS)
        online(self.manager, "A")
        online(self.manager, "B")
        self.manager.request("bot", "r1", "x", 0.0)

    def to_holding(self) -> None:
        self.manager.client_progress("a", "bot:r1", PHASE_READY, {}, 10.0)
        self.manager.client_progress("a", "bot:r1", PHASE_HOLDING, {}, 20.0)
        self.manager.drain()

    def test_short_disconnect_keeps_the_hold(self) -> None:
        self.to_holding()
        self.manager.client_offline("a", 100.0)
        self.manager.tick(150.0)
        online(self.manager, "A", now=160.0, hold_status={"hold_id": "bot:r1", "phase": "holding"})
        self.manager.tick(1000.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "holding")
        self.assertEqual(bot_updates(self.manager.drain()), [])

    def test_long_disconnect_fails_the_hold_and_frees_the_client(self) -> None:
        self.to_holding()
        self.manager.client_offline("a", 100.0)
        self.manager.tick(219.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "holding")
        self.manager.tick(220.0)
        hold = self.manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.reason), ("failed", "client_disconnected"))
        self.assertIsNone(self.manager.clients["a"].busy_hold)

    def test_disconnect_while_booting_moves_to_another_client(self) -> None:
        self.manager.drain()
        self.manager.client_offline("a", 50.0)
        self.manager.tick(170.0)
        effects = self.manager.drain()
        self.assertEqual(client_events(effects, "hold_start")[0].target, "b")
        self.assertEqual(self.manager.holds["bot:r1"].attempt, 2)

    def test_client_restart_during_a_hold_fails_it(self) -> None:
        self.to_holding()
        self.manager.client_offline("a", 100.0)
        online(self.manager, "A", now=110.0, hold_status=None)
        hold = self.manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.reason), ("failed", "client_disconnected"))
        self.assertIsNone(self.manager.clients["a"].busy_hold)

    def test_client_restart_during_boot_retries_elsewhere(self) -> None:
        self.manager.drain()
        self.manager.client_offline("a", 50.0)
        online(self.manager, "A", now=60.0)
        effects = self.manager.drain()
        self.assertEqual(client_events(effects, "hold_start")[0].target, "b")
        self.assertIsNone(self.manager.clients["a"].busy_hold)
        self.assertTrue(self.manager.clients["a"].needs_attention)

    def test_client_reporting_an_ended_hold_is_told_to_stop(self) -> None:
        self.to_holding()
        self.manager.client_offline("a", 100.0)
        self.manager.release("bot", "r1", 105.0)
        self.manager.drain()
        online(self.manager, "A", now=110.0, hold_status={"hold_id": "bot:r1", "phase": "holding", "owner": "bot", "request_id": "r1", "for": "x"})
        ends = client_events(self.manager.drain(), "hold_end")
        self.assertEqual(ends[0].data, {"hold_id": "bot:r1", "reason": "stale"})
        self.assertEqual(self.manager.holds["bot:r1"].state, "done")

    def test_client_reconnecting_mid_cleanup_stays_reserved_until_released(self) -> None:
        self.to_holding()
        self.manager.release("bot", "r1", 30.0)
        self.manager.client_offline("a", 31.0)
        self.assertIsNone(self.manager.clients["a"].busy_hold)

        self.manager.request("bot", "r2", "x", 40.0)  # lands on b
        self.manager.client_progress("b", "bot:r2", PHASE_READY, {}, 41.0)
        self.manager.client_progress("b", "bot:r2", PHASE_HOLDING, {}, 42.0)
        self.manager.release("bot", "r2", 50.0)
        self.manager.drain()
        # b drops and returns while still getting off the ship.
        self.manager.clients["b"].online = False
        online(self.manager, "B", now=55.0, hold_status={"hold_id": "bot:r2", "phase": "cleanup"})
        self.assertEqual(self.manager.clients["b"].busy_hold, "bot:r2")
        self.manager.client_progress("b", "bot:r2", PHASE_RELEASED, {}, 60.0)
        self.assertIsNone(self.manager.clients["b"].busy_hold)

    def test_repeated_boot_message_is_not_resent(self) -> None:
        self.manager.drain()
        self.manager.client_progress("a", "bot:r1", PHASE_BOOTING, {"message": "Starting the game"}, 5.0)
        self.assertEqual(len(bot_updates(self.manager.drain())), 1)
        self.manager.client_progress("a", "bot:r1", PHASE_BOOTING, {"message": "Starting the game"}, 6.0)
        self.assertEqual(bot_updates(self.manager.drain()), [])

    def test_offline_while_cleaning_up_frees_the_client(self) -> None:
        self.to_holding()
        self.manager.release("bot", "r1", 30.0)
        self.assertEqual(self.manager.clients["a"].busy_hold, "bot:r1")
        self.manager.client_offline("a", 40.0)
        self.assertIsNone(self.manager.clients["a"].busy_hold)


class RestartRestoreTests(unittest.TestCase):
    def test_running_hold_is_restored_after_a_server_restart(self) -> None:
        manager = HoldManager(TIMINGS)
        status = {"hold_id": "bot:r1", "phase": "holding", "owner": "bot", "request_id": "r1", "for": {"player": "Dana"}}
        online(manager, "A", now=5.0, hold_status=status)
        hold = manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.client_key, hold.gamertag), ("holding", "a", "A"))
        self.assertEqual(manager.clients["a"].busy_hold, "bot:r1")
        update = bot_updates(manager.drain())[-1]
        self.assertEqual((update["request_id"], update["state"]), ("r1", "holding"))
        self.assertTrue(manager.release("bot", "r1", 10.0)["ok"])

    def test_half_started_hold_is_not_restored(self) -> None:
        manager = HoldManager(TIMINGS)
        status = {"hold_id": "bot:r1", "phase": "ready", "owner": "bot", "request_id": "r1", "for": "x"}
        online(manager, "A", now=5.0, hold_status=status)
        self.assertEqual(manager.holds, {})
        self.assertEqual(len(client_events(manager.drain(), "hold_end")), 1)

    def test_mismatched_restore_data_is_rejected(self) -> None:
        manager = HoldManager(TIMINGS)
        status = {"hold_id": "bot:r1", "phase": "holding", "owner": "someone", "request_id": "else", "for": "x"}
        online(manager, "A", now=5.0, hold_status=status)
        self.assertEqual(manager.holds, {})


class WakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = HoldManager(TIMINGS)
        self.manager.register_known_client("Sleepy", name="PC-1", holds_enabled=True, wakeable=True)
        self.manager.register_known_client("NoMac", name="PC-2", holds_enabled=True, wakeable=False)
        self.manager.register_known_client("OptedOut", name="PC-3", holds_enabled=False, wakeable=True)

    def test_sleeping_pc_is_woken_then_started(self) -> None:
        ack = self.manager.request("bot", "r1", "x", 0.0)
        self.assertTrue(ack["accepted"])
        effects = self.manager.drain()
        self.assertEqual([effect.target for effect in effects if effect.kind == "wake"], ["sleepy"])
        self.assertEqual(client_events(effects, "hold_start"), [])

        online(self.manager, "Sleepy", now=90.0)
        effects = self.manager.drain()
        self.assertEqual(client_events(effects, "hold_start")[0].target, "sleepy")
        # The game boot gets its own full timeout once the PC is up.
        self.manager.tick(380.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "booting")
        self.assertEqual(self.manager.holds["bot:r1"].attempt, 1)

    def test_online_clients_are_preferred_over_waking(self) -> None:
        online(self.manager, "Awake")
        self.manager.drain()
        self.manager.request("bot", "r1", "x", 0.0)
        effects = self.manager.drain()
        self.assertEqual([effect for effect in effects if effect.kind == "wake"], [])
        self.assertEqual(client_events(effects, "hold_start")[0].target, "awake")

    def test_wake_timeout_fails_when_nothing_else_is_available(self) -> None:
        self.manager.request("bot", "r1", "x", 0.0)
        self.manager.tick(239.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "booting")
        self.manager.tick(240.0)
        hold = self.manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.reason), ("failed", "boot_failed"))
        self.assertTrue(self.manager.clients["sleepy"].needs_attention)
        self.assertIsNone(self.manager.clients["sleepy"].busy_hold)

    def test_woken_pc_that_cannot_hold_counts_as_a_failed_attempt(self) -> None:
        self.manager.request("bot", "r1", "x", 0.0)
        online(self.manager, "Sleepy", now=60.0, healthy=False)
        hold = self.manager.holds["bot:r1"]
        self.assertEqual((hold.state, hold.reason), ("failed", "boot_failed"))

    def test_woken_pc_is_shut_down_after_its_hold_but_a_manual_one_is_not(self) -> None:
        self.manager.request("bot", "r1", "x", 0.0)
        online(self.manager, "Sleepy", now=60.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_READY, {}, 100.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_HOLDING, {}, 200.0)
        self.manager.release("bot", "r1", 300.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_RELEASED, {}, 320.0)
        self.manager.drain()
        self.manager.tick(919.0)
        self.assertEqual([effect for effect in self.manager.drain() if effect.kind == "shutdown_pc"], [])
        self.manager.tick(920.0)
        self.assertEqual([effect.target for effect in self.manager.drain() if effect.kind == "shutdown_pc"], ["sleepy"])
        self.manager.tick(2000.0)
        self.assertEqual([effect for effect in self.manager.drain() if effect.kind == "shutdown_pc"], [])

        online(self.manager, "Manual", now=0.0)
        self.manager.request("bot", "r2", "x", 3000.0)
        hold = self.manager.holds["bot:r2"]
        self.manager.release("bot", "r2", 3010.0)
        self.assertEqual(hold.client_key, "manual")
        self.manager.client_progress("manual", "bot:r2", PHASE_RELEASED, {}, 3020.0)
        self.manager.drain()
        self.manager.tick(9000.0)
        self.assertEqual([effect for effect in self.manager.drain() if effect.kind == "shutdown_pc"], [])

    def test_new_hold_cancels_the_pending_shutdown(self) -> None:
        self.manager.request("bot", "r1", "x", 0.0)
        online(self.manager, "Sleepy", now=60.0)
        self.manager.release("bot", "r1", 100.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_RELEASED, {}, 110.0)
        self.manager.request("bot", "r2", "x", 500.0)
        self.manager.drain()
        self.manager.tick(800.0)
        self.assertEqual([effect for effect in self.manager.drain() if effect.kind == "shutdown_pc"], [])

    def wakes(self) -> list[str]:
        return [effect.target for effect in self.manager.drain() if effect.kind == "wake"]

    def shutdowns(self) -> list[str]:
        return [effect.target for effect in self.manager.drain() if effect.kind == "shutdown_pc"]

    def test_a_pc_that_just_disconnected_is_woken_only_after_the_grace_period(self) -> None:
        online(self.manager, "Sleepy", now=0.0)
        self.manager.client_offline("sleepy", 100.0)
        ack = self.manager.request("bot", "r1", "x", 110.0)
        self.assertTrue(ack["accepted"])
        self.assertIn("finish shutting down", ack["message"])
        self.assertEqual(self.wakes(), [])
        self.manager.tick(159.0)
        self.assertEqual(self.wakes(), [])
        self.manager.tick(160.0)
        effects = self.manager.drain()
        self.assertEqual([effect.target for effect in effects if effect.kind == "wake"], ["sleepy"])
        self.assertEqual(bot_updates(effects)[-1]["message"], "Waking the PC")
        self.manager.tick(170.0)
        self.assertEqual(self.wakes(), [])  # sent once
        # The time the PC gets to wake up counts from the packet, not from the request.
        self.manager.tick(399.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "booting")
        self.manager.tick(400.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "failed")

    def test_a_pc_that_has_been_off_for_a_while_is_woken_at_once(self) -> None:
        online(self.manager, "Sleepy", now=0.0)
        self.manager.client_offline("sleepy", 100.0)
        self.manager.request("bot", "r1", "x", 160.0)
        self.assertEqual(self.wakes(), ["sleepy"])

    def test_a_held_back_wake_is_dropped_when_its_hold_is_released_first(self) -> None:
        online(self.manager, "Sleepy", now=0.0)
        self.manager.client_offline("sleepy", 100.0)
        self.manager.request("bot", "r1", "x", 110.0)
        self.manager.release("bot", "r1", 120.0)
        self.manager.tick(200.0)
        self.assertEqual(self.wakes(), [])
        # Switched on by hand later, it is not shut down: the server never woke it.
        online(self.manager, "Sleepy", now=1000.0)
        self.manager.tick(5000.0)
        self.assertEqual(self.shutdowns(), [])

    def test_a_manual_wake_is_held_back_too(self) -> None:
        online(self.manager, "Sleepy", now=0.0)
        self.manager.client_offline("sleepy", 100.0)
        self.assertEqual(self.manager.manual_wake("sleepy", 110.0), 50.0)
        self.assertEqual(self.wakes(), [])
        self.manager.tick(160.0)
        self.assertEqual(self.wakes(), ["sleepy"])
        self.assertEqual(self.manager.manual_wake("sleepy", 500.0), 0.0)
        self.assertEqual(self.wakes(), ["sleepy"])

    def test_the_controller_can_follow_a_wake(self) -> None:
        def wake_status():
            return next(entry for entry in self.manager.snapshot()["pool"] if entry["key"] == "sleepy")["wake"]

        online(self.manager, "Sleepy", now=0.0)
        self.manager.client_offline("sleepy", 100.0)
        self.assertIsNone(wake_status())
        self.manager.manual_wake("sleepy", 110.0)
        self.assertEqual(wake_status(), {"state": "held", "at": iso_time(160.0)})
        self.manager.drain()
        self.manager.tick(160.0)
        self.assertEqual(wake_status(), {"state": "sent", "at": iso_time(160.0)})
        self.assertIn("controller", [effect.kind for effect in self.manager.drain()])
        self.manager.tick(399.0)
        self.assertEqual(wake_status()["state"], "sent")
        self.manager.tick(400.0)
        self.assertEqual(wake_status(), {"state": "failed", "at": iso_time(160.0)})
        self.assertIn("controller", [effect.kind for effect in self.manager.drain()])
        self.manager.manual_wake("sleepy", 1000.0)
        self.assertEqual(wake_status(), {"state": "sent", "at": iso_time(1000.0)})
        online(self.manager, "Sleepy", now=1060.0)
        self.assertIsNone(wake_status())

    def test_a_woken_pc_stays_on_after_a_hold_that_did_not_end_by_the_bot(self) -> None:
        # The hold fails on the PC.
        self.manager.request("bot", "r1", "x", 0.0)
        online(self.manager, "Sleepy", now=60.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_READY, {}, 100.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_FAILED, {"reason": "join_timeout"}, 200.0)
        self.manager.client_progress("sleepy", "bot:r1", PHASE_RELEASED, {}, 210.0)
        self.assertEqual(self.manager.holds["bot:r1"].state, "failed")
        self.manager.tick(5000.0)
        self.assertEqual(self.shutdowns(), [])

        # The next hold on the same PC is stopped from the controller.
        self.manager.request("bot", "r2", "x", 5100.0)
        self.manager.client_progress("sleepy", "bot:r2", PHASE_READY, {}, 5200.0)
        self.manager.client_progress("sleepy", "bot:r2", PHASE_HOLDING, {}, 5300.0)
        self.assertTrue(self.manager.operator_stop(hold_id="bot:r2", now=5400.0))
        self.manager.client_progress("sleepy", "bot:r2", PHASE_RELEASED, {}, 5410.0)
        self.manager.tick(9000.0)
        self.assertEqual(self.shutdowns(), [])

        # A later hold the bot releases does shut it down: the server woke this PC.
        self.manager.request("bot", "r3", "x", 9100.0)
        self.manager.client_progress("sleepy", "bot:r3", PHASE_READY, {}, 9200.0)
        self.manager.client_progress("sleepy", "bot:r3", PHASE_HOLDING, {}, 9300.0)
        self.manager.release("bot", "r3", 9400.0)
        self.manager.client_progress("sleepy", "bot:r3", PHASE_RELEASED, {}, 9410.0)
        self.manager.tick(10009.0)
        self.assertEqual(self.shutdowns(), [])
        self.manager.tick(10010.0)
        self.assertEqual(self.shutdowns(), ["sleepy"])

    def test_forget_only_removes_idle_offline_pcs(self) -> None:
        online(self.manager, "Awake")
        self.assertFalse(self.manager.forget_client("awake"))
        self.assertTrue(self.manager.forget_client("nomac"))
        self.assertNotIn("nomac", self.manager.clients)
        self.manager.request("bot", "r1", "x", 0.0)
        self.manager.request("bot", "r2", "x", 0.0)
        self.assertFalse(self.manager.forget_client("sleepy"))


class PreferenceTests(unittest.TestCase):
    """Which PC gets a hold: the newest generation in the client name first."""

    def setUp(self) -> None:
        self.manager = HoldManager(TIMINGS)

    def request(self, request_id: str, now: float = 0.0) -> str:
        self.assertTrue(self.manager.request(f"bot-{request_id}", request_id, "x", now)["accepted"])
        return self.manager.holds[f"bot-{request_id}:{request_id}"].client_key

    def test_a_g6_is_woken_although_a_g4_is_already_on(self) -> None:
        online(self.manager, "Alpha", name="G4-SOT1")
        self.manager.register_known_client("Zulu", name="G6-SOT1", holds_enabled=True, wakeable=True)
        self.manager.drain()
        self.assertEqual(self.request("r1"), "zulu")
        effects = self.manager.drain()
        self.assertEqual([effect.target for effect in effects if effect.kind == "wake"], ["zulu"])
        self.assertEqual(client_events(effects, "hold_start"), [])
        # With every G6 taken, the G4 that is on gets the next one.
        self.assertEqual(self.request("r2"), "alpha")

    def test_within_a_generation_a_pc_that_is_on_goes_first(self) -> None:
        self.manager.register_known_client("Alpha", name="G6-SOT1", holds_enabled=True, wakeable=True)
        online(self.manager, "Bravo", name="G6-SOT2")
        online(self.manager, "Charlie", name="G4-SOT1")
        self.assertEqual([self.request("r1"), self.request("r2"), self.request("r3")], ["bravo", "alpha", "charlie"])

    def test_a_g6_that_does_not_wake_up_is_replaced_by_the_next_pc(self) -> None:
        online(self.manager, "Alpha", name="G4-SOT1")
        self.manager.register_known_client("Zulu", name="G6-SOT1", holds_enabled=True, wakeable=True)
        self.request("r1")
        self.manager.tick(240.0)
        hold = self.manager.holds["bot-r1:r1"]
        self.assertEqual((hold.state, hold.client_key, hold.attempt), ("booting", "alpha", 2))

    def test_names_without_a_generation_keep_the_old_order(self) -> None:
        self.manager.register_known_client("Alpha", name="HoldPC-1", holds_enabled=True, wakeable=True)
        online(self.manager, "Bravo", name="HoldPC-2")
        self.assertEqual([self.request("r1"), self.request("r2")], ["bravo", "alpha"])


class SnapshotTests(unittest.TestCase):
    def test_snapshot_lists_open_holds_and_the_pool(self) -> None:
        manager = HoldManager(TIMINGS)
        online(manager, "A")
        manager.register_known_client("B", name="PC-B", holds_enabled=True, wakeable=True)
        manager.request("bot", "r1", {"player": "Dana"}, 0.0)
        snapshot = manager.snapshot()
        self.assertEqual([hold["hold_id"] for hold in snapshot["holds"]], ["bot:r1"])
        self.assertEqual(snapshot["holds"][0]["for"], {"player": "Dana"})
        self.assertEqual([entry["key"] for entry in snapshot["pool"]], ["a", "b"])
        self.assertEqual(snapshot["pool"][0]["busy_hold"], "bot:r1")
        manager.release("bot", "r1", 1.0)
        self.assertEqual(manager.snapshot()["holds"], [])


if __name__ == "__main__":
    unittest.main()
