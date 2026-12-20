import asyncio
import os
import shutil
import sys
import tarfile
import time
import traceback

import pyuac
import requests
import socketio
import tomlkit

import logging

import sot
from client_handlers import ClientSessionState, register_client_handlers
from spiking_tool.client_update import maybe_update_client
from spiking_tool.client_logging import install_client_logging
from spiking_tool.display_check import check_display
from spiking_tool.net_identity import wake_identity
from spiking_tool.win_console import hide_console_window

VERSION = "3.6.0"
RECONNECT_DELAY_SECONDS = 3
# Before the first successful connection (a PC that has just booted may have no network yet).
STARTUP_RETRY_DELAY_SECONDS = 10
IP_DATABASE_URL = "https://ipdb.ashen.info"
IP_DATABASE_MAX_AGE_SECONDS = 86400
logger = logging.getLogger(__name__)


def _app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.getcwd()


def _config_path() -> str:
    return os.path.join(_app_dir(), "config.toml")


def _default_client_name() -> str:
    env_name = os.environ.get("SPIKING_TOOL_CLIENT_NAME", "").strip()
    if env_name:
        return env_name
    return os.environ.get("COMPUTERNAME", "client")


def get_config():
    config_path = _config_path()
    try:
        with open(config_path, "r", encoding="UTF-8") as f:
            config_file = tomlkit.parse(f.read())
    except FileNotFoundError:
        config_file = tomlkit.document()
        if sys.stdin.isatty():
            config_file["name"] = input("Enter name of this client: ")
        else:
            config_file["name"] = _default_client_name()
            logger.warning(
                "%s not found and no interactive console; using client name %r " "(set SPIKING_TOOL_CLIENT_NAME to override, or add show_console = true to config)",
                config_path,
                config_file["name"],
            )
        config_file.setdefault("url", "http://ashen.spiker.famkoets.nl")

    with open(config_path, "w", encoding="UTF-8") as f:
        f.write(tomlkit.dumps(config_file))

    return config_file


def _read_show_console_config() -> bool | None:
    try:
        with open(_config_path(), "r", encoding="UTF-8") as f:
            doc = tomlkit.parse(f.read())
        if "show_console" in doc:
            return bool(doc["show_console"])
    except (FileNotFoundError, OSError, ValueError):
        pass
    return None


def _show_console() -> bool:
    env = os.environ.get("SPIKING_TOOL_SHOW_CONSOLE", "").lower()
    if env in ("1", "true", "yes"):
        return True
    if env in ("0", "false", "no"):
        return False
    config_value = _read_show_console_config()
    if config_value is not None:
        return config_value
    return False


def _current_ip_database(mmdb_folder: str) -> tuple[str | None, int]:
    """Newest database in the folder as (file name, download timestamp)."""
    newest: tuple[str | None, int] = (None, 0)
    for name in os.listdir(mmdb_folder):
        if not name.endswith(".mmdb"):
            continue
        try:
            timestamp = int(name.split(".")[0])
        except (ValueError, TypeError):
            timestamp = 0
        if newest[0] is None or timestamp > newest[1]:
            newest = (name, timestamp)
    return newest


def _download_ip_database(spike_tool_temp: str, mmdb_folder: str) -> None:
    """
    Fetch a new database. The old one is only removed once the new one is in place, so a
    failed download (no network yet after a cold boot) leaves a working database behind.
    """
    work_folder = os.path.join(spike_tool_temp, "mmdb_download")
    shutil.rmtree(work_folder, ignore_errors=True)
    os.makedirs(work_folder)
    try:
        tar_path = os.path.join(work_folder, "mmdb.tar.gz")
        with requests.get(IP_DATABASE_URL, timeout=60) as response:
            response.raise_for_status()
            with open(tar_path, "wb") as f:
                f.write(response.content)
        with tarfile.open(tar_path) as tar:
            tar.extractall(work_folder)
        extracted = None
        for root, _dirs, files in os.walk(work_folder):
            if "GeoLite2-City.mmdb" in files:
                extracted = os.path.join(root, "GeoLite2-City.mmdb")
                break
        if extracted is None:
            raise FileNotFoundError("GeoLite2-City.mmdb not found in the downloaded archive")

        new_name = str(int(time.time())) + ".mmdb"
        shutil.move(extracted, os.path.join(mmdb_folder, new_name))
        # ConnectionManager opens the first file in the folder, so only the new one may remain.
        for name in os.listdir(mmdb_folder):
            if name != new_name:
                path = os.path.join(mmdb_folder, name)
                try:
                    shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
                except OSError:
                    logger.warning("Could not remove old database file %s", path)
    finally:
        shutil.rmtree(work_folder, ignore_errors=True)


async def ensure_ip_database(spike_tool_temp: str) -> None:
    """Make sure an IP database exists, refreshing it daily. Only blocks while there is none at all."""
    logger.info("Checking database...")
    mmdb_folder = os.path.join(spike_tool_temp, "mmdb")
    os.makedirs(mmdb_folder, exist_ok=True)

    attempt = 0
    while True:
        current, timestamp = _current_ip_database(mmdb_folder)
        if current is not None and timestamp >= int(time.time()) - IP_DATABASE_MAX_AGE_SECONDS:
            logger.info("Database already up to date")
            return
        logger.info("Database out of date" if current else "No IP database yet")
        logger.info("Downloading new IP database...")
        try:
            await asyncio.to_thread(_download_ip_database, spike_tool_temp, mmdb_folder)
            logger.info("Database updated")
            return
        except Exception as exc:  # pylint: disable=broad-except
            if current is not None:
                logger.warning("Database download failed (%s); keeping the existing one", exc)
                return
            attempt += 1
            delay = min(60, STARTUP_RETRY_DELAY_SECONDS * attempt)
            logger.warning("Database download failed (%s); retrying in %ss", exc, delay)
            await asyncio.sleep(delay)


def _config_text(config, key: str) -> str:
    value = config.get(key, "")
    return str(value).strip() if value is not None else ""


async def main():
    show_console = _show_console()
    install_client_logging(console_output=show_console)
    if not show_console:
        hide_console_window()

    config = get_config()

    logger.info("Checking for updates...")
    if maybe_update_client(VERSION):
        sys.exit(0)

    logger.info("Starting client...")

    spike_tool_temp = os.path.join(os.environ["LOCALAPPDATA"], "SpikingTool")
    await ensure_ip_database(spike_tool_temp)

    sio = socketio.AsyncClient()
    connection = sot.ConnectionManager()
    automation = sot.AutomationManager()
    anti_afk_manager = sot.AntiAfkManager(connection, screen=automation.screen)
    client_state = ClientSessionState()
    # Optional config.toml keys: client_key (the server's CLIENT_KEY), and for hold PCs
    # gamertag, holds = true and invite_accept (see sot/invite_accept.py).
    gamertag = _config_text(config, "gamertag")
    client_key = _config_text(config, "client_key")
    _, periodic_checks, hold_runner = register_client_handlers(
        sio,
        config["name"],
        connection,
        automation,
        anti_afk_manager,
        client_state,
        gamertag=gamertag,
        invite_accept=_config_text(config, "invite_accept") or None,
    )

    wake = {"mac": "", "broadcast": ""}
    display = {"ok": True}
    if gamertag:
        display["ok"], display_problem = check_display()
        if display["ok"]:
            logger.info("Display check passed; this PC can run holds as %s", gamertag)
        else:
            logger.error("Display check failed: %s", display_problem)

    def build_auth() -> dict:
        """Called for every connection attempt, so the server always gets the current state."""
        auth = {"name": config["name"], "type": "client", "version": VERSION}
        if client_key:
            auth["key"] = client_key
        if gamertag:
            if not wake["mac"]:
                wake["mac"], wake["broadcast"] = wake_identity(config["url"])
            auth.update(
                {
                    "gamertag": gamertag,
                    "capabilities": ["hold"],
                    "holds": bool(config.get("holds", False)),
                    "mac": wake["mac"],
                    "broadcast": wake["broadcast"],
                    "display_ok": display["ok"],
                    "afk": anti_afk_manager.enabled,
                    "hold": hold_runner.status() if hold_runner is not None else None,
                }
            )
        return auth

    try:
        while True:
            try:
                if sio.connected:
                    await sio.disconnect()
            except Exception:
                pass

            try:
                await sio.connect(config["url"], auth=build_auth)
                await sio.wait()
            except socketio.exceptions.ConnectionError as exc:
                if not client_state.connected_once:
                    # Keep trying: after a cold boot the network or the server may not be up yet.
                    logger.error(
                        "Unable to connect to server at %s (%s); retrying in %ss",
                        config["url"],
                        exc,
                        STARTUP_RETRY_DELAY_SECONDS,
                    )
                    await asyncio.sleep(STARTUP_RETRY_DELAY_SECONDS)
                    continue
                logger.warning(
                    "Disconnected from server (AFK and automation keep running); retrying in %ss",
                    RECONNECT_DELAY_SECONDS,
                )
                await asyncio.sleep(RECONNECT_DELAY_SECONDS)
            except Exception:
                if not client_state.connected_once:
                    logger.exception("Client failed before connecting to server")
                    connection.stop()
                    os._exit(1)
                logger.exception(
                    "Server connection error (local automation continues); retrying in %ss",
                    RECONNECT_DELAY_SECONDS,
                )
                await asyncio.sleep(RECONNECT_DELAY_SECONDS)
    finally:
        await periodic_checks.stop()


def _running_frozen() -> bool:
    return getattr(sys, "frozen", False)


if __name__ == "__main__":
    if pyuac.isUserAdmin():
        try:
            asyncio.run(main())
        except Exception:
            traceback.print_exc()
            sys.exit(1)
    elif _running_frozen():
        # Packaged Client.exe — elevation target is the built binary, not venv python.
        try:
            pyuac.runAsAdmin(wait=False)
        except Exception as exc:
            if getattr(exc, "winerror", None) == 1223:
                print(
                    "Admin elevation was blocked or canceled.\n" "Right-click Client.exe and choose Run as administrator.",
                    file=sys.stderr,
                )
            else:
                raise
        sys.exit(0)
    else:
        print(
            "This client must run as Administrator (WinDivert packet capture).\n"
            "Windows often blocks auto-elevation of python.exe as a false positive.\n\n"
            "Do this instead:\n"
            "  1. Double-click run_client_admin.bat in the project folder\n"
            "  2. Or open PowerShell as Administrator, then:\n"
            "       .\\.venv\\Scripts\\Activate.ps1\n"
            "       py client.py\n\n"
            "If Defender still blocks it, run scripts\\defender_exclusions.ps1 once from admin PowerShell.",
            file=sys.stderr,
        )
        sys.exit(1)
