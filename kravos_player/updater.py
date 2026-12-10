"""In-app updates: newest GitHub release → download the RPM → check SHA-256 → `pkexec dnf install`.

pkexec shows Fedora's normal password prompt (polkit); nothing runs as root without it.
Only the installed app updates itself; a source checkout just gets a link.
"""
from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import requests

from . import __version__
from .config import CACHE_DIR, USER_AGENT

log = logging.getLogger(__name__)

REPO = "ludwize/kravos-player-desktop"
INSTALL_DIR = "/usr/share/dzuboks"
UPDATE_DIR = CACHE_DIR / "updates"


@dataclass
class Release:
    version: str
    url: str
    name: str
    size: int
    sha256: Optional[str]
    page: str


def newer(a: str, b: str) -> bool:
    def parts(v):
        return [int(x) if x.isdigit() else 0 for x in v.strip().lstrip("v").split(".")]
    try:
        return parts(a) > parts(b)
    except ValueError:
        return False


def installed_from_rpm() -> bool:
    return os.path.realpath(__file__).startswith(INSTALL_DIR + "/")


def latest() -> Optional[Release]:
    r = requests.get(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=10,
                     headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    if r.status_code != 200:
        return None
    d = r.json()
    rpm = next((a for a in d.get("assets", []) if a.get("name", "").endswith(".noarch.rpm")), None)
    if rpm is None:
        return None
    digest = rpm.get("digest") or ""
    return Release(version=d.get("tag_name", "").lstrip("v"), url=rpm["browser_download_url"], name=rpm["name"],
                   size=int(rpm.get("size") or 0),
                   sha256=digest.split(":", 1)[1] if digest.startswith("sha256:") else None,
                   page=d.get("html_url") or f"https://github.com/{REPO}/releases/latest")


def available() -> Optional[Release]:
    rel = latest()
    return rel if rel and newer(rel.version, __version__) else None


def download(rel: Release, progress: Callable[[float], None] = lambda f: None) -> Path:
    """Downloads and verifies the RPM. Raises on a size or checksum mismatch."""
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    for old in UPDATE_DIR.glob("*.rpm"):
        old.unlink(missing_ok=True)
    if "/" in rel.name or not rel.name.endswith(".rpm"):
        raise IOError("Unexpected file name in the release")
    out = UPDATE_DIR / rel.name
    part = out.with_suffix(".part")
    h = hashlib.sha256()
    got = 0
    with requests.get(rel.url, stream=True, timeout=(10, 60), headers={"User-Agent": USER_AGENT}) as r:
        r.raise_for_status()
        with open(part, "wb") as f:
            for chunk in r.iter_content(64 * 1024):
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if rel.size:
                    progress(got / rel.size)
    if rel.size and got != rel.size:
        part.unlink(missing_ok=True)
        raise IOError(f"Download incomplete ({got} of {rel.size} bytes)")
    if rel.sha256 and h.hexdigest() != rel.sha256:
        part.unlink(missing_ok=True)
        raise IOError("Checksum mismatch — the update was not installed")
    os.replace(part, out)
    return out


def install(path: Path, done: Callable[[bool, str], None]):
    """Runs `pkexec dnf install -y <rpm>` without blocking the UI; `done(ok, message)` on the UI thread."""
    from gi.repository import Gio, GLib

    try:
        proc = Gio.Subprocess.new(["pkexec", "dnf", "install", "-y", str(path)],
                                  Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
    except GLib.Error as e:
        done(False, f"Couldn't start pkexec: {e.message}")
        return

    def finished(p, res):
        try:
            _ok, out, _err = p.communicate_utf8_finish(res)
        except GLib.Error as e:
            done(False, e.message)
            return
        code = p.get_exit_status()
        if code == 0:
            path.unlink(missing_ok=True)
            done(True, "")
        elif code in (126, 127):
            done(False, "Update cancelled")
        else:
            tail = (out or "").strip().splitlines()[-3:]
            log.warning("dnf failed (%s): %s", code, out)
            done(False, "dnf: " + (" ".join(tail) or f"exit code {code}"))
    proc.communicate_utf8_async(None, None, finished)
