"""Socket.IO event handlers for the controller window."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from controller_ui.main_window import ControllerWindow

logger = logging.getLogger(__name__)


def _log_roster_changes(controller: "ControllerWindow", roster: list[str]) -> None:
    current = {name for name in roster if name != "Controller"}
    previous = controller._connected_client_roster
    for name in sorted(current - previous):
        logger.info("Client connected: %s", name)
    for name in sorted(previous - current):
        logger.info("Client disconnected: %s", name)
    controller._connected_client_roster = current


def register_socket_handlers(controller: "ControllerWindow") -> None:
    @controller.sio.event()
    def connect():
        controller.set_connection_state("online")
        controller.request_client_roster()

    @controller.sio.event()
    def disconnect(*_args):
        controller.set_connection_state("offline", "retrying")

    @controller.sio.event()
    def connect_error(data=None):
        # The server's reason, for example a wrong controller key.
        reason = data.get("message") if isinstance(data, dict) else data
        controller.set_connection_state("offline", str(reason) if reason else "retrying")

    @controller.sio.event()
    def client_connect(data):
        _log_roster_changes(controller, data)
        # Region and port spiking are the server's settings; it gives them to a new client itself.
        controller.client_manager.sync_client_roster(data)
        controller.sort_client_list()
        controller.logging_tab.sync_client_list(controller._sorted_client_names())
        controller.schedule_row_fit()

    @controller.sio.event()
    def client_disconnect(data):
        _log_roster_changes(controller, data)
        controller.client_manager.sync_client_roster(data)
        controller.sort_client_list()
        controller.logging_tab.sync_client_list(controller._sorted_client_names())
        controller.schedule_row_fit()

    @controller.sio.event()
    def client_log(data):
        client_name = data["client"]
        message = data.get("message", "")
        if not message:
            return
        controller.log_store.append(client_name, message)
        controller.logging_tab.append_log(client_name, message)

    @controller.sio.event()
    def client_ship_state(data):
        client_name = data.get("client")
        ship_type = data.get("ship_type")
        if client_name and ship_type:
            controller.client_manager.set_client_ship_type(client_name, ship_type)

    @controller.sio.event()
    def update_status(data):
        controller.client_manager.set_client_status(
            data["client"],
            data["status"],
            match=data.get("match"),
            selected_region=controller.region_combo.currentText(),
        )
        controller.client_manager.update_biggest_match(
            controller.biggest_match_label,
            table=controller.client_table,
        )
        controller.schedule_row_fit()

    @controller.sio.event()
    def fleet_state(data):
        controller.apply_fleet_state(data)

    @controller.sio.event()
    def hold_state(data):
        controller.apply_hold_state(data)

    @controller.sio.event()
    def client_metric(data):
        controller.client_manager.set_client_metric(
            data["client"],
            data["metric"],
            data["state"],
        )

    @controller.sio.event()
    def afk_status(data):
        client_name = data.get("client")
        if not client_name:
            return
        payload = {key: value for key, value in data.items() if key != "client"}
        controller.client_manager.set_client_afk_status(client_name, payload)
        controller.refresh_afk_status_column_visibility()
        controller.schedule_row_fit()

    @controller.sio.event()
    def afk_state(data):
        controller.client_manager.set_client_afk_enabled(
            data["client"],
            bool(data.get("enabled")),
            preserve_status=bool(data.get("preserve_status")),
        )
        controller.refresh_afk_status_column_visibility()
        controller.schedule_row_fit()
