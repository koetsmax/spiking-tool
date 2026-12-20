"""Notification-area (tray) icon for the client, which otherwise runs without a window.

The menu shows which client this is, opens the log folder and quits the client. The icon is
optional: if it cannot be created (pystray missing, no desktop) the client runs without it.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)

ICON_SIZE = 64


def _icon_image():
    """A dark rounded square with a light blue spike, drawn here so no image file is needed."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, ICON_SIZE - 3, ICON_SIZE - 3), radius=14, fill=(30, 30, 46, 255))
    draw.polygon([(36, 8), (16, 36), (29, 36), (25, 56), (48, 26), (34, 26)], fill=(137, 180, 250, 255))
    return image


class TrayIcon:
    def __init__(self, title: str, *, on_quit: Callable[[], None], logs_dir: Optional[str] = None) -> None:
        self._title = title
        self._on_quit = on_quit
        self._logs_dir = logs_dir
        self._icon = None

    def start(self) -> bool:
        """Show the icon. False (with a log line) when that is not possible; never raises."""
        try:
            import pystray

            items = [pystray.MenuItem(self._title, None, enabled=False), pystray.Menu.SEPARATOR]
            if self._logs_dir:
                items.append(pystray.MenuItem("Open logs folder", self._open_logs))
            items.append(pystray.MenuItem("Quit client", self._quit))
            self._icon = pystray.Icon("spiking-tool-client", _icon_image(), self._title, pystray.Menu(*items))
            threading.Thread(target=self._run, name="tray-icon", daemon=True).start()
            return True
        except Exception as error:  # pylint: disable=broad-except
            logger.warning("No tray icon (%s: %s); the client runs without it", type(error).__name__, error)
            self._icon = None
            return False

    def _run(self) -> None:
        try:
            self._icon.run()
        except Exception:  # pylint: disable=broad-except
            logger.exception("The tray icon stopped")

    def _open_logs(self, *_args) -> None:
        try:
            os.startfile(self._logs_dir)  # type: ignore[attr-defined]  # Windows only
        except OSError as error:
            logger.warning("Could not open the logs folder: %s", error)

    def _quit(self, *_args) -> None:
        try:
            self._icon.title = f"{self._title} (quitting)"
        except Exception:  # pylint: disable=broad-except
            pass
        self._on_quit()

    def stop(self) -> None:
        """Remove the icon; without this Windows keeps showing it until the mouse passes over."""
        icon, self._icon = self._icon, None
        if icon is None:
            return
        try:
            icon.stop()
        except Exception:  # pylint: disable=broad-except
            pass
