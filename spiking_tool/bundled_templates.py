"""The template pictures packed into client.exe.

The automation looks for its templates as ``img/<name>.png`` in the client's folder.
``client.spec`` packs the repo's ``img`` folder into client.exe, and the packaged client writes
those pictures into ``img`` beside itself at start. A new build therefore brings its templates
along, and nothing has to be copied to a PC by hand.

A picture from the build replaces a file of the same name. Files that are only in the folder
(``error_continue.png`` on one PC, or a crop that is being tried out under a new name) are left
alone.
"""

from __future__ import annotations

import filecmp
import logging
import os
import shutil
import sys

logger = logging.getLogger(__name__)


def bundled_templates_dir() -> str | None:
    """The ``img`` folder inside the running client.exe, or None when there is none."""
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return None
    path = os.path.join(base, "img")
    return path if os.path.isdir(path) else None


def unpack_templates(source: str, target: str) -> list[str]:
    """Write every file of ``source`` that ``target`` lacks or has differently; return their names.

    A file that cannot be written is logged and skipped: the client then runs with the picture
    that is there.
    """
    written: list[str] = []
    for name in sorted(os.listdir(source)):
        packed = os.path.join(source, name)
        if not os.path.isfile(packed):
            continue
        local = os.path.join(target, name)
        try:
            if os.path.isfile(local) and filecmp.cmp(packed, local, shallow=False):
                continue
            os.makedirs(target, exist_ok=True)
            # Through a second file, so a template is never half written.
            partial = local + ".new"
            shutil.copyfile(packed, partial)
            os.replace(partial, local)
        except OSError as exc:
            logger.warning("Could not write the template %s: %s", local, exc)
            continue
        written.append(name)
    return written
