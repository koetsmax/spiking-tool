import sys

try:
    from .ConnectionManager import ConnectionManager
    from .AutomationManager import AutomationManager
    from .AntiAfkManager import AntiAfkManager
except Exception:  # pylint: disable=broad-except
    # The managers drive the game and need Windows-only modules. The controller only needs the
    # region list from this package, so off Windows it may load without them.
    if sys.platform == "win32":
        raise
from .Region import Region, region_from_name
