"""Holds tab: every hold PC the server knows, what it is doing, and the actions on it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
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
_PC, _GAMERTAG, _HOLDS, _STATE, _FOR, _ACTIONS = range(len(_COLUMNS))
# "For" is free text from the bot: it gets what it needs up to this width, the rest is in the tooltip.
_MAX_FOR_WIDTH = 380
_MIN_FOR_WIDTH = 110
_MIN_STATE_WIDTH = 240
# The stylesheet pads every cell by 8 px left and right, cell widgets included.
_CELL_PADDING = 16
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
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(8)
        self.summary_label = QLabel(summary_line(None))
        self.summary_label.setObjectName("hint")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(8, 4, 8, 8)
        card_layout.setSpacing(8)
        layout.addWidget(card, stretch=1)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.verticalHeader().setDefaultSectionSize(40)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setHighlightSections(False)
        header.setMinimumSectionSize(56)
        # Widths are set from the content in _fit_columns(); State takes whatever is left.
        for index in range(len(_COLUMNS)):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Stretch if index == _STATE else QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeaderItem(_HOLDS).setToolTip(_HOLDS_TOOLTIP)
        card_layout.addWidget(self.table, stretch=1)

        self.empty_label = QLabel("No hold PCs yet. A client appears here once it connects with a gamertag in its config.toml.")
        self.empty_label.setWordWrap(True)
        self.empty_label.setObjectName("hint")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.empty_label)
        self._fit_columns()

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
        self._fit_columns()
        return lines

    def _fit_columns(self) -> None:
        """Give every column the width its content needs, so no name, gamertag or button is cut off."""
        table = self.table
        header = table.horizontalHeader()
        metrics = table.fontMetrics()
        header_metrics = header.fontMetrics()
        for column in (_PC, _GAMERTAG, _FOR):
            width = header_metrics.horizontalAdvance(_COLUMNS[column]) + 28
            for index in range(table.rowCount()):
                item = table.item(index, column)
                if item is not None:
                    width = max(width, metrics.horizontalAdvance(item.text()) + 28)
            table.setColumnWidth(column, min(width, _MAX_FOR_WIDTH) if column == _FOR else width)
        table.setColumnWidth(_HOLDS, 64)
        width = header_metrics.horizontalAdvance(_COLUMNS[_ACTIONS]) + 28
        for index in range(table.rowCount()):
            widget = table.cellWidget(index, _ACTIONS)
            if widget is not None:
                width = max(width, int(widget.property("neededWidth") or 0))
        table.setColumnWidth(_ACTIONS, width)
        # In a narrow window "For" gives way first, so the state stays readable.
        fixed = sum(table.columnWidth(column) for column in (_PC, _GAMERTAG, _HOLDS, _ACTIONS))
        room_for_state = table.viewport().width() - fixed - table.columnWidth(_FOR)
        if room_for_state < _MIN_STATE_WIDTH:
            table.setColumnWidth(_FOR, max(_MIN_FOR_WIDTH, table.columnWidth(_FOR) - (_MIN_STATE_WIDTH - room_for_state)))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_columns()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._fit_columns()

    def _text_item(self, text: str, *, color: str = "", tooltip: str = "") -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        if color:
            item.setForeground(QBrush(QColor(color)))
        item.setToolTip(tooltip or text)
        return item

    def _add_row(self, row: HoldRow) -> None:
        index = self.table.rowCount()
        self.table.insertRow(index)
        color = _LEVEL_COLORS.get(row.level, "")
        self.table.setItem(index, _PC, self._text_item(row.name, color="" if row.online else _LEVEL_COLORS["off"]))
        self.table.setItem(index, _GAMERTAG, self._text_item(row.gamertag, color="" if row.online else _LEVEL_COLORS["off"]))

        checkbox = QCheckBox()
        checkbox.setChecked(row.holds_enabled)
        checkbox.setToolTip(_HOLDS_TOOLTIP)
        checkbox.toggled.connect(lambda checked, key=row.key: self._window.emit_hold_action("set_holds_enabled", {"key": key, "enabled": bool(checked)}))
        self.table.setCellWidget(index, _HOLDS, self._window._centered_cell_widget(checkbox))

        state = f"{row.state} — {row.detail}" if row.detail else row.state
        self.table.setItem(index, _STATE, self._text_item(state, color=color))
        self.table.setItem(index, _FOR, self._text_item(row.target))

        actions = QWidget()
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(6)
        for action in row.actions:
            button = QPushButton(ACTION_LABELS[action])
            button.setToolTip(ACTION_TOOLTIPS[action])
            button.setObjectName("clientKillButton" if action in (ACTION_STOP_HOLD, ACTION_SHUTDOWN) else "tableButton")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            # Polished now, so the size hint already counts the stylesheet's padding and bold text.
            button.ensurePolished()
            button.setMinimumWidth(button.fontMetrics().horizontalAdvance(button.text()) + 26)
            button.clicked.connect(lambda _checked=False, a=action, r=row: self._run_action(a, r))
            actions_layout.addWidget(button)
        actions_layout.addStretch()
        # The layout has not run yet, so its size hint is not reliable: add the parts up.
        buttons = actions.findChildren(QPushButton)
        actions.setProperty("neededWidth", sum(max(button.minimumWidth(), button.sizeHint().width()) for button in buttons) + 6 * max(0, len(buttons) - 1) + _CELL_PADDING)
        self.table.setCellWidget(index, _ACTIONS, actions)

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
