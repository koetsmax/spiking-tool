"""Holds tab: every hold PC the server knows, what it is doing, and the actions on it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from spiking_tool.hold_view import (
    ACTION_FORGET,
    ACTION_LABELS,
    ACTION_SHUTDOWN,
    ACTION_STOP_HOLD,
    ACTION_TOOLTIPS,
    HoldRow,
    build_rows,
    held_client_names,
    log_lines,
    summary_line,
)

if TYPE_CHECKING:
    from controller_ui.main_window import ControllerWindow

_COLUMNS = ("PC", "Gamertag", "Holds", "State", "For", "Actions")
_LEVEL_COLORS = {
    "ok": "#a6e3a1",
    "busy": "#89b4fa",
    "warn": "#f38ba8",
    "off": "#6c7086",
    "idle": "",
}
_CONFIRM = {
    ACTION_STOP_HOLD: "End the hold on {name}? The bot is told it was stopped by staff.",
    ACTION_SHUTDOWN: "Shut down the PC {name}?",
    ACTION_FORGET: "Remove {name} from the list of hold PCs?",
}
_HOLDS_TOOLTIP = "Ticked: the server may use this PC for holds. Untick a PC you want to use yourself."


class HoldsTab(QWidget):
    def __init__(self, window: "ControllerWindow") -> None:
        super().__init__()
        self._window = window
        self._snapshot: Optional[dict[str, Any]] = None

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.summary_label = QLabel(summary_line(None))
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(40)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for index, mode in enumerate(
            (
                QHeaderView.ResizeMode.ResizeToContents,
                QHeaderView.ResizeMode.ResizeToContents,
                QHeaderView.ResizeMode.ResizeToContents,
                QHeaderView.ResizeMode.Stretch,
                QHeaderView.ResizeMode.Stretch,
                QHeaderView.ResizeMode.ResizeToContents,
            )
        ):
            header.setSectionResizeMode(index, mode)
        layout.addWidget(self.table, stretch=1)

        self.empty_label = QLabel("No hold PCs yet. A client appears here once it connects with a gamertag in its config.toml.")
        self.empty_label.setWordWrap(True)
        self.empty_label.setStyleSheet("color: #a6adc8;")
        layout.addWidget(self.empty_label)

    @property
    def held_clients(self) -> set[str]:
        return held_client_names(self._snapshot)

    def apply_snapshot(self, snapshot: Any) -> list[tuple[str, str]]:
        """Show a new ``hold_state`` from the server. Returns log lines for what changed."""
        if not isinstance(snapshot, dict):
            return []
        lines = log_lines(self._snapshot, snapshot) if self._snapshot is not None else []
        self._snapshot = snapshot
        rows = build_rows(snapshot)
        self.summary_label.setText(summary_line(snapshot))
        self.empty_label.setVisible(not rows)
        self.table.setRowCount(0)
        for row in rows:
            self._add_row(row)
        return lines

    def _label(self, text: str, *, color: str = "", tooltip: str = "") -> QWidget:
        label = QLabel(text)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if color:
            label.setStyleSheet(f"color: {color};")
        if tooltip:
            label.setToolTip(tooltip)
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(8, 0, 4, 0)
        layout.addWidget(label, 1)
        return container

    def _add_row(self, row: HoldRow) -> None:
        index = self.table.rowCount()
        self.table.insertRow(index)
        color = _LEVEL_COLORS.get(row.level, "")
        self.table.setCellWidget(index, 0, self._label(row.name, color="" if row.online else _LEVEL_COLORS["off"]))
        self.table.setCellWidget(index, 1, self._label(row.gamertag))

        checkbox = QCheckBox()
        checkbox.setChecked(row.holds_enabled)
        checkbox.setToolTip(_HOLDS_TOOLTIP)
        checkbox.toggled.connect(lambda checked, key=row.key: self._window.emit_hold_action("set_holds_enabled", {"key": key, "enabled": bool(checked)}))
        self.table.setCellWidget(index, 2, self._window._centered_cell_widget(checkbox))

        state = f"{row.state} — {row.detail}" if row.detail else row.state
        self.table.setCellWidget(index, 3, self._label(state, color=color, tooltip=row.detail))
        self.table.setCellWidget(index, 4, self._label(row.target))

        actions = QWidget()
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(4, 0, 4, 0)
        actions_layout.setSpacing(6)
        for action in row.actions:
            button = QPushButton(ACTION_LABELS[action])
            button.setToolTip(ACTION_TOOLTIPS[action])
            if action in (ACTION_STOP_HOLD, ACTION_SHUTDOWN):
                button.setObjectName("clientKillButton")
            button.clicked.connect(lambda _checked=False, a=action, r=row: self._run_action(a, r))
            actions_layout.addWidget(button)
        actions_layout.addStretch()
        self.table.setCellWidget(index, 5, actions)

    def _confirmed(self, action: str, row: HoldRow) -> bool:
        question = _CONFIRM.get(action)
        if question is None:
            return True
        answer = QMessageBox.question(self, ACTION_LABELS[action], question.format(name=row.name))
        return answer == QMessageBox.StandardButton.Yes

    def _run_action(self, action: str, row: HoldRow) -> None:
        if not self._confirmed(action, row):
            return
        payload: dict[str, Any] = {"key": row.key}
        if action == ACTION_STOP_HOLD and row.hold_id:
            payload["hold_id"] = row.hold_id
        self._window.emit_hold_action(action, payload)
