from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from controller_ui.client_columns import (
    fit_client_rows,
    CLIENT_TABLE_COLUMNS,
    configure_client_table,
    populate_client_row,
)
from controller_ui.client_log_store import ClientLogStore
from controller_ui.client_manager import ClientManager
from controller_ui.controller_config import load_controller_config
from controller_ui.holds_tab import HoldsTab
from controller_ui.logging_tab import LoggingTab
from controller_ui.socket_handlers import register_socket_handlers
from sot.Region import core_regions
from threadedsio import ThreadedSocketClient

_TIP_REJOIN_REQUIRES_PORT_SPIKE = "Rejoin session requires Port spike to be enabled."
_TIP_AUTO_SPIKE_BLOCKS_MANUAL = (
    "Disabled while Auto spike mode is running — the server resets and sails automatically."
)
_TIP_DESIRED_PORT_BLOCKS_MANUAL = (
    "Disabled while Desired port mode is running — the server resets and sails automatically."
)
_AUTOMATION_WAITING_FOR_SERVER = "Waiting for the fleet settings from the server…"
_TIP_AUTO_SPIKE_BLOCKS_DESIRED_PORT = "Turn off Auto spike mode to use Desired port mode."
_TIP_DESIRED_PORT_BLOCKS_AUTO_SPIKE = "Turn off Desired port mode to use Auto spike mode."
_TIP_ENTER_PORT = "Enter a port, then click ✓ or click away from the field."
_TIP_ENTER_SHIP_COUNT = "Enter the number of ships, then click ✓ or click away from the field."
_TIP_APPLY_VALUE = "Apply value"


class ControllerWindow(QMainWindow):
    def __init__(self, sio=None):
        super().__init__()
        self.setWindowTitle("Spiking Tool — Controller")
        self.resize(1280, 680)
        self.setMinimumSize(860, 460)

        # Server URL and controller key come from controller.toml / environment (see controller_config).
        self.config = load_controller_config()
        self.sio = sio or ThreadedSocketClient(
            url=self.config.url,
            auth=self.config.auth(),
            autostart=False,
        )
        self.client_manager = ClientManager()
        self.log_store = ClientLogStore()
        self._connected_client_roster: set[str] = set()
        # The fleet settings below belong to the server (spiking_tool/fleet.py). These are copies
        # of its last "fleet_state"; a change in a widget is sent to the server, never acted on here.
        self.desired_port_mode = False
        self.desired_port = None
        self.auto_spike_mode = False
        self.number_of_ships = None
        self.fleet_state_received = False
        # True while widgets are being set from the server, so that does not echo back as a change.
        self._applying_fleet_state = False
        self.person_to_invite = None
        self._action_buttons: dict[str, QPushButton] = {}
        self._ship_sail_cooldown_spinboxes: dict[str, QDoubleSpinBox] = {}

        self._build_ui()
        register_socket_handlers(self)
        if hasattr(self.sio, "start"):
            self.sio.start()
        self._update_control_states()

        self._afk_countdown_timer = QTimer(self)
        self._afk_countdown_timer.setInterval(1000)
        self._afk_countdown_timer.timeout.connect(self.client_manager.tick_afk_countdowns)
        self._afk_countdown_timer.start()

    def request_client_roster(self) -> None:
        self.sio.emit("request_roster")

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(12, 8, 12, 8)
        root_layout.setSpacing(12)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        root_layout.addWidget(splitter)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._scrollable(self._build_manual_tab()), "Manual")
        self.tabs.addTab(self._scrollable(self._build_automated_tab()), "Automated")
        self.logging_tab = LoggingTab(self.log_store)
        self.tabs.addTab(self.logging_tab, "Logging")
        self.holds_tab = HoldsTab(self)
        self.tabs.addTab(self.holds_tab, "Holds")
        self.tabs.addTab(self._scrollable(self._build_debug_tab()), "Debug")
        # Every tab name stays readable: the side panel is never narrower than its tab bar.
        self.tabs.setUsesScrollButtons(False)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.setMinimumWidth(max(320, self.tabs.tabBar().sizeHint().width() + 8))
        self.tabs.currentChanged.connect(self._on_main_tab_changed)
        splitter.addWidget(self.tabs)

        self.clients_panel = QFrame()
        self.clients_panel.setObjectName("clientsPanel")
        clients_layout = QVBoxLayout(self.clients_panel)
        clients_layout.setContentsMargins(12, 10, 12, 12)
        clients_layout.setSpacing(8)

        header_row = QWidget()
        header_layout = QHBoxLayout(header_row)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(6)
        title = QLabel("Clients")
        title.setObjectName("panelTitle")
        self.clients_count_label = QLabel("(0)")
        self.clients_count_label.setObjectName("clientsCount")
        header_layout.addWidget(title)
        header_layout.addWidget(self.clients_count_label)
        header_layout.addStretch()
        clients_layout.addWidget(header_row)

        self.biggest_match_label = QLabel("No matches found")
        self.biggest_match_label.setObjectName("biggestMatch")
        self.biggest_match_label.setWordWrap(True)
        clients_layout.addWidget(self.biggest_match_label)

        self.client_table = QTableWidget(0, len(CLIENT_TABLE_COLUMNS))
        self.client_table.verticalHeader().setVisible(False)
        self.client_table.setShowGrid(False)
        self.client_table.setSelectionMode(QTableWidget.NoSelection)
        self.client_table.setFocusPolicy(Qt.NoFocus)
        self.client_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.client_table.setAlternatingRowColors(True)
        configure_client_table(self.client_table)
        clients_layout.addWidget(self.client_table, stretch=1)

        splitter.addWidget(self.clients_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([self.tabs.minimumWidth(), 820])
        splitter.splitterMoved.connect(lambda *_args: self.schedule_row_fit())
        self.client_table.horizontalHeader().sectionResized.connect(lambda *_args: self.schedule_row_fit())
        # Row heights follow the wrapped status texts; many updates in a burst are fitted once.
        self._row_fit_timer = QTimer(self)
        self._row_fit_timer.setSingleShot(True)
        self._row_fit_timer.setInterval(30)
        self._row_fit_timer.timeout.connect(lambda: fit_client_rows(self.client_table, self.client_manager.clients))
        self._build_status_bar()

    def schedule_row_fit(self) -> None:
        timer = getattr(self, "_row_fit_timer", None)
        if timer is not None:
            timer.start()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.schedule_row_fit()

    def _scrollable(self, page: QWidget) -> QScrollArea:
        """A tab page that scrolls when the window is too short, instead of squeezing its controls."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setWidget(page)
        return area

    def _build_status_bar(self) -> None:
        bar = self.statusBar()
        bar.setSizeGripEnabled(False)
        self.connection_label = QLabel()
        self.connection_label.setObjectName("connectionState")
        bar.addWidget(self.connection_label, 1)
        self.set_connection_state("connecting")

    def set_connection_state(self, state: str, detail: str = "") -> None:
        """Show whether the controller reaches the server: "online", "offline" or "connecting"."""
        url = self.config.url
        text = {
            "online": f"●  Connected to {url}",
            "offline": f"●  Not connected to {url}",
            "connecting": f"●  Connecting to {url}…",
        }.get(state, state)
        if detail:
            text = f"{text}  ·  {detail}"
        self.connection_label.setText(text)
        if self.connection_label.property("state") != state:
            self.connection_label.setProperty("state", state)
            self.connection_label.style().unpolish(self.connection_label)
            self.connection_label.style().polish(self.connection_label)
        self.setWindowTitle("Spiking Tool — Controller" if state == "online" else "Spiking Tool — Controller (not connected)")

    def _sorted_client_names(self) -> list[str]:
        self.client_manager.sort_clients_by_name()
        return [
            name
            for name in self.client_manager.clients
            if name != "Controller"
        ]

    def _on_main_tab_changed(self, _index: int) -> None:
        is_logging = self.tabs.currentWidget() is self.logging_tab
        # The Logging and Holds tabs need the full width.
        self.clients_panel.setVisible(not is_logging and self.tabs.currentWidget() is not self.holds_tab)
        if is_logging:
            self.logging_tab.sync_client_list(self._sorted_client_names())

    def _centered_cell_widget(self, widget: QWidget) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.addStretch()
        layout.addWidget(widget, 0, Qt.AlignCenter)
        layout.addStretch()
        return container

    def _build_manual_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 10, 10, 10)
        layout.setSpacing(8)

        layout.addWidget(self._section_label("Region"))
        self.region_combo = QComboBox()
        self.region_combo.addItems(list(core_regions.keys()))
        self.region_combo.setCurrentText("US East - Washington DC (NY)")
        self.region_combo.currentTextChanged.connect(self.change_region)
        layout.addWidget(self.region_combo)

        self.portspike_checkbox = QCheckBox("Port spike")
        self.portspike_checkbox.toggled.connect(self.set_port_spike)
        layout.addWidget(self.portspike_checkbox)

        layout.addWidget(self._section_label("Actions"))
        for text, event in (
            ("Launch game", "launch_game"),
            ("Sail", "sail"),
            ("Rejoin session", "rejoin_session"),
            ("Reset", "reset"),
            ("Kill game", "kill_game"),
            ("Stop running functions", "stop_functions"),
        ):
            button = self._add_action_button(
                layout,
                text,
                event,
                lambda checked=False, e=event: self.emit_client_event(e),
            )
            if event == "rejoin_session":
                self.rejoin_session_button = button

        layout.addStretch()
        return tab

    def _build_automated_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 10, 10, 10)
        layout.setSpacing(8)

        layout.addWidget(self._section_label("Desired port"))
        self.desired_port_mode_checkbox = QCheckBox("Desired port mode")
        self.desired_port_mode_checkbox.toggled.connect(self.set_desired_port_mode)
        layout.addWidget(self.desired_port_mode_checkbox)

        self.desired_port_entry, self.desired_port_confirm, desired_port_row = (
            self._build_entry_with_confirm("Port (e.g. 042)", self.set_desired_port)
        )
        layout.addWidget(desired_port_row)

        layout.addWidget(self._section_label("Auto spike"))
        self.auto_spike_mode_checkbox = QCheckBox("Auto spike mode")
        self.auto_spike_mode_checkbox.toggled.connect(self.set_auto_spike_mode)
        layout.addWidget(self.auto_spike_mode_checkbox)

        self.number_of_ships_entry, self.number_of_ships_confirm, ships_row = (
            self._build_entry_with_confirm("Number of ships", self.set_number_of_ships)
        )
        layout.addWidget(ships_row)

        # What the server's automation is doing; it runs there, with or without this window.
        layout.addWidget(self._section_label("Status"))
        self.automation_status_label = QLabel(_AUTOMATION_WAITING_FOR_SERVER)
        self.automation_status_label.setWordWrap(True)
        self.automation_status_label.setObjectName("hint")
        layout.addWidget(self.automation_status_label)

        layout.addStretch()
        return tab

    def _build_debug_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 10, 10, 10)
        layout.setSpacing(8)

        layout.addWidget(self._section_label("Last action"))
        self.last_pressed_label = QLabel("Last pressed: None")
        self.last_pressed_label.setObjectName("hint")
        layout.addWidget(self.last_pressed_label)

        layout.addWidget(self._section_label("Display"))
        self._add_action_button(
            layout,
            "Fix game resolution (800x600)",
            "fix_resolution",
            lambda: self.emit_client_event("fix_resolution"),
        )

        layout.addWidget(self._section_label("Sail stagger (seconds)"))
        cooldown_form = QFormLayout()
        cooldown_form.setContentsMargins(0, 0, 0, 0)
        cooldown_form.setVerticalSpacing(6)
        cooldown_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        for ship_type in ("Galleon", "Brigantine", "Sloop"):
            spin = QDoubleSpinBox()
            spin.setRange(0, 120)
            spin.setDecimals(1)
            spin.setSingleStep(0.5)
            spin.setValue(5.0)
            spin.valueChanged.connect(self._send_sail_cooldowns)
            self._ship_sail_cooldown_spinboxes[ship_type] = spin
            cooldown_form.addRow(ship_type, spin)
        layout.addLayout(cooldown_form)

        layout.addWidget(self._section_label("Match"))
        self._add_action_button(
            layout,
            "Forget last match",
            "forget_match",
            lambda: self.emit_client_event("forget_match"),
        )

        layout.addWidget(self._section_label("Match simulation"))
        sim_size_row = QWidget()
        sim_size_layout = QHBoxLayout(sim_size_row)
        sim_size_layout.setContentsMargins(0, 0, 0, 0)
        sim_size_layout.setSpacing(8)
        sim_size_label = QLabel("Match size (1-6)")
        self._sim_match_size_spin = QSpinBox()
        self._sim_match_size_spin.setRange(1, 6)
        self._sim_match_size_spin.setValue(4)
        sim_size_layout.addWidget(sim_size_label)
        sim_size_layout.addWidget(self._sim_match_size_spin, stretch=1)
        layout.addWidget(sim_size_row)

        self._add_action_button(
            layout,
            "Simulate match",
            "simulate_match",
            self._debug_simulate_match,
        )
        self._add_action_button(
            layout,
            "Reset simulation",
            "reset_simulation",
            self._debug_reset_simulation,
        )
        self._add_action_button(
            layout,
            "Add simulated client",
            "add_simulated_client",
            self._debug_add_simulated_client,
        )

        layout.addWidget(self._section_label("Invite"))
        self.person_to_invite_entry = QLineEdit("person_to_invite")
        self.person_to_invite_entry.returnPressed.connect(self.set_person_to_invite)
        layout.addWidget(self.person_to_invite_entry)

        self._add_action_button(
            layout, "Simulate invite request", "invite_request", self.emit_invite_request
        )

        layout.addStretch()
        return tab

    def _section_label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("sectionTitle")
        return label

    def _build_entry_with_confirm(
        self, placeholder: str, on_confirm
    ) -> tuple[QLineEdit, QPushButton, QWidget]:
        entry = QLineEdit()
        entry.setPlaceholderText(placeholder)
        confirm = QPushButton("✓")
        confirm.setObjectName("entryConfirmButton")
        confirm.setToolTip(_TIP_APPLY_VALUE)
        entry.editingFinished.connect(on_confirm)
        confirm.clicked.connect(entry.clearFocus)
        entry.returnPressed.connect(entry.clearFocus)

        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(6)
        row_layout.addWidget(entry, stretch=1)
        row_layout.addWidget(confirm)
        return entry, confirm, row

    @staticmethod
    def _apply_entry_row(
        entry: QLineEdit, confirm: QPushButton, enabled: bool, disabled_tooltip: str
    ) -> None:
        ControllerWindow._apply_control(entry, enabled, disabled_tooltip)
        ControllerWindow._apply_control(
            confirm, enabled, disabled_tooltip if not enabled else _TIP_APPLY_VALUE
        )

    def _add_action_button(
        self, layout: QVBoxLayout, text: str, event_key: str, callback
    ) -> QPushButton:
        button = QPushButton(text)
        button.setProperty("lastPressed", False)
        button.clicked.connect(callback)
        self._action_buttons[event_key] = button
        layout.addWidget(button)
        return button

    def _set_last_pressed(self, event_key: str, display_name: str | None = None) -> None:
        label = display_name or event_key.replace("_", " ").title()
        self.last_pressed_label.setText(f"Last pressed: {label}")

        for key, button in self._action_buttons.items():
            is_last = key == event_key
            if button.property("lastPressed") == is_last:
                continue
            button.setProperty("lastPressed", is_last)
            button.style().unpolish(button)
            button.style().polish(button)

    def _port_spike_controls_enabled(self) -> bool:
        return self.portspike_checkbox.isChecked()

    @staticmethod
    def _apply_control(widget, enabled: bool, disabled_tooltip: str = "") -> None:
        widget.setEnabled(enabled)
        widget.setToolTip("" if enabled else disabled_tooltip)

    def _update_control_states(self) -> None:
        port_spike_on = self._port_spike_controls_enabled()
        automation_active = self.auto_spike_mode or self.desired_port_mode

        self._apply_control(
            self.rejoin_session_button,
            port_spike_on and not self.auto_spike_mode,
            _TIP_AUTO_SPIKE_BLOCKS_MANUAL
            if self.auto_spike_mode
            else _TIP_REJOIN_REQUIRES_PORT_SPIKE,
        )

        self._apply_control(
            self.desired_port_mode_checkbox,
            not self.auto_spike_mode,
            _TIP_AUTO_SPIKE_BLOCKS_DESIRED_PORT if self.auto_spike_mode else "",
        )

        self._apply_control(
            self.auto_spike_mode_checkbox,
            not self.desired_port_mode,
            _TIP_DESIRED_PORT_BLOCKS_AUTO_SPIKE if self.desired_port_mode else "",
        )

        desired_port_entry_on = self.desired_port_mode and not self.auto_spike_mode
        desired_port_tip = (
            _TIP_AUTO_SPIKE_BLOCKS_DESIRED_PORT
            if self.auto_spike_mode
            else _TIP_ENTER_PORT
        )
        self._apply_entry_row(
            self.desired_port_entry,
            self.desired_port_confirm,
            desired_port_entry_on,
            desired_port_tip,
        )

        ships_entry_on = self.auto_spike_mode and not self.desired_port_mode
        ships_tip = (
            _TIP_DESIRED_PORT_BLOCKS_AUTO_SPIKE
            if self.desired_port_mode
            else _TIP_ENTER_SHIP_COUNT
        )
        self._apply_entry_row(
            self.number_of_ships_entry,
            self.number_of_ships_confirm,
            ships_entry_on,
            ships_tip,
        )

        manual_disabled_tip = (
            _TIP_AUTO_SPIKE_BLOCKS_MANUAL
            if self.auto_spike_mode
            else _TIP_DESIRED_PORT_BLOCKS_MANUAL
        )
        for event in ("sail", "reset"):
            button = self._action_buttons.get(event)
            if button:
                self._apply_control(
                    button,
                    not automation_active,
                    manual_disabled_tip,
                )

    # ---------------------------------------------------------- fleet settings
    #
    # The server owns these. A widget change is sent as "set_fleet_setting"; the server answers
    # every controller with "fleet_state", and apply_fleet_state() makes the widgets follow.

    def _send_fleet_setting(self, name: str, value) -> None:
        if self._applying_fleet_state:
            return
        self.sio.emit("set_fleet_setting", {"name": name, "value": value})

    def change_region(self, *_args):
        self._send_fleet_setting("region", self.region_combo.currentText())

    def set_port_spike(self, *_args):
        self._send_fleet_setting("portspike", self.portspike_checkbox.isChecked())
        self._update_control_states()

    def set_desired_port_mode(self, checked=None):
        if self._applying_fleet_state:
            return
        self.desired_port_mode = self.desired_port_mode_checkbox.isChecked()
        if self.desired_port_mode:
            # The server switches auto spike off as well; show it at once.
            self.auto_spike_mode = False
        print(f"Desired port mode set to {self.desired_port_mode}")
        self._send_fleet_setting("desired_port_mode", self.desired_port_mode)
        self._show_automation_modes()

    def set_desired_port(self, *_args):
        port = self.desired_port_entry.text().strip()
        if not port or self._applying_fleet_state:
            return
        print(f"Desired port set to {port}")
        self._send_fleet_setting("desired_port", port)

    def set_auto_spike_mode(self, checked=None):
        if self._applying_fleet_state:
            return
        self.auto_spike_mode = self.auto_spike_mode_checkbox.isChecked()
        if self.auto_spike_mode:
            self.desired_port_mode = False
        print(f"Auto spike mode set to {self.auto_spike_mode}")
        self._send_fleet_setting("auto_spike", self.auto_spike_mode)
        self._show_automation_modes()

    def set_number_of_ships(self, *_args):
        ships = self.number_of_ships_entry.text().strip()
        if not ships or self._applying_fleet_state:
            return
        print(f"Number of ships set to {ships}")
        self._send_fleet_setting("number_of_ships", ships)

    def _show_automation_modes(self) -> None:
        """Make the two mode tick boxes show the copies above, without sending anything."""
        was_applying = self._applying_fleet_state
        self._applying_fleet_state = True
        try:
            self.auto_spike_mode_checkbox.setChecked(self.auto_spike_mode)
            self.desired_port_mode_checkbox.setChecked(self.desired_port_mode)
        finally:
            self._applying_fleet_state = was_applying
        self._update_control_states()

    def set_person_to_invite(self, *_args):
        self.person_to_invite = self.person_to_invite_entry.text()
        print(f"Person to invite set to {self.person_to_invite}")

    def _ship_sail_cooldowns(self) -> dict[str, float]:
        return {
            ship_type: spin.value()
            for ship_type, spin in self._ship_sail_cooldown_spinboxes.items()
        }

    def _send_sail_cooldowns(self, *_args) -> None:
        self._send_fleet_setting("sail_cooldowns", self._ship_sail_cooldowns())

    def set_client_active(self, display_name: str, active: bool) -> None:
        """The "Active" tick of a client changed: the server's automation uses the same selection."""
        client = self.client_manager.get_client(display_name)
        if client is None:
            return
        client.active = active
        if self._applying_fleet_state or client.simulated:
            return
        self.sio.emit("set_client_active", {"client": display_name, "active": active})

    def apply_fleet_state(self, snapshot) -> None:
        """The server sent its fleet settings and what its automation is doing; show them."""
        settings = snapshot.get("settings") if isinstance(snapshot, dict) else None
        if not isinstance(settings, dict):
            return
        self._applying_fleet_state = True
        try:
            region = settings.get("region")
            if isinstance(region, str) and region:
                if self.region_combo.findText(region) < 0:
                    self.region_combo.addItem(region)
                self.region_combo.setCurrentText(region)
            self.portspike_checkbox.setChecked(bool(settings.get("portspike")))

            self.auto_spike_mode = bool(settings.get("auto_spike"))
            self.desired_port_mode = bool(settings.get("desired_port_mode"))
            ships = settings.get("number_of_ships")
            self.number_of_ships = None if ships is None else str(ships)
            port = settings.get("desired_port")
            self.desired_port = port if isinstance(port, str) else None
            # Leave a field alone while someone is typing in it.
            if not self.number_of_ships_entry.hasFocus():
                self.number_of_ships_entry.setText(self.number_of_ships or "")
            if not self.desired_port_entry.hasFocus():
                self.desired_port_entry.setText(self.desired_port or "")

            cooldowns = settings.get("sail_cooldowns")
            if isinstance(cooldowns, dict):
                for ship_type, spin in self._ship_sail_cooldown_spinboxes.items():
                    seconds = cooldowns.get(ship_type)
                    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and not spin.hasFocus():
                        spin.setValue(float(seconds))

            for entry in snapshot.get("clients") or []:
                if not isinstance(entry, dict):
                    continue
                client = self.client_manager.get_client(entry.get("name"))
                if client is None:
                    continue
                client.active = bool(entry.get("active", True))
                if client.active_checkbox is not None:
                    client.active_checkbox.setChecked(client.active)

            automation = snapshot.get("automation")
            message = str(automation.get("message") or "") if isinstance(automation, dict) else ""
            self.automation_status_label.setText(message or "Automation is off.")
            self._show_automation_modes()
        finally:
            self._applying_fleet_state = False
        self.fleet_state_received = True

    def emit_sail_staggered(self, client_names: list[str] | None = None) -> None:
        """Tell clients to sail. The server staggers them by ship type, bigger ships first."""
        targets = list(client_names or self.client_manager.get_active_clients())
        if not targets:
            return
        for name in targets:
            self._set_last_pressed("sail", name)
        self.sio.emit("client_event", {"event": "sail", "clients": targets})

    def emit_client_event(self, event, *args):
        if event == "sail" and not args:
            self.emit_sail_staggered()
            return
        if event == "sail" and args:
            self.emit_sail_staggered(list(args))
            return

        self._set_last_pressed(event)
        active_clients = list(args) if args else self.client_manager.get_active_clients()
        self.sio.emit("client_event", {"event": event, "clients": active_clients})
        if event == "reset":
            self.client_manager.reset_clients(active_clients, table=self.client_table)
            self.client_manager.update_biggest_match(
                self.biggest_match_label,
                table=self.client_table,
            )
        if event == "forget_match":
            for client_name in active_clients:
                client = self.client_manager.get_client(client_name)
                if client:
                    client.port = None
                    client.match = None
                    client.last_match = None
                    client.status = "Pending..."
                    if client.status_label:
                        client.status_label.setText(client.status)
                        from controller_ui.client_columns import ClickableStatusLabel

                        if isinstance(client.status_label, ClickableStatusLabel):
                            client.status_label.update_match_style()
            self.client_manager.update_biggest_match(
                self.biggest_match_label,
                table=self.client_table,
            )

    def _debug_simulate_match(self) -> None:
        size = self._sim_match_size_spin.value()
        targets = self.client_manager.apply_debug_match_simulation(size)
        added_sim = any(self.client_manager.get_client(name).simulated for name in targets)
        if added_sim:
            self.sort_client_list()
        else:
            for name in targets:
                client = self.client_manager.get_client(name)
                if client and client.status_label:
                    client.status_label.setText(str(client.status))
            self.client_manager.update_biggest_match(
                self.biggest_match_label,
                table=self.client_table,
            )
        self._set_last_pressed("simulate_match", f"Simulate match ({size})")
        print(f"Simulated match size {size}: {', '.join(targets)}")

    def _debug_reset_simulation(self) -> None:
        self.client_manager.clear_debug_simulation()
        self.sort_client_list()
        self.client_manager.update_biggest_match(
            self.biggest_match_label,
            table=self.client_table,
        )
        self._set_last_pressed("reset_simulation", "Reset simulation")

    def _debug_add_simulated_client(self) -> None:
        name = self.client_manager.add_simulated_client()
        self.sort_client_list()
        self._set_last_pressed("add_simulated_client", f"Add simulated client ({name})")
        print(f"Added simulated client {name}")

    def refresh_afk_status_column_visibility(self) -> None:
        from controller_ui.client_columns import refresh_afk_status_column_visibility

        refresh_afk_status_column_visibility(
            self.client_table,
            self.client_manager.clients,
        )

    def toggle_client_anti_afk(self, display_name: str) -> None:
        client = self.client_manager.get_client(display_name)
        if not client:
            return
        enabled = not client.afk_enabled
        self.client_manager.set_client_afk_enabled(display_name, enabled)
        self.refresh_afk_status_column_visibility()
        self.sio.emit("set_anti_afk", {"client": display_name, "enabled": enabled})

    def emit_hold_action(self, event: str, payload: dict) -> None:
        """Hold management from the Holds tab: stop_hold, set_holds_enabled, wake_client, and so on."""
        print(f"Hold action {event}: {payload}")
        self.sio.emit(event, payload)

    def apply_hold_state(self, snapshot) -> None:
        """A new hold overview arrived from the server."""
        for client_name, line in self.holds_tab.apply_snapshot(snapshot):
            self.log_store.append(client_name, line)
            self.logging_tab.append_log(client_name, line)
        self.client_manager.held_clients = self.holds_tab.held_clients

    def kill_client(self, display_name: str) -> None:
        print(f"Kill requested for {display_name}")
        self.sio.emit("kill_client", {"clients": [display_name]})

    def emit_invite_request(self, *_args):
        active_clients = self.client_manager.get_active_clients()
        if not active_clients:
            print("No active clients selected for invite request")
            return
        self._set_last_pressed("invite_request")
        target_client = active_clients[0]
        self.person_to_invite = self.person_to_invite_entry.text()
        self.sio.emit(
            "invite_request",
            {"person_to_invite": self.person_to_invite, "clients": target_client},
        )

    def sort_client_list(self):
        self.client_manager.sort_clients_by_name()
        self.create_client_list()

    def create_client_list(self):
        self.client_table.setRowCount(0)

        for client_name in self.client_manager.clients:
            client = self.client_manager.get_client(client_name)
            row = self.client_table.rowCount()
            self.client_table.insertRow(row)
            client.column_widgets = {}
            populate_client_row(self.client_table, row, client, self)

        from controller_ui.client_columns import resize_name_column

        resize_name_column(self.client_table)
        self.refresh_afk_status_column_visibility()
        self._refresh_clients_count()

    def _refresh_clients_count(self) -> None:
        count = len(self.client_manager.clients)
        self.clients_count_label.setText(f"({count})")


# Backward-compatible alias
Controller = ControllerWindow
