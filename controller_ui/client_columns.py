"""Expandable client-table column definitions for the controller."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Literal, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from controller_ui.holo_name_label import HolographicNameLabel, holo_tier_for_group_size
from spiking_tool.afk_status import AFK_PHASE_DESCRIPTIONS, AFK_PHASE_ENABLED

if TYPE_CHECKING:
    from controller_ui.client_manager import Client, ClientManager
    from controller_ui.main_window import ControllerWindow

MetricState = Literal["unknown", "ok", "bad"]
CLIENT_ROW_HEIGHT = 40

_METRIC_COLORS = {
    "ok": "#a6e3a1",
    "bad": "#f38ba8",
    "unknown": "#585b70",
}

_METRIC_TOOLTIPS = {
    "resolution": {
        "ok": "Game resolution is 800×600",
        "bad": "Game resolution is not 800×600",
        "unknown": "Resolution unknown (game window not found)",
    },
}


class MetricIndicator(QWidget):
    """Small colored square for ok / bad / unknown metric state."""

    def __init__(self, metric_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._metric_id = metric_id
        self._state: MetricState = "unknown"
        self.setFixedSize(18, 18)
        self.setToolTip(_METRIC_TOOLTIPS.get(metric_id, {}).get("unknown", ""))

    def set_state(self, state: MetricState) -> None:
        if self._state == state:
            return
        self._state = state
        tips = _METRIC_TOOLTIPS.get(self._metric_id, {})
        self.setToolTip(tips.get(state, state))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        from PySide6.QtGui import QColor, QPainter

        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(_METRIC_COLORS[self._state]))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 4, 4)


class ClientColumnSpec(ABC):
    """One column in the clients table; subclass to add new columns."""

    def __init__(self, column_id: str, header: str) -> None:
        self.column_id = column_id
        self.header = header

    @abstractmethod
    def resize_mode(self) -> QHeaderView.ResizeMode:
        ...

    def fixed_width(self) -> Optional[int]:
        return None

    @abstractmethod
    def populate(
        self,
        table: QTableWidget,
        row: int,
        column_index: int,
        client: "Client",
        window: "ControllerWindow",
    ) -> None:
        ...

    def refresh(self, client: "Client") -> None:
        """Update cell widgets from ``client.metrics`` (metric columns only)."""


class ActiveColumn(ClientColumnSpec):
    def __init__(self) -> None:
        super().__init__("active", "Active")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Fixed

    def fixed_width(self) -> Optional[int]:
        return 56

    def populate(self, table, row, column_index, client, window) -> None:
        checkbox = QCheckBox()
        checkbox.setChecked(client.active)
        # The server uses the same selection for its automation, so every change is reported.
        checkbox.toggled.connect(lambda checked, name=client.name: window.set_client_active(name, checked))
        client.active_checkbox = checkbox
        table.setCellWidget(row, column_index, window._centered_cell_widget(checkbox))


def resize_name_column(table: QTableWidget) -> None:
    index = column_index("name")
    table.resizeColumnToContents(index)
    table.setColumnWidth(index, table.columnWidth(index) + 4)


def refresh_client_name_holo(client: "Client", manager: "ClientManager") -> None:
    label = client.name_label
    if not isinstance(label, HolographicNameLabel):
        return
    size = manager.match_group_size_for(client)
    label.set_holo_tier(holo_tier_for_group_size(size))
    label._apply_text_width_hint()


class NameColumn(ClientColumnSpec):
    def __init__(self) -> None:
        super().__init__("name", "Instance")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.ResizeToContents

    def populate(self, table, row, column_index, client, window) -> None:
        label = HolographicNameLabel(client.name)
        label.set_holo_tier("default")
        client.name_label = label
        refresh_client_name_holo(client, window.client_manager)
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(8, 0, 4, 0)
        layout.setSpacing(0)
        layout.addWidget(label, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        table.setCellWidget(row, column_index, container)


class MetricIndicatorColumn(ClientColumnSpec):
    """Colored indicator driven by ``client.metrics[metric_id]``."""

    def __init__(self, metric_id: str, header: str) -> None:
        super().__init__(metric_id, header)
        self.metric_id = metric_id

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Fixed

    def fixed_width(self) -> Optional[int]:
        return 44

    def populate(self, table, row, column_index, client, window) -> None:
        del window
        indicator = MetricIndicator(self.metric_id)
        indicator.set_state(client.metrics.get(self.metric_id, "unknown"))
        client.column_widgets[self.column_id] = indicator
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.addStretch()
        layout.addWidget(indicator, 0, Qt.AlignmentFlag.AlignCenter)
        layout.addStretch()
        table.setCellWidget(row, column_index, container)

    def refresh(self, client: "Client") -> None:
        indicator = client.column_widgets.get(self.column_id)
        if isinstance(indicator, MetricIndicator):
            indicator.set_state(client.metrics.get(self.metric_id, "unknown"))


class NoScrollComboBox(QComboBox):
    def wheelEvent(self, event) -> None:
        event.ignore()


class ShipColumn(ClientColumnSpec):
    def __init__(self) -> None:
        super().__init__("ship", "Ship")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Fixed

    def fixed_width(self) -> Optional[int]:
        return 126

    def populate(self, table, row, column_index, client, window) -> None:
        ship_types = ["Sloop", "Brigantine", "Galleon", "Captaincy"]
        ship_type = client.ship_combo.currentText() if client.ship_combo else client.ship_type
        combo = NoScrollComboBox()
        combo.addItems(ship_types)
        combo.blockSignals(True)
        combo.setCurrentText(ship_type)
        combo.blockSignals(False)
        combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        combo.setFixedWidth(110)
        client.ship_combo = combo

        def ship_type_changed(text, c=client):
            c.ship_type = text
            window.sio.emit(
                "change_ship",
                data={"client": c.name, "ship_type": text},
            )

        combo.currentTextChanged.connect(ship_type_changed)
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(combo, 0, Qt.AlignmentFlag.AlignLeft)
        table.setCellWidget(row, column_index, container)


class ClickableStatusLabel(QLabel):
    """Status cell label; copies match details to the clipboard when a match is set."""

    def __init__(self, client: "Client") -> None:
        super().__init__()
        self._client = client

    def update_match_style(self) -> None:
        if self._client.match is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip("Click to copy match details")
            self.setStyleSheet("color: #89b4fa; text-decoration: underline;")
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.setToolTip("")
            self.setStyleSheet("")

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._client.match is not None
        ):
            QApplication.clipboard().setText(self._client.match.to_clipboard_text())
        super().mousePressEvent(event)


_AFK_OFF_TOOLTIP = (
    "Turn on Anti-AFK for this client. When on, it automatically disconnects and "
    "rejoins on a timer to avoid idle kick."
)
_AFK_ON_TOOLTIP = (
    "Anti-AFK is on for this client. Hover the AFK status column for what it is doing "
    "right now (disconnect, wait on connection error, accept and rejoin, load in, idle, etc.).\n\n"
    + AFK_PHASE_DESCRIPTIONS[AFK_PHASE_ENABLED]
)


def style_afk_toggle_button(button: QPushButton, enabled: bool) -> None:
    button.setObjectName("clientAfkOnButton" if enabled else "clientKillButton")
    button.setText("On" if enabled else "Off")
    button.setToolTip(_AFK_ON_TOOLTIP if enabled else _AFK_OFF_TOOLTIP)
    button.style().unpolish(button)
    button.style().polish(button)


class AfkToggleColumn(ClientColumnSpec):
    def __init__(self) -> None:
        super().__init__("afk_toggle", "AFK")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Fixed

    def fixed_width(self) -> Optional[int]:
        return 60

    def populate(self, table, row, column_index, client, window) -> None:
        button = QPushButton("Off")
        style_afk_toggle_button(button, client.afk_enabled)
        client.afk_toggle_button = button
        button.clicked.connect(
            lambda _checked=False, c=client: window.toggle_client_anti_afk(c.name)
        )
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.addStretch()
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignCenter)
        layout.addStretch()
        table.setCellWidget(row, column_index, container)


class AfkStatusColumn(ClientColumnSpec):
    _HEADER_TOOLTIP = (
        "Current Anti-AFK step for this client. Hover a cell for a full explanation "
        "(e.g. dropping connection, waiting on connection error, accepting and rejoining, loading in)."
    )

    def __init__(self) -> None:
        super().__init__("afk_status", "AFK status")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Stretch

    def populate(self, table, row, column_index, client, window) -> None:
        del window
        label = QLabel(client.afk_status)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if client.afk_last_payload:
            label.setToolTip(client.afk_last_payload.tooltip())
        client.afk_status_label = label
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(8, 0, 4, 0)
        layout.addWidget(label, 1)
        table.setCellWidget(row, column_index, container)


class KillColumn(ClientColumnSpec):
    def __init__(self) -> None:
        super().__init__("kill", "Kill")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Fixed

    def fixed_width(self) -> Optional[int]:
        return 60

    def populate(self, table, row, column_index, client, window) -> None:
        button = QPushButton("Kill")
        button.setObjectName("clientKillButton")
        button.setToolTip("Stop this client process")
        button.clicked.connect(
            lambda _checked=False, name=client.name: window.kill_client(name)
        )
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.addStretch()
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignCenter)
        layout.addStretch()
        table.setCellWidget(row, column_index, container)


class StatusColumn(ClientColumnSpec):
    def __init__(self) -> None:
        super().__init__("status", "Status")

    def resize_mode(self) -> QHeaderView.ResizeMode:
        return QHeaderView.ResizeMode.Stretch

    def populate(self, table, row, column_index, client, window) -> None:
        del window
        label = ClickableStatusLabel(client)
        label.setText(client.status)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        label.update_match_style()
        client.status_label = label
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(8, 0, 4, 0)
        layout.addWidget(label, 1)
        table.setCellWidget(row, column_index, container)


# Register columns here (order = table column order). Add new MetricIndicatorColumn entries as needed.
CLIENT_TABLE_COLUMNS: tuple[ClientColumnSpec, ...] = (
    ActiveColumn(),
    NameColumn(),
    MetricIndicatorColumn("resolution", "Res"),
    ShipColumn(),
    StatusColumn(),
    AfkToggleColumn(),
    AfkStatusColumn(),
    KillColumn(),
)

_METRIC_COLUMNS: dict[str, MetricIndicatorColumn] = {
    col.metric_id: col
    for col in CLIENT_TABLE_COLUMNS
    if isinstance(col, MetricIndicatorColumn)
}


def column_index(column_id: str) -> int:
    return next(i for i, col in enumerate(CLIENT_TABLE_COLUMNS) if col.column_id == column_id)


def any_client_afk_enabled(clients: dict[str, "Client"]) -> bool:
    return any(client.afk_enabled for client in clients.values())


def should_show_afk_status_column(clients: dict[str, "Client"]) -> bool:
    return any(client.afk_enabled or client.afk_show_status for client in clients.values())


def refresh_afk_status_column_visibility(
    table: QTableWidget,
    clients: dict[str, "Client"],
) -> None:
    table.setColumnHidden(column_index("afk_status"), not should_show_afk_status_column(clients))


def configure_client_table(table: QTableWidget) -> None:
    table.setColumnCount(len(CLIENT_TABLE_COLUMNS))
    for index, spec in enumerate(CLIENT_TABLE_COLUMNS):
        header_item = QTableWidgetItem(spec.header)
        if isinstance(spec, AfkStatusColumn):
            header_item.setToolTip(AfkStatusColumn._HEADER_TOOLTIP)
        table.setHorizontalHeaderItem(index, header_item)
    header = table.horizontalHeader()
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    for index, spec in enumerate(CLIENT_TABLE_COLUMNS):
        header.setSectionResizeMode(index, spec.resize_mode())
        width = spec.fixed_width()
        if width is not None:
            table.setColumnWidth(index, width)
    table.verticalHeader().setDefaultSectionSize(CLIENT_ROW_HEIGHT)
    table.horizontalHeader().setHighlightSections(False)
    refresh_afk_status_column_visibility(table, {})


def fit_client_rows(table: QTableWidget, clients: dict[str, "Client"]) -> None:
    """Make a row taller when its status or AFK status wraps onto more lines than fit."""
    rows = {name: row for row, name in enumerate(sorted_row_names(table, clients))}
    for name, client in clients.items():
        row = rows.get(name)
        if row is None:
            continue
        needed = CLIENT_ROW_HEIGHT
        for label in (client.status_label, client.afk_status_label):
            if label is not None and label.isVisibleTo(table) and label.width() > 0:
                needed = max(needed, label.heightForWidth(label.width()) + 14)
        if table.rowHeight(row) != needed:
            table.setRowHeight(row, needed)


def sorted_row_names(table: QTableWidget, clients: dict[str, "Client"]) -> list[str]:
    """Client names in table row order (the row of a client is where its status label sits)."""
    names: list[tuple[int, str]] = []
    status_column = column_index("status")
    for name, client in clients.items():
        label = client.status_label
        if label is None:
            continue
        for row in range(table.rowCount()):
            container = table.cellWidget(row, status_column)
            if container is not None and container.isAncestorOf(label):
                names.append((row, name))
                break
    return [name for _, name in sorted(names)]


def populate_client_row(
    table: QTableWidget,
    row: int,
    client: "Client",
    window: "ControllerWindow",
) -> None:
    for column_index, spec in enumerate(CLIENT_TABLE_COLUMNS):
        spec.populate(table, row, column_index, client, window)


def refresh_client_metrics(client: "Client") -> None:
    for spec in _METRIC_COLUMNS.values():
        spec.refresh(client)
