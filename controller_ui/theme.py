"""Dark theme for the controller: one palette, one stylesheet.

The window background comes from the palette, not from a blanket ``QWidget`` rule, so plain
containers and labels (table cells above all) stay transparent and show what is behind them.
"""

import os
import tempfile

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

# Catppuccin Mocha, the colours the controller has always used.
BASE = "#1e1e2e"
MANTLE = "#181825"
CRUST = "#11111b"
SURFACE0 = "#313244"
SURFACE1 = "#45475a"
SURFACE2 = "#585b70"
TEXT = "#cdd6f4"
SUBTEXT = "#a6adc8"
MUTED = "#7f849c"
BLUE = "#89b4fa"
GREEN = "#a6e3a1"
RED = "#f38ba8"
YELLOW = "#f9e2af"

_CHECK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 18 18">'
    '<path d="M4.2 9.4l3.1 3.1 6.5-7" fill="none" stroke="#1e1e2e" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)
_ARROW_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
    '<path d="M2.5 4.5l3.5 3.5 3.5-3.5" fill="none" stroke="#a6adc8" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)

DARK_STYLESHEET = """
QWidget {
    color: #cdd6f4;
    font-size: 13px;
}
QToolTip {
    background-color: #313244;
    color: #cdd6f4;
    border: 1px solid #585b70;
    padding: 4px 6px;
}
QTabWidget::pane {
    border: none;
    border-top: 1px solid #45475a;
}
QTabBar { qproperty-drawBase: 0; }
QTabBar::tab {
    background-color: transparent;
    color: #a6adc8;
    padding: 7px 9px;
    margin-right: 2px;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:hover { color: #cdd6f4; }
QTabBar::tab:selected {
    color: #cdd6f4;
    border-bottom: 2px solid #89b4fa;
    font-weight: 600;
}
QPushButton {
    background-color: #89b4fa;
    color: #1e1e2e;
    border: none;
    border-radius: 6px;
    padding: 7px 12px;
    font-weight: 600;
}
QPushButton:hover:enabled { background-color: #b4befe; }
QPushButton:pressed:enabled { background-color: #74c7ec; }
QPushButton:disabled {
    background-color: #2a3148;
    color: #7f849c;
}
QPushButton#entryConfirmButton {
    background-color: #a6e3a1;
    color: #1e1e2e;
    padding: 4px;
    min-width: 36px;
    max-width: 36px;
    font-size: 16px;
    font-weight: 700;
}
QPushButton#entryConfirmButton:hover:enabled { background-color: #b8f0c0; }
QPushButton#entryConfirmButton:pressed:enabled { background-color: #94e2d5; }
QPushButton#entryConfirmButton:disabled {
    background-color: #2a3148;
    color: #7f849c;
}
/* Small buttons inside table rows. */
QPushButton#tableButton, QPushButton#clientKillButton, QPushButton#clientAfkOnButton {
    padding: 4px 10px;
    font-size: 12px;
    border-radius: 5px;
}
QPushButton#tableButton {
    background-color: #45475a;
    color: #cdd6f4;
}
QPushButton#tableButton:hover:enabled { background-color: #585b70; }
QPushButton#tableButton:pressed:enabled { background-color: #313244; }
QPushButton#clientKillButton {
    background-color: #f38ba8;
    color: #1e1e2e;
}
QPushButton#clientKillButton:hover:enabled { background-color: #f5a8b8; }
QPushButton#clientKillButton:pressed:enabled { background-color: #e06c75; }
QPushButton#clientAfkOnButton {
    background-color: #a6e3a1;
    color: #1e1e2e;
}
QPushButton#clientAfkOnButton:hover:enabled { background-color: #b8f0c0; }
QPushButton#clientAfkOnButton:pressed:enabled { background-color: #94e2d5; }
QPushButton[lastPressed="true"] {
    background-color: #a6e3a1;
    color: #1e1e2e;
}
QPushButton[lastPressed="true"]:hover { background-color: #b8f0c0; }
QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox {
    background-color: #313244;
    color: #cdd6f4;
    border: 1px solid #45475a;
    border-radius: 6px;
    padding: 5px 8px;
    min-height: 18px;
    selection-background-color: #89b4fa;
    selection-color: #1e1e2e;
}
QComboBox:focus, QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: #89b4fa; }
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: center right;
    border: none;
    background-color: transparent;
    width: 22px;
}
QComboBox::down-arrow { image: url(@ARROW_IMAGE@); width: 12px; height: 12px; }
QComboBox QAbstractItemView {
    background-color: #313244;
    color: #cdd6f4;
    border: 1px solid #585b70;
    selection-background-color: #45475a;
    selection-color: #cdd6f4;
    outline: none;
}
QSpinBox::up-button, QDoubleSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::down-button {
    width: 18px;
    border: none;
    background-color: transparent;
}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover, QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
    background-color: #45475a;
}
QCheckBox { spacing: 8px; }
QCheckBox::indicator {
    width: 18px;
    height: 18px;
    border-radius: 4px;
    border: 1px solid #585b70;
    background-color: #313244;
}
QCheckBox::indicator:hover { border-color: #89b4fa; }
QCheckBox::indicator:checked {
    background-color: #a6e3a1;
    border-color: #a6e3a1;
    image: url(@CHECK_IMAGE@);
}
QCheckBox:disabled { color: #7f849c; }
QCheckBox::indicator:disabled {
    background-color: #2a3148;
    border-color: #45475a;
}
QCheckBox::indicator:checked:disabled { background-color: #5b7a63; border-color: #5b7a63; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {
    background-color: #2a3148;
    color: #7f849c;
    border-color: #45475a;
}
QScrollArea { border: none; background-color: transparent; }
QScrollArea > QWidget > QWidget { background-color: transparent; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle { background: #45475a; border-radius: 3px; min-height: 24px; min-width: 24px; }
QScrollBar::handle:hover { background: #585b70; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QSplitter::handle { background-color: transparent; }
QSplitter::handle:horizontal { width: 8px; }
QLabel#sectionTitle {
    font-size: 12px;
    font-weight: 700;
    color: #89b4fa;
    padding-top: 6px;
}
QLabel#hint { color: #a6adc8; }
QLabel#clientsCount {
    font-size: 14px;
    font-weight: 600;
    color: #a6adc8;
}
QLabel#panelTitle {
    font-size: 15px;
    font-weight: 600;
    color: #cdd6f4;
}
QLabel#biggestMatch {
    background-color: #313244;
    border-radius: 6px;
    padding: 8px 10px;
}
QFrame#clientsPanel, QFrame#card {
    background-color: #181825;
    border: 1px solid #313244;
    border-radius: 8px;
}
QTableWidget {
    background-color: transparent;
    alternate-background-color: #1e1e2e;
    border: none;
    gridline-color: #313244;
    outline: none;
}
QTableWidget::item {
    padding: 4px 8px;
    border: none;
}
QHeaderView { background-color: transparent; }
QHeaderView::section {
    background-color: transparent;
    color: #a6adc8;
    padding: 6px 8px;
    border: none;
    border-bottom: 1px solid #313244;
    font-size: 12px;
    font-weight: 600;
}
QTableCornerButton::section { background-color: transparent; border: none; }
QListWidget#logClientList {
    background-color: #181825;
    border: 1px solid #313244;
    border-radius: 8px;
    padding: 4px;
    outline: none;
}
QListWidget#logClientList::item {
    padding: 7px 8px;
    border-radius: 5px;
}
QListWidget#logClientList::item:hover { background-color: #313244; }
QListWidget#logClientList::item:selected {
    background-color: #45475a;
    color: #cdd6f4;
}
QFrame#logViewerPanel {
    background-color: #11111b;
    border: 1px solid #313244;
    border-radius: 8px;
}
QTextEdit#logViewer {
    background-color: transparent;
    color: #cdd6f4;
    border: none;
    font-family: Consolas, "Cascadia Mono", "DejaVu Sans Mono", monospace;
    font-size: 12px;
}
QStatusBar {
    background-color: #181825;
    color: #a6adc8;
    border-top: 1px solid #313244;
}
QStatusBar::item { border: none; }
QStatusBar QLabel { padding: 2px 6px; font-size: 12px; }
QLabel#connectionState[state="online"] { color: #a6e3a1; }
QLabel#connectionState[state="offline"] { color: #f38ba8; }
QLabel#connectionState[state="connecting"] { color: #f9e2af; }
"""


def _dark_palette() -> QPalette:
    palette = QPalette()
    groups = (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive)
    colors = {
        QPalette.ColorRole.Window: BASE,
        QPalette.ColorRole.WindowText: TEXT,
        QPalette.ColorRole.Base: MANTLE,
        QPalette.ColorRole.AlternateBase: BASE,
        QPalette.ColorRole.Text: TEXT,
        QPalette.ColorRole.Button: SURFACE0,
        QPalette.ColorRole.ButtonText: TEXT,
        QPalette.ColorRole.ToolTipBase: SURFACE0,
        QPalette.ColorRole.ToolTipText: TEXT,
        QPalette.ColorRole.Highlight: BLUE,
        QPalette.ColorRole.HighlightedText: BASE,
        QPalette.ColorRole.PlaceholderText: MUTED,
        QPalette.ColorRole.Link: BLUE,
        QPalette.ColorRole.Light: SURFACE1,
        QPalette.ColorRole.Midlight: SURFACE0,
        QPalette.ColorRole.Mid: SURFACE0,
        QPalette.ColorRole.Dark: CRUST,
        QPalette.ColorRole.Shadow: CRUST,
    }
    for role, color in colors.items():
        for group in groups:
            palette.setColor(group, role, QColor(color))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(MUTED))
    for role, color in ((QPalette.ColorRole.Window, BASE), (QPalette.ColorRole.Base, MANTLE), (QPalette.ColorRole.Button, SURFACE0)):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(color))
    return palette


def _image_path(name: str, svg: str) -> str:
    """Stylesheets take images only from files, so the two small glyphs are written out once."""
    folder = os.path.join(tempfile.gettempdir(), "spiking-tool-controller")
    path = os.path.join(folder, name)
    try:
        os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(svg)
    except OSError:
        return ""
    return path.replace("\\", "/")


def build_stylesheet() -> str:
    sheet = DARK_STYLESHEET
    for token, name, svg in (("@CHECK_IMAGE@", "check.svg", _CHECK_SVG), ("@ARROW_IMAGE@", "arrow.svg", _ARROW_SVG)):
        image = _image_path(name, svg)
        if image:
            sheet = sheet.replace(token, image)
        else:
            # No image file: drop the line. A ticked box is still plainly green.
            sheet = "\n".join(line for line in sheet.split("\n") if token not in line)
    return sheet


def apply_dark_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    app.setPalette(_dark_palette())
    app.setStyleSheet(build_stylesheet())
    app.setFont(QFont("Segoe UI", 10))
