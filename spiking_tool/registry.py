"""Persistent list of hold PCs, so the server knows about PCs that are switched off.

Stored as one JSON file (on the ``/data`` volume in Docker). Entries are keyed by
gamertag, the one identity that survives reconnects and renames.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass
from typing import Optional

from spiking_tool.holds import client_key
from spiking_tool.wol import format_mac

logger = logging.getLogger(__name__)


@dataclass
class RegistryEntry:
    gamertag: str
    name: str = ""
    mac: str = ""
    broadcast: str = ""
    holds: bool = False
    last_seen: float = 0.0
    version: str = ""
    # What the client last said is wrong with its Wake-on-LAN setup ("" = fine or not reported).
    wake_problem: str = ""
    # What else the client last said is missing for running unattended (automatic sign-in,
    # the virtual display). Kept while the PC is off: it explains why a woken PC stays away.
    setup_problem: str = ""

    @property
    def wakeable(self) -> bool:
        return bool(self.mac)


class ClientRegistry:
    def __init__(self, path: str | None) -> None:
        self._path = path or None
        self._entries: dict[str, RegistryEntry] = {}
        self._load()

    def _load(self) -> None:
        if not self._path or not os.path.isfile(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            logger.exception("Could not read client registry %s; starting empty", self._path)
            return
        known_fields = set(RegistryEntry.__dataclass_fields__)
        for item in raw.get("clients", []) if isinstance(raw, dict) else []:
            if not isinstance(item, dict) or not item.get("gamertag"):
                continue
            entry = RegistryEntry(**{name: value for name, value in item.items() if name in known_fields})
            self._entries[client_key(entry.gamertag)] = entry
        logger.info("Loaded %s hold PCs from %s", len(self._entries), self._path)

    def _save(self) -> None:
        if not self._path:
            return
        payload = {"clients": [asdict(entry) for entry in self.entries()]}
        directory = os.path.dirname(os.path.abspath(self._path))
        try:
            os.makedirs(directory, exist_ok=True)
            handle_fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".clients-", suffix=".tmp")
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            os.replace(temp_path, self._path)
        except OSError:
            logger.exception("Could not write client registry %s", self._path)

    def entries(self) -> list[RegistryEntry]:
        return sorted(self._entries.values(), key=lambda entry: client_key(entry.gamertag))

    def get(self, key: str) -> Optional[RegistryEntry]:
        return self._entries.get(key)

    def record_connect(
        self,
        gamertag: str,
        *,
        name: str,
        mac: str = "",
        broadcast: str = "",
        holds_default: bool = False,
        version: str = "",
        wake_problem: str = "",
        setup_problem: str = "",
        now: float,
    ) -> RegistryEntry:
        """Remember a hold PC that just connected.

        ``holds_default`` (the client's own config) only seeds a PC seen for the first
        time; afterwards the stored switch, changed from the controller, is the truth.
        """
        key = client_key(gamertag)
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = RegistryEntry(gamertag=gamertag, holds=holds_default)
        entry.gamertag = gamertag
        entry.name = name
        entry.version = version
        entry.wake_problem = wake_problem
        entry.setup_problem = setup_problem
        entry.last_seen = now
        if mac:
            try:
                entry.mac = format_mac(mac)
                entry.broadcast = broadcast or entry.broadcast
            except ValueError:
                logger.warning("Ignoring invalid MAC %r reported by %s", mac, gamertag)
        self._save()
        return entry

    def set_holds(self, key: str, enabled: bool) -> None:
        entry = self._entries.get(key)
        if entry is not None and entry.holds != enabled:
            entry.holds = enabled
            self._save()

    def touch(self, key: str, now: float) -> None:
        entry = self._entries.get(key)
        if entry is not None:
            entry.last_seen = now
            self._save()

    def forget(self, key: str) -> bool:
        if self._entries.pop(key, None) is None:
            return False
        self._save()
        return True
