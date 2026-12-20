"""Socket.IO event handlers for spiking-tool game clients."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import traceback
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

import socketio

import sot
from sot.AntiAfkManager import AntiAfkManager
from sot.AutomationManager import AutomationManager
from sot.ConnectionManager import ConnectionManager
from sot.hold_game import SotHoldGame
from sot.invite_accept import InviteAcceptor
from sot.SessionLoadTracker import SessionLoadTracker
from spiking_tool.client_session import ClientSessionState
from spiking_tool.client_socket import safe_emit
from spiking_tool.client_logging import (
    attach_client_log_transport,
    client_log,
    start_client_log_pump,
)
from spiking_tool.display_check import check_display
from spiking_tool.hold_runner import PHASE_FAILED, PHASE_RELEASED, HoldJob, HoldRunner
from spiking_tool.periodic_checks import (
    PeriodicCheckContext,
    PeriodicCheckResult,
    PeriodicCheckRunner,
    default_periodic_checks,
)

logger = logging.getLogger(__name__)

# Backward-compatible alias
ClientState = ClientSessionState


# Winding down one part of the client may not hold up the exit for longer than this.
SHUTDOWN_STEP_SECONDS = 5.0


@dataclass
class ClientLifecycle:
    """How the rest of the client (the tray icon) asks for a clean exit.

    ``register_client_handlers`` fills in ``request_shutdown``; ``exit_hooks`` run just
    before the process ends.
    """

    request_shutdown: Optional[Callable[[str], Awaitable[None]]] = None
    exit_hooks: list[Callable[[], None]] = field(default_factory=list)
    # True while a hold is running (ending the client then closes the game first).
    in_hold: Optional[Callable[[], bool]] = None
    # Filled in on a hold PC: bring the virtual display in order (run before every hold).
    prepare_display: Optional[Callable[[], None]] = None
    # Filled in on a hold PC: check the screen again and tell the server the result.
    report_display_health: Optional[Callable[[], Awaitable[None]]] = None


def register_client_handlers(
    sio: socketio.AsyncClient,
    client_name: str,
    connection: ConnectionManager,
    automation: AutomationManager,
    anti_afk_manager: AntiAfkManager,
    state: Optional[ClientSessionState] = None,
    *,
    gamertag: str = "",
    invite_accept: Optional[str] = None,
    lifecycle: Optional[ClientLifecycle] = None,
) -> tuple[ClientSessionState, PeriodicCheckRunner, Optional[HoldRunner]]:
    """
    Wire the client to the server.

    With a ``gamertag`` the client can also run holds for the server (see
    ``spiking_tool/hold_runner.py``); the returned runner is ``None`` otherwise.
    """
    if state is None:
        state = ClientSessionState()

    identity = {"display_name": client_name}
    hold_runner: Optional[HoldRunner] = None
    hold_game: Optional[SotHoldGame] = None
    afk_stop_reason = {"message": ""}

    def in_hold() -> bool:
        """During a hold the PC belongs to the hold: fleet commands and spiking settings are ignored."""
        return hold_runner is not None and hold_runner.active

    def selected_client_names(data) -> list[str]:
        if isinstance(data, dict):
            return data.get("clients", [])
        return data

    def is_selected(data) -> bool:
        if in_hold():
            return False
        return identity["display_name"] in selected_client_names(data)

    async def emit_client_status(status, *, match: Optional[dict[str, Any]] = None) -> None:
        state.record_status(status, match=match)
        if match is not None:
            await safe_emit(sio, "update_status", {"status": status, "match": match})
        else:
            await safe_emit(sio, "update_status", status)

    async def emit_afk_status(payload: dict) -> None:
        state.record_afk_status(payload)
        await safe_emit(sio, "afk_status", payload)

    async def emit_afk_state(enabled: bool, preserve_status: bool = False) -> None:
        await safe_emit(
            sio,
            "afk_state",
            {"enabled": enabled, "preserve_status": preserve_status},
        )

    async def on_afk_state_changed(enabled: bool, preserve_status: bool = False) -> None:
        await emit_afk_state(enabled, preserve_status)

    async def sync_session_to_server() -> None:
        """Push remembered state after reconnecting to the server/controller."""
        if in_hold():
            # Spiking settings stay pinned off; only the hold and anti-AFK are reported.
            await emit_afk_state(anti_afk_manager.enabled, preserve_status=True)
            if state.last_afk_status is not None:
                await emit_afk_status(state.last_afk_status)
            return
        connection.region = sot.region_from_name(state.region_name)
        connection.portspike = state.portspike
        automation.ship = state.ship_type
        await safe_emit(sio, "region", state.region_name)
        await safe_emit(sio, "portspiking", state.portspike)
        await emit_client_status(
            state.last_status,
            match=state.last_match,
        )
        await safe_emit(sio, "ship_state", {"ship_type": state.ship_type})
        await emit_afk_state(anti_afk_manager.enabled, preserve_status=True)
        if state.last_afk_status is not None:
            await emit_afk_status(state.last_afk_status)
        await safe_emit(sio, "client_metric", _pending_resolution_metric(automation))
        client_log("Reconnected — restored session state to controller", "INFO")

    automation.set_status_emitter(emit_client_status)
    anti_afk_manager.set_status_callback(emit_afk_status)
    anti_afk_manager.set_log_callback(lambda message, level="INFO": client_log(f"[AFK] {message}", level))

    session_load = SessionLoadTracker(
        automation.screen,
        should_stop=lambda: automation.stop,
        log=lambda message, level="INFO": client_log(f"[Load] {message}", level),
    )
    automation.set_session_load_tracker(session_load)
    anti_afk_manager.set_session_load_tracker(session_load)

    async def on_periodic_check_failure(result: PeriodicCheckResult) -> None:
        client_log(
            f"[Health] {result.check_id}: {result.message}",
            result.level,
        )
        await emit_client_status(result.message)
        if anti_afk_manager.enabled:
            afk_stop_reason["message"] = result.message
            await anti_afk_manager.stop()

    periodic_checks = PeriodicCheckRunner(
        default_periodic_checks(automation.screen),
        context=PeriodicCheckContext(
            screen=automation.screen,
            on_failure=on_periodic_check_failure,
            should_run=lambda: anti_afk_manager.enabled,
            log=lambda message, level="INFO": client_log(f"[Health] {message}", level),
        ),
    )

    if gamertag:
        hold_game = SotHoldGame(
            gamertag=gamertag,
            sio=sio,
            automation=automation,
            connection=connection,
            anti_afk=anti_afk_manager,
            session_load=session_load,
            acceptor=InviteAcceptor(invite_accept, log=client_log, screen=automation.screen),
            remembered_portspike=lambda: state.portspike,
            log=client_log,
            before_display_check=lambda: lifecycle.prepare_display() if lifecycle is not None and lifecycle.prepare_display is not None else None,
        )

        async def emit_hold_event(event: str, data: dict) -> bool:
            return await safe_emit(sio, event, data)

        hold_runner = HoldRunner(hold_game, emit_hold_event, log=client_log)

    async def on_afk_state_changed(enabled: bool, preserve_status: bool = False) -> None:
        await emit_afk_state(enabled, preserve_status)
        if enabled:
            afk_stop_reason["message"] = ""
            client_log("[Health] Anti-AFK enabled — periodic checks will run now", "INFO")
        if hold_runner is not None:
            # While holding, anti-AFK stopping on its own (error, failed health check) fails the hold.
            message = afk_stop_reason["message"]
            last = state.last_afk_status or {}
            if not message and last.get("type") == "error":
                message = str(last.get("message") or "")
            await hold_runner.on_anti_afk_state(enabled, message)

    async def report_display_health() -> None:
        if hold_runner is None:
            return
        ok, problem = await asyncio.to_thread(check_display)
        if not ok:
            client_log(f"[Health] Display check failed: {problem}", "ERROR")
        await safe_emit(sio, "display_health", {"ok": ok, "message": problem})

    async def report_hold_state_after_connect() -> None:
        """Replay hold progress and report display health once the connection is usable.

        python-socketio marks the client connected only after the connect handler has returned,
        and safe_emit drops anything sent before that, so this runs as its own task.
        """
        for _ in range(200):
            if sio.connected:
                break
            await asyncio.sleep(0.05)
        else:
            return
        await hold_runner.on_connected()
        await report_display_health()

    anti_afk_manager.set_state_callback(on_afk_state_changed)
    periodic_checks.start()
    logger.info(
        "Periodic health checks registered (%s) — active while anti-AFK is enabled",
        ", ".join(periodic_checks.check_ids),
    )

    async def shutdown(source: str = "the controller") -> None:
        """End the client. Whatever goes wrong while winding down, the process still ends."""
        try:
            client_log(f"Shutdown requested from {source}", "INFO")
            if in_hold():
                # Do not leave the account on someone's ship when the client is killed mid-hold.
                client_log("[Hold] Client killed during a hold — closing the game", "WARNING")
                try:
                    await hold_runner.abort_for_shutdown()
                    await asyncio.wait_for(automation.close_game(), 45.0)
                except Exception:
                    logger.exception("Closing the game for shutdown failed")
            automation.stop = True
            for name, step in (("periodic checks", periodic_checks.stop), ("anti-AFK", anti_afk_manager.stop)):
                try:
                    await asyncio.wait_for(step(), SHUTDOWN_STEP_SECONDS)
                except Exception as error:  # pylint: disable=broad-except
                    logger.warning("Stopping %s for shutdown failed (%s: %s)", name, type(error).__name__, error)
            connection.stop()
        except BaseException:  # pylint: disable=broad-except
            logger.exception("Shutdown did not go cleanly; ending the client anyway")
        finally:
            if lifecycle is not None:
                for hook in lifecycle.exit_hooks:
                    try:
                        hook()
                    except Exception:  # pylint: disable=broad-except
                        logger.exception("Exit hook failed")
            try:
                logging.shutdown()  # write out the last log lines
            except Exception:  # pylint: disable=broad-except
                pass
            os._exit(0)

    if lifecycle is not None:
        lifecycle.request_shutdown = shutdown
        lifecycle.in_hold = in_hold
        lifecycle.report_display_health = report_display_health

    @sio.event()
    async def shutdown_client(data=None):
        del data
        await shutdown()

    @sio.event()
    async def connect():
        state.connected_once = True
        attach_client_log_transport(sio, identity["display_name"])
        start_client_log_pump()
        logger.info("Connected to server; restoring session state")
        await sync_session_to_server()
        if hold_runner is not None:
            asyncio.create_task(report_hold_state_after_connect())
        asyncio.create_task(automation.emit_resolution_metric(sio, force=True))

    @sio.event()
    async def disconnect():
        client_log(
            "Disconnected from server — local automation continues; will retry connection",
            "WARNING",
        )
        logger.warning("Disconnected from server; will retry connection")

    @sio.event()
    async def request_session_sync(data=None):
        del data
        logger.info("Controller online — re-syncing session state to server")
        await sync_session_to_server()

    @sio.event()
    async def anti_afk(data):
        if not isinstance(data, dict):
            return
        enabled = bool(data.get("enabled"))
        if in_hold():
            client_log("[AFK] Ignoring the controller's anti-AFK switch during a hold", "INFO")
            return
        client_log(f"[AFK] Controller set anti-AFK to {enabled}", "INFO")
        await anti_afk_manager.set_enabled(enabled)

    @sio.event()
    async def client_identity(data):
        identity["display_name"] = data["display_name"]
        attach_client_log_transport(sio, identity["display_name"])
        client_log(f"Assigned controller name: {identity['display_name']}", "INFO")

    async def run_if_selected(data, action: Callable[[], Awaitable[Any]]) -> None:
        if is_selected(data):
            await action()

    @sio.event()
    async def region(data):
        connection.region = sot.region_from_name(data)
        state.record_region(data)
        print(f"Region set to {connection.region.city}")

    @sio.event()
    async def portspiking(data):
        state.record_portspike(bool(data))
        if in_hold():
            # Remembered for after the hold; applying it now would drop the held connection.
            return
        connection.portspike = data
        if not data:
            connection.clear_disconnect()
        print(f"Portspiking set to {connection.portspike}")

    @sio.event()
    async def client_ship(data):
        if data["client"] != identity["display_name"] or in_hold():
            return
        ship_type = data["ship_type"]
        state.record_ship(ship_type)
        if automation.ship == ship_type:
            return
        await automation.set_ship(sio, ship_type)

    @sio.event()
    async def launch_game(data):
        await run_if_selected(data, lambda: automation.launch_game(sio, leave=False))

    @sio.event()
    async def sail(data):
        sail_delay = data.get("sail_delay_seconds", 0) if isinstance(data, dict) else 0

        async def action() -> None:
            if sail_delay > 0:
                await asyncio.sleep(sail_delay)
            connection.clear_disconnect()
            await automation.sail(sio, connection.portspike)
            if not connection.portspike:
                await session_load.start(emit_client_status)

        await run_if_selected(data, action)

    @sio.event()
    async def rejoin_session(data):
        if is_selected(data):
            if connection.portspike:
                connection.begin_portspike_cycle()
            else:
                connection.clear_disconnect()
            await automation.rejoin_session(
                sio,
                connection.portspike,
                port=state.prev_port,
            )

    @sio.event()
    async def reset(data):
        if is_selected(data):
            session_load.cancel()
            session_load.forget_match()
            if connection.portspike:
                connection.begin_portspike_cycle()
            else:
                connection.forget_last_match()
            await automation.reset(sio, leave=True, portspiking=connection.portspike)

    @sio.event()
    async def kill_game(data):
        await run_if_selected(data, lambda: automation.kill_game(sio))

    @sio.event()
    async def stop_functions(data):
        await run_if_selected(data, lambda: automation.stop_functions(sio))

    @sio.event()
    async def invite_request(data):
        if data["clients"] == identity["display_name"] and not in_hold():
            print("Inviting", data["person_to_invite"])
            await automation.invite_request(sio, data["person_to_invite"])

    @sio.event()
    async def forget_match(data):
        if is_selected(data):
            state.prev_port = None
            state.last_match = None
            session_load.cancel()
            session_load.forget_match()
            connection.forget_last_match()
            await emit_client_status("Pending...")
            client_log("Forgot last match", "INFO")

    @sio.event()
    async def fix_resolution(data):
        await run_if_selected(data, lambda: automation.report_game_resolution(sio))

    shutdown_requested = {"pending": False}

    @sio.event()
    async def hold_start(data):
        job = HoldJob.from_payload(data)
        if job is None:
            client_log(f"[Hold] Ignoring malformed hold_start: {data!r}", "WARNING")
            return
        if hold_runner is None:
            # The server only picks clients with a gamertag, so this should not happen.
            await safe_emit(sio, "hold_progress", {"hold_id": job.hold_id, "phase": PHASE_FAILED, "message": "client has no gamertag configured"})
            await safe_emit(sio, "hold_progress", {"hold_id": job.hold_id, "phase": PHASE_RELEASED})
            return
        client_log(f"[Hold] Starting hold {job.request_id} for {job.target}", "INFO")
        if shutdown_requested["pending"]:
            # The shutdown asked for after the previous hold is still counting down, and this hold needs the PC.
            shutdown_requested["pending"] = False
            client_log("[Hold] Cancelling the PC shutdown that was counting down", "WARNING")
            try:
                await asyncio.to_thread(subprocess.run, ["shutdown", "/a"], capture_output=True, timeout=15, check=False)
            except (OSError, subprocess.TimeoutExpired):
                logger.exception("Could not cancel the PC shutdown")
        await hold_runner.start(job)

    @sio.event()
    async def hold_end(data):
        if not isinstance(data, dict) or not isinstance(data.get("hold_id"), str):
            return
        if hold_runner is None:
            await safe_emit(sio, "hold_progress", {"hold_id": data["hold_id"], "phase": PHASE_RELEASED})
            return
        await hold_runner.end(data["hold_id"], str(data.get("reason") or ""))

    @sio.event()
    async def shutdown_pc(data=None):
        """The server woke this PC for a hold that is over (or the controller asked): power off."""
        if in_hold():
            client_log("[Hold] Ignoring a PC shutdown request during a hold", "WARNING")
            return
        reason = data.get("reason", "") if isinstance(data, dict) else ""
        client_log(f"Shutting this PC down in 60 seconds ({reason or 'requested by the server'})", "WARNING")
        try:
            subprocess.Popen(["shutdown", "/s", "/t", "60", "/c", "Spiking tool: hold finished, shutting down"])
            shutdown_requested["pending"] = True
        except OSError:
            logger.exception("Could not start the PC shutdown")

    async def on_join(match_data):
        try:
            game = f"{match_data['game_ip']}:{match_data['game_port']}"
            management = f"{match_data['management_ip']}:{match_data['management_port']}"
            client_log(f"Join match game={game} management={management}", "INFO")
            if in_hold():
                # The ship being held is not a spiking match: it is not reported or remembered.
                hold_game.note_join()
                return
            state.prev_port = int(match_data["management_port"])
            session_load.record_match(state.prev_port)
            state.record_status(match_data["management_port"], match=match_data)
            await safe_emit(sio, "join", match_data)
            if session_load.reset_waiting:
                await emit_client_status(session_load.waiting_to_load_status())
            elif session_load.monitoring and not session_load.loaded:
                await emit_client_status(session_load.loading_status())
        except Exception:
            traceback.print_exc()

    connection.events.join += on_join  # pylint: disable=no-member

    return state, periodic_checks, hold_runner


def _pending_resolution_metric(automation: AutomationManager) -> dict[str, str]:
    result = automation.screen.check_target_resolution()
    return {
        "metric": "resolution",
        "state": automation.resolution_metric_state(result),
    }
