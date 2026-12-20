import asyncio
import os
import shutil
import sys
import tarfile
import threading
import time
import traceback

import pyuac
import requests
import socketio
import tomlkit

import logging

import sot
from client_handlers import ClientLifecycle, ClientSessionState, register_client_handlers
from spiking_tool import startup_task
from spiking_tool.audio_mute import mute_outputs
from spiking_tool.auto_signin import ensure_auto_signin
from spiking_tool.bundled_templates import bundled_templates_dir, unpack_templates
from spiking_tool.client_update import maybe_update_client
from spiking_tool.client_logging import client_logs_dir, install_client_logging
from spiking_tool.console_session import ConsoleSessionKeeper, is_remote_session
from spiking_tool.display_check import check_display
from spiking_tool.net_identity import wake_identity
from spiking_tool.tray import TrayIcon
from spiking_tool.virtual_display import ensure_virtual_display
from spiking_tool.wake_setup import ensure_wake_on_lan
from spiking_tool.win_console import disable_quick_edit, hide_console_window

# YYYY.WW for the first build of an ISO week, YYYY.WW.Rev for every build after it. The tag
# of a build is exactly this value. scripts/bump_version.py sets it.
VERSION = "2026.51"
RECONNECT_DELAY_SECONDS = 3
# Before the first successful connection (a PC that has just booted may have no network yet).
STARTUP_RETRY_DELAY_SECONDS = 10
IP_DATABASE_URL = "https://ipdb.ashen.info"
IP_DATABASE_MAX_AGE_SECONDS = 86400
# Quit in the tray menu ends the client. If winding down hangs, the client still ends after
# this long: quickly when idle, later during a hold, because the game is closed first.
TRAY_QUIT_SECONDS = 8
TRAY_QUIT_HOLD_SECONDS = 75
logger = logging.getLogger(__name__)


def _app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.getcwd()


def _unpack_templates() -> None:
    """Write the template pictures packed into client.exe into ``img`` beside it."""
    if not _running_frozen():
        return
    target = os.path.join(_app_dir(), "img")
    source = bundled_templates_dir()
    if source is None:
        logger.warning("This build has no template pictures packed in; using what is in %s", target)
        return
    written = unpack_templates(source, target)
    logger.info("Template pictures from this build: %d written to %s%s", len(written), target, f" ({', '.join(written)})" if written else "")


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


def _read_config_flag(key: str) -> bool | None:
    """A true/false key of config.toml, read on its own (before the client has started)."""
    try:
        with open(_config_path(), "r", encoding="UTF-8") as f:
            doc = tomlkit.parse(f.read())
        if key in doc:
            return bool(doc[key])
    except (FileNotFoundError, OSError, ValueError):
        pass
    return None


def _read_show_console_config() -> bool | None:
    return _read_config_flag("show_console")


def _use_startup_task() -> bool:
    """Optional config.toml key ``startup_task = false`` keeps the client away from Task Scheduler."""
    return _read_config_flag("startup_task") is not False


def _ensure_startup_task(config) -> None:
    """
    Register the task that starts this program elevated without a UAC prompt (packaged client only).

    A hold PC (one with a gamertag) also starts the client at sign-in, because it is woken
    over the network with nobody there; ``start_at_logon`` in config.toml overrides that.
    """
    if not _running_frozen() or not _use_startup_task():
        return
    start_at_logon = config.get("start_at_logon")
    if start_at_logon is None:
        start_at_logon = bool(_config_text(config, "gamertag"))
    try:
        result = startup_task.ensure_task(os.path.abspath(sys.executable), start_at_logon=bool(start_at_logon))
    except Exception as error:  # pylint: disable=broad-except
        logger.warning("Could not register the startup task (%s); starting the client will keep asking for permission", error)
        return
    if result != "unchanged":
        logger.info(
            "Startup task %s: this client now starts without a UAC prompt%s",
            result,
            ", and by itself when this user signs in" if start_at_logon else "",
        )


def _forget_windows_password(config) -> None:
    """Take the one-time ``windows_password`` out of config.toml again."""
    try:
        if "windows_password" in config:
            del config["windows_password"]
        with open(_config_path(), "w", encoding="UTF-8") as f:
            f.write(tomlkit.dumps(config))
        logger.info("Automatic sign-in: removed windows_password from config.toml")
    except Exception as error:  # pylint: disable=broad-except
        logger.error("Could not remove windows_password from config.toml (%s); delete that line by hand", error)


def _start_tray(config, lifecycle: ClientLifecycle, loop: asyncio.AbstractEventLoop) -> None:
    """Tray icon with Quit, so a client that runs without a window can be stopped by hand."""

    def end_now(reason: str) -> None:
        # Writing the log line can itself hang (a console that is paused by a text
        # selection), so the exit below does not depend on it.
        last_resort = threading.Timer(2.0, os._exit, args=(0,))
        last_resort.daemon = True
        last_resort.start()
        logger.warning("Quit: %s; ending the client now", reason)
        tray.stop()
        try:
            logging.shutdown()
        except Exception:  # pylint: disable=broad-except
            pass
        os._exit(0)

    def quit_client() -> None:
        logger.info("Quit chosen in the tray menu")
        if lifecycle.request_shutdown is None:
            # Still starting up (update check, database download): nothing to wind down yet.
            end_now("the client was still starting")
        try:
            in_hold = lifecycle.in_hold is not None and lifecycle.in_hold()
        except Exception:  # pylint: disable=broad-except
            in_hold = False
        # Started first, so the client ends even when the steps below fail or never run
        # (for example while the main loop is stuck).
        seconds = TRAY_QUIT_HOLD_SECONDS if in_hold else TRAY_QUIT_SECONDS
        force = threading.Timer(seconds, end_now, args=(f"winding down took longer than {seconds} seconds",))
        force.daemon = True
        force.start()
        try:
            asyncio.run_coroutine_threadsafe(lifecycle.request_shutdown("the tray menu"), loop)
        except Exception as error:  # pylint: disable=broad-except
            end_now(f"the shutdown could not be started ({type(error).__name__}: {error})")

    tray = TrayIcon(
        f"Spiking Tool client {VERSION} ({config['name']})",
        on_quit=quit_client,
        logs_dir=client_logs_dir(),
    )
    if tray.start():
        lifecycle.exit_hooks.append(tray.stop)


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
    if show_console:
        disable_quick_edit()
    else:
        hide_console_window()

    config = get_config()
    lifecycle = ClientLifecycle()
    _start_tray(config, lifecycle, asyncio.get_running_loop())
    await asyncio.to_thread(_ensure_startup_task, config)

    logger.info("This is client %s. Checking for updates...", VERSION)
    # ``update_prereleases = true`` in config.toml also takes test builds (pre-releases).
    if maybe_update_client(VERSION, prereleases=config.get("update_prereleases") is True):
        for hook in lifecycle.exit_hooks:
            hook()
        sys.exit(0)

    logger.info("Starting client...")
    _unpack_templates()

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
        lifecycle=lifecycle,
    )

    wake = {"mac": "", "broadcast": "", "checked": False, "problem": ""}
    display = {"ok": True, "problem": ""}
    # What is wrong with this hold PC's unattended setup, shown in the controller's Holds tab.
    unattended = {"signin": "", "display": ""}

    async def prepare_wake_on_lan() -> None:
        """
        Hold PCs are woken over the network: set the Windows side of that up, once, as soon
        as the network card that reaches the server is known (and the BIOS side on HP PCs).
        What cannot be fixed here is reported to the server.
        """
        if not gamertag or wake["checked"]:
            return
        if not wake["mac"]:
            wake["mac"], wake["broadcast"] = wake_identity(config["url"])
        if not wake["mac"]:
            return  # no network yet; tried again before the next connection attempt
        wake["checked"] = True
        setup = await asyncio.to_thread(ensure_wake_on_lan, wake["mac"])
        wake["problem"] = setup.problem
        for change in setup.changes:
            logger.info("Wake-on-LAN: %s", change)
        # Always say what the BIOS actually holds, so "fine" can be checked against it.
        if setup.bios_read:
            logger.info("Wake-on-LAN: the HP BIOS reads (before any change above): %s", setup.bios_read)
        else:
            logger.info("Wake-on-LAN: the BIOS cannot be read on this PC; its Wake-on-LAN setting has to be checked by hand")
        if setup.ok:
            logger.info("Wake-on-LAN: Windows is set up for %s", setup.adapter)
        else:
            logger.error("Wake-on-LAN is not ready: %s", setup.problem)
    def prepare_auto_signin() -> None:
        """
        A hold PC is woken with nobody there, so Windows has to sign in by itself. Check
        that, and switch it on when config.toml holds a one-time ``windows_password``.
        """
        if config.get("auto_signin") is False:
            return
        password = _config_text(config, "windows_password")
        result = ensure_auto_signin(password)
        if password:
            # Used or rejected: either way it does not stay in the file.
            _forget_windows_password(config)
        unattended["signin"] = result.problem
        for change in result.changes:
            logger.info("Automatic sign-in: %s", change)
        if result.ok:
            logger.info("Automatic sign-in: Windows signs this user in by itself at every start")
        else:
            logger.error("Automatic sign-in is not ready: %s", result.problem)

    def prepare_display() -> None:
        """Install or repair the virtual display (unless switched off), then test the screen."""
        if config.get("virtual_display") is not False:
            # The main display is not moved under a running game: its window would be left
            # on the wrong screen. The next hold starts with the game closed and corrects it.
            result = ensure_virtual_display(
                spike_tool_temp,
                remote_session=is_remote_session(),
                change_layout=not automation.screen.sotgame_running(),
            )
            unattended["display"] = result.problem
            for change in result.changes:
                logger.info("Virtual display: %s", change)
            for note in result.notes:
                logger.info("Virtual display: %s", note)
            if result.ok:
                logger.info("Virtual display: the driver is installed and switched on")
            else:
                logger.error("Virtual display is not ready: %s", result.problem)
        display["ok"], display["problem"] = check_display()
        if display["ok"]:
            logger.info("Display check passed; this PC can run holds as %s", gamertag)
        else:
            logger.error("Display check failed: %s", display["problem"])

    def mute_audio() -> None:
        """Nobody listens to a hold PC, so every audio output is kept muted (unless switched off)."""
        if config.get("mute_audio") is False:
            return
        result = mute_outputs()
        if result.muted:
            logger.info("Sound: muted %s audio output(s), so this PC stays silent", result.muted)
        for problem in result.errors:
            logger.warning("Sound: this PC's audio could not be muted: %s", problem)

    def before_hold() -> None:
        mute_audio()
        prepare_display()

    async def after_console_restore() -> None:
        """The desktop came back from Remote Desktop to this PC's own screen: look at it again."""
        # This PC's own audio outputs are back with it. Mute them at once, and once more
        # after Windows has had a moment to bring the screen and its devices up.
        await asyncio.to_thread(mute_audio)
        await asyncio.sleep(3)
        await asyncio.to_thread(mute_audio)
        await asyncio.to_thread(prepare_display)
        if lifecycle.report_display_health is not None:
            await lifecycle.report_display_health()

    if gamertag:
        await asyncio.to_thread(prepare_auto_signin)
        await asyncio.to_thread(mute_audio)
        await asyncio.to_thread(prepare_display)
        # Every hold starts by muting again and looking at the display, with the game still closed.
        lifecycle.prepare_display = before_hold
        if config.get("keep_console_session") is not False:
            loop = asyncio.get_running_loop()
            keeper = ConsoleSessionKeeper(on_restored=lambda: asyncio.run_coroutine_threadsafe(after_console_restore(), loop))
            keeper.start()
            lifecycle.exit_hooks.append(keeper.stop)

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
                    "display_problem": display["problem"],
                    "wol_problem": wake["problem"],
                    "setup_problem": "; ".join(text for text in (unattended["signin"], unattended["display"]) if text),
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
                await prepare_wake_on_lan()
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
        # Packaged Client.exe. Once the client has registered its startup task, the task
        # starts it elevated without a UAC prompt; before that (the very first start, or
        # after the program was moved) Windows asks once.
        if _use_startup_task() and startup_task.start_through_task(os.path.abspath(sys.executable)):
            sys.exit(0)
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
