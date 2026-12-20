"""Auto-update for the packaged spiking-tool client.

The client looks for a newer build once, at its start, before it connects to the server, so
an update never interrupts a hold or a spike. Builds come from the GitHub releases that
``.github/workflows/build-client.yml`` publishes:

* By default a client follows the release GitHub marks "Latest" and updates when that
  release's tag is a higher version than its own ``VERSION``.
* With ``update_prereleases = true`` in config.toml it follows the newest release of any
  kind, pre-releases (the test builds) included. Test builds share one ``VERSION``, so there
  the question is not "is it a higher version" but "is it the build I am running", answered
  by comparing SHA-256 hashes.

The download is checked against the size, and the SHA-256 when GitHub gives one, that the
release lists for ``client.exe``. A small PowerShell script then swaps the exe once the
client has exited. It puts the old exe back when the swap fails or the new client does not
stay up, and it always starts a client again. What it did is in ``update.log`` in the
updater folder, which the next client start copies into the client log.

An update that did not end with the new build running is not tried again for the same
release: the PC would otherwise download and fail at every start.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

GITHUB_RELEASES = "https://api.github.com/repos/koetsmax/spiking-tool/releases"
GITHUB_USER_AGENT = "spiking-tool-client"
EXE_NAME = "client.exe"
# Used when GitHub does not say how big the file is: anything smaller is not a client.
MIN_CLIENT_EXE_BYTES = 5_000_000
DOWNLOAD_ATTEMPTS = 3
# How long the new client has to stay up before the old exe is thrown away.
NEW_CLIENT_SETTLE_SECONDS = 20

SWAP_SCRIPT = r"""
param (
    [string]$exe,
    [string]$new,
    [int]$process_id,
    [string]$log,
    [int]$settle_seconds = 20
)

$ErrorActionPreference = "Stop"

function Say([string]$text) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $text
    Write-Output $line
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

function Start-Client {
    return Start-Process -FilePath $exe -WorkingDirectory (Split-Path -Parent $exe) -PassThru
}

$backup = "$exe.old"
$installed = $false

try {
    Say "Updating $exe"

    # The client exits by itself once it has started this script; make sure after a while.
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Process -Id $process_id -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) {
        Start-Sleep -Milliseconds 500
    }
    if (Get-Process -Id $process_id -ErrorAction SilentlyContinue) {
        Stop-Process -Id $process_id -Force
    }

    if (-not (Test-Path -LiteralPath $new)) { throw "the downloaded client is missing: $new" }
    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Force }

    # Windows can keep the exe locked for a moment after its process has ended.
    for ($try = 1; ; $try++) {
        try {
            Move-Item -LiteralPath $exe -Destination $backup
            break
        }
        catch {
            if ($try -ge 15) { throw }
            Start-Sleep -Seconds 1
        }
    }
    try {
        Move-Item -LiteralPath $new -Destination $exe
        $installed = $true
    }
    catch {
        Move-Item -LiteralPath $backup -Destination $exe
        throw
    }
    Say "The new client is in place"
}
catch {
    Say "The update failed, the old client stays: $($_.Exception.Message)"
}

try {
    $client = Start-Client
    Say "Started the client"
    if ($installed) {
        # A build that does not stay up must not take the PC out: go back to the old one.
        Start-Sleep -Seconds $settle_seconds
        if ($client.HasExited) {
            Say "The new client stopped within $settle_seconds seconds; putting the old client back"
            Remove-Item -LiteralPath $exe -Force
            Move-Item -LiteralPath $backup -Destination $exe
            $client = Start-Client
            Say "Started the old client"
        }
        else {
            Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
            Say "Update finished"
        }
    }
}
catch {
    Say "Could not start the client: $($_.Exception.Message)"
    exit 1
}
"""


@dataclass(frozen=True)
class Release:
    tag: str
    url: str
    size: int = 0  # 0 = GitHub did not say
    sha256: str = ""  # "" = GitHub did not say
    prerelease: bool = False


@dataclass(frozen=True)
class Attempt:
    """The last update this PC started: which release, and the hash of the exe it downloaded."""

    tag: str = ""
    sha256: str = ""


def parse_release(raw: Any) -> Optional[Release]:
    """One release from the GitHub API, or None when it is a draft or carries no client.exe."""
    if not isinstance(raw, dict) or raw.get("draft") or not raw.get("tag_name"):
        return None
    for asset in raw.get("assets") or []:
        if isinstance(asset, dict) and str(asset.get("name", "")).lower() == EXE_NAME and asset.get("browser_download_url"):
            digest = str(asset.get("digest") or "")
            size = asset.get("size")
            return Release(
                tag=str(raw["tag_name"]),
                url=str(asset["browser_download_url"]),
                size=size if isinstance(size, int) and size > 0 else 0,
                sha256=digest[len("sha256:") :].lower() if digest.lower().startswith("sha256:") else "",
                prerelease=bool(raw.get("prerelease")),
            )
    return None


def newest_release(raw_releases: Any) -> Optional[Release]:
    """The newest release with a client.exe; GitHub lists releases newest first."""
    for raw in raw_releases if isinstance(raw_releases, list) else []:
        release = parse_release(raw)
        if release is not None:
            return release
    return None


def _version_key(text: str) -> Optional[tuple[int, ...]]:
    parts = text.strip().lstrip("vV").split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def is_newer_version(tag: str, current_version: str) -> Optional[bool]:
    """Whether a release tag is a higher version than ours; None when either is not a plain version."""
    online, current = _version_key(tag), _version_key(current_version)
    if online is None or current is None:
        return None
    width = max(len(online), len(current))
    return online + (0,) * (width - len(online)) > current + (0,) * (width - len(current))


def decide(release: Release, *, current_version: str, prereleases: bool, own_sha256: Callable[[], str], last: Attempt) -> tuple[bool, str]:
    """
    Whether to install ``release``, and why (not). ``own_sha256`` hashes the running exe; it
    is only called when the answer depends on it.
    """
    if not prereleases:
        newer = is_newer_version(release.tag, current_version)
        if newer is None:
            return False, f"cannot compare version {current_version} with release {release.tag}"
        if not newer:
            return False, f"up to date ({current_version})"
    else:
        running = own_sha256()
        if (release.sha256 and release.sha256 == running) or (last.tag == release.tag and last.sha256 == running):
            return False, f"up to date (running build {release.tag})"
    if last.tag == release.tag and last.sha256 != own_sha256():
        return False, f"the update to {release.tag} did not work last time, so it is not tried again (see update.log; a newer release is tried normally)"
    return True, f"updating {current_version} to {release.tag}"


def check_download(release: Release, size: int, sha256: str) -> str:
    """What is wrong with a finished download ("" = nothing)."""
    if release.size and size != release.size:
        return f"it is {size} bytes, the release says {release.size}"
    if not release.size and size < MIN_CLIENT_EXE_BYTES:
        return f"it is only {size} bytes"
    if release.sha256 and sha256 != release.sha256:
        return "its SHA-256 is not the one the release lists"
    return ""


# --- files -----------------------------------------------------------------------------


def _updater_dir() -> str:
    return os.path.join(os.environ["LOCALAPPDATA"], "SpikingTool", "updater")


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_attempt(path: str) -> Attempt:
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        return Attempt(tag=str(raw.get("tag") or ""), sha256=str(raw.get("sha256") or ""))
    except (OSError, ValueError, AttributeError):
        return Attempt()


def write_attempt(path: str, attempt: Attempt) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"tag": attempt.tag, "sha256": attempt.sha256}, handle)


def report_last_update(updater_dir: str) -> None:
    """Copy what the swap script wrote into the client log, once."""
    log_path = os.path.join(updater_dir, "update.log")
    try:
        with open(log_path, encoding="utf-8-sig") as handle:
            lines = [line.strip() for line in handle if line.strip()]
        os.replace(log_path, os.path.join(updater_dir, "update.previous.log"))
    except OSError:
        return
    for line in lines:
        logger.log(logging.ERROR if "failed" in line or "putting the old client back" in line or "Could not" in line else logging.INFO, "Updater: %s", line)


# --- network ---------------------------------------------------------------------------


def fetch_release(prereleases: bool) -> Optional[Release]:
    import requests

    headers = {"Accept": "application/vnd.github+json", "User-Agent": GITHUB_USER_AGENT}
    try:
        if prereleases:
            response = requests.get(GITHUB_RELEASES, params={"per_page": 20}, headers=headers, timeout=20)
            response.raise_for_status()
            return newest_release(response.json())
        response = requests.get(f"{GITHUB_RELEASES}/latest", headers=headers, timeout=20)
        if response.status_code == 404:
            return None  # no release is marked Latest yet
        response.raise_for_status()
        return parse_release(response.json())
    except (requests.RequestException, ValueError) as error:
        logger.warning("Could not check for updates: %s", error)
        return None


def download(release: Release, destination: str) -> str:
    """Download the release's client.exe. Returns its SHA-256, or "" when it could not be had intact."""
    import requests

    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        logger.info("Downloading %s (attempt %d/%d)...", release.tag, attempt, DOWNLOAD_ATTEMPTS)
        digest, size = hashlib.sha256(), 0
        try:
            with requests.get(release.url, stream=True, timeout=120, headers={"User-Agent": GITHUB_USER_AGENT}) as response:
                response.raise_for_status()
                with open(destination, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        handle.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
        except (OSError, requests.RequestException) as error:
            logger.warning("The download failed: %s", error)
            continue
        problem = check_download(release, size, digest.hexdigest())
        if not problem:
            return digest.hexdigest()
        logger.error("The downloaded client is not usable: %s", problem)
    try:
        os.remove(destination)
    except OSError:
        pass
    return ""


def _launch_swap(updater_dir: str, new_exe: str, current_exe: str) -> None:
    script_path = os.path.join(updater_dir, "update.ps1")
    with open(script_path, "w", encoding="utf-8-sig", newline="\r\n") as handle:
        handle.write(SWAP_SCRIPT.lstrip())
    env = os.environ.copy()
    # The new exe must unpack itself afresh, not reuse this one's unpacked files.
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script_path,
            "-exe",
            current_exe,
            "-new",
            new_exe,
            "-process_id",
            str(os.getpid()),
            "-log",
            os.path.join(updater_dir, "update.log"),
            "-settle_seconds",
            str(NEW_CLIENT_SETTLE_SECONDS),
        ],
        env=env,
    )


def maybe_update_client(current_version: str, *, prereleases: bool = False) -> bool:
    """
    Install a newer build when there is one.

    Returns True when the current process should exit so the swap script can replace it.
    """
    if not getattr(sys, "frozen", False):
        logger.debug("Skipping auto-update (not a packaged client)")
        return False
    try:
        updater_dir = _updater_dir()
        os.makedirs(updater_dir, exist_ok=True)
        report_last_update(updater_dir)

        release = fetch_release(prereleases)
        if release is None:
            return False
        current_exe = os.path.abspath(sys.executable)
        attempt_path = os.path.join(updater_dir, "last_update.json")
        hashes: dict[str, str] = {}

        def own_sha256() -> str:
            if "own" not in hashes:
                hashes["own"] = file_sha256(current_exe)
            return hashes["own"]

        update, why = decide(release, current_version=current_version, prereleases=prereleases, own_sha256=own_sha256, last=read_attempt(attempt_path))
        if not update:
            logger.log(logging.ERROR if "did not work" in why else logging.INFO, "Client update: %s", why)
            return False

        logger.info("Client update: %s", why)
        new_exe = os.path.join(updater_dir, EXE_NAME)
        new_sha256 = download(release, new_exe)
        if not new_sha256:
            return False
        write_attempt(attempt_path, Attempt(tag=release.tag, sha256=new_sha256))
        _launch_swap(updater_dir, new_exe, current_exe)
    except OSError as error:
        logger.error("The client update could not be done: %s", error)
        return False
    logger.info("Update downloaded and verified; restarting into %s...", release.tag)
    return True
