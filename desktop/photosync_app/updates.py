"""Updating the app from its GitHub releases (tags desktop-vX.Y.Z, built by
.github/workflows/build-desktop.yml).

The window checks for a newer release when it opens and every few hours after. Pressing Update
downloads the new build, checks it against the SHA-256 GitHub lists for it, installs it and
restarts the app:
  - Linux (AppImage): the new AppImage replaces the running one's file, then is started.
  - Windows: the new installer runs silently (it upgrades in place and starts the app again,
    see packaging/windows.iss) once this copy has quit.
Run from source, the app can't replace itself: it only says an update exists.
"""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
from typing import NamedTuple

import httpx

from . import __version__

REPO = "RileyFrancis/photo-sync"
TAG_PREFIX = "desktop-v"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
TIMEOUT = httpx.Timeout(20.0, read=60.0)
HEADERS = {"User-Agent": f"PhotoSync-desktop/{__version__}", "Accept": "application/vnd.github+json"}


class UpdateError(Exception):
    pass


class Update(NamedTuple):
    version: str
    page: str            # the release's web page
    asset: str | None    # file to download for this computer; None if this copy can't self-update
    url: str | None
    size: int | None
    sha256: str | None


def parse_version(text):
    """(1, 0, 3) from "1.0.3"; None if it isn't plain numbers."""
    return tuple(int(x) for x in text.split(".")) if re.fullmatch(r"\d+(\.\d+)*", text or "") else None


def install_kind():
    """How this copy can be updated: "appimage", "windows", or None (run from source etc.)."""
    if not getattr(sys, "frozen", False):
        return None
    if sys.platform.startswith("linux") and os.environ.get("APPIMAGE"):
        return "appimage"
    if sys.platform == "win32":
        return "windows"
    return None


ASSETS = {"appimage": "PhotoSync-x86_64.AppImage", "windows": "PhotoSync-Setup.exe"}


def check(current=__version__, kind=None):
    """The newest release if it's newer than `current`, else None. Raises httpx errors."""
    kind = install_kind() if kind is None else kind
    with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as http:
        r = http.get(f"https://api.github.com/repos/{REPO}/releases", params={"per_page": 30})
        r.raise_for_status()
        releases = r.json()
    best = None
    for rel in releases:
        version = parse_version(rel.get("tag_name", "").removeprefix(TAG_PREFIX))
        if (not rel.get("tag_name", "").startswith(TAG_PREFIX) or rel.get("draft") or rel.get("prerelease")
                or not version):
            continue
        if best is None or version > best[0]:
            best = (version, rel)
    if not best or best[0] <= (parse_version(current) or ()):
        return None
    version, rel = best
    wanted = ASSETS.get(kind)
    asset = next((a for a in rel.get("assets", []) if a.get("name") == wanted), None) if wanted else None
    digest = (asset or {}).get("digest") or ""
    return Update(
        version=".".join(map(str, version)), page=rel.get("html_url") or RELEASES_PAGE,
        asset=wanted if asset else None,
        url=asset.get("browser_download_url") if asset else None,
        size=asset.get("size") if asset else None,
        sha256=digest.removeprefix("sha256:") if digest.startswith("sha256:") else None)


def download(update, dest, on_progress=None, cancel=None):
    """Download the update's file to `dest`, checking its size and SHA-256. Raises UpdateError."""
    if not (update.url and update.sha256):
        raise UpdateError("This release can't be installed automatically. Download it from the releases page.")
    h = hashlib.sha256()
    done = 0
    try:
        with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as http, \
                http.stream("GET", update.url) as r, open(dest, "wb") as f:
            r.raise_for_status()
            for block in r.iter_bytes(1 << 20):
                if cancel and cancel.is_set():
                    raise UpdateError("Update cancelled.")
                f.write(block)
                h.update(block)
                done += len(block)
                if on_progress:
                    on_progress(done, update.size)
    except httpx.HTTPError as e:
        raise UpdateError(f"Couldn't download the update ({type(e).__name__}). Check the internet connection.") from e
    if update.size is not None and done != update.size:
        raise UpdateError("The update didn't download completely. Try again.")
    if h.hexdigest() != update.sha256.lower():
        raise UpdateError("The downloaded update doesn't match the release's checksum, so it wasn't installed.")


def install_appimage(update, on_progress=None, cancel=None):
    """Replace the running AppImage's file with the new one. Returns the AppImage's path."""
    target = os.environ["APPIMAGE"]
    folder = os.path.dirname(target)
    for name in os.listdir(folder):  # left behind by an update cut short when the app was closed
        if name.startswith(".PhotoSync-update-"):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    fd, tmp = tempfile.mkstemp(prefix=".PhotoSync-update-", suffix=".AppImage", dir=folder)
    os.close(fd)
    try:
        download(update, tmp, on_progress, cancel)
        os.chmod(tmp, 0o755)
        # A rename swaps the file in one step. The running copy keeps working: it already has the
        # old file open, and Linux keeps that until it exits.
        os.replace(tmp, target)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return target


def restart_appimage(path):
    """Start the AppImage at `path` as a fresh process (the caller then quits)."""
    env = dict(os.environ)
    for name in ("APPIMAGE", "APPDIR", "ARGV0", "OWD"):  # set by the running AppImage for itself
        env.pop(name, None)
    # PyInstaller points LD_LIBRARY_PATH at its own bundled libraries; give the new copy the original.
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    else:
        env.pop("LD_LIBRARY_PATH", None)
    subprocess.Popen([path], env=env, start_new_session=True, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def download_windows_installer(update, on_progress=None, cancel=None):
    """Download the new installer to a temporary folder. Returns its path."""
    folder = tempfile.mkdtemp(prefix="PhotoSync-update-")
    path = os.path.join(folder, update.asset)
    download(update, path, on_progress, cancel)
    return path


def run_windows_installer(path):
    """Start the installer silently. It waits for this copy to quit (Inno Setup closes it if
    needed), upgrades in place and starts the new version."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([path, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOCANCEL"],
                     creationflags=flags, close_fds=True)
