"""Read and write one small JSON file safely (the server's saved state on the /data volume)."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Any

logger = logging.getLogger(__name__)


def read_json(path: str | None) -> Any:
    """The file's content, or None when there is no file or it cannot be read."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        logger.exception("Could not read %s; starting without it", path)
        return None


def write_json(path: str | None, payload: Any) -> bool:
    """Replace the file in one step, so a crash half-way never leaves a broken file."""
    if not path:
        return False
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        handle_fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".save-", suffix=".tmp")
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        os.replace(temp_path, path)
        return True
    except OSError:
        logger.exception("Could not write %s", path)
        return False
