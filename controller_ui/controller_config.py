"""Where the controller connects and the key it presents.

Read from ``controller.toml`` beside the controller (or the working folder when run from
source), with environment variables on top. The file holds a key, so it is git-ignored::

    url = "https://example.invalid"
    key = "the server's CONTROLLER_KEY"
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from typing import Mapping, Optional

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://ashen.spiker.famkoets.nl"
CONFIG_FILENAME = "controller.toml"
ENV_URL = "SPIKING_TOOL_URL"
ENV_KEY = "SPIKING_TOOL_CONTROLLER_KEY"


class ControllerConfigError(Exception):
    """controller.toml exists but cannot be used; the message is written for the person running the controller."""


@dataclass(frozen=True)
class ControllerConfig:
    url: str = DEFAULT_URL
    key: str = ""

    def auth(self) -> dict[str, str]:
        auth = {"name": "Controller", "type": "controller"}
        if self.key:
            auth["key"] = self.key
        return auth


def default_config_path() -> str:
    folder = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.getcwd()
    return os.path.join(folder, CONFIG_FILENAME)


def _parse_toml(text: str) -> Mapping[str, object]:
    """Read TOML with the standard library where it has a parser (Python 3.11+), else tomlkit."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomlkit

        return tomlkit.parse(text)
    return tomllib.loads(text)


def load_controller_config(path: Optional[str] = None, env: Optional[Mapping[str, str]] = None) -> ControllerConfig:
    env = os.environ if env is None else env
    path = path or default_config_path()
    url, key = "", ""
    if os.path.isfile(path):
        # A file that is there but unreadable must stop the controller. Carrying on with the
        # defaults would connect to the live server, without a key, behind the person's back.
        try:
            with open(path, "r", encoding="UTF-8") as handle:
                document = _parse_toml(handle.read())
        except Exception as error:  # pylint: disable=broad-except
            raise ControllerConfigError(
                f"{path} could not be read: {error}\n"
                "Text values need quotes, for example:\n"
                '    url = "http://127.0.0.1:5000"\n'
                "    key = 'the-controller-key'"
            ) from error
        url = str(document.get("url") or "").strip()
        key = str(document.get("key") or "").strip()
    url = env.get(ENV_URL, "").strip() or url or DEFAULT_URL
    key = env.get(ENV_KEY, "").strip() or key
    return ControllerConfig(url=url, key=key)
