"""Paths (XDG) and persistent settings."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

APP_ID = "net.kravos.Dzuboks"
APP_NAME = "Džuboks"
DIR_NAME = "kravos-player"
USER_AGENT = "KravosPlayer/1.0 (Linux desktop)"


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or os.path.expanduser(default))


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", "~/.config") / DIR_NAME
DATA_DIR = _xdg("XDG_DATA_HOME", "~/.local/share") / DIR_NAME
CACHE_DIR = _xdg("XDG_CACHE_HOME", "~/.cache") / DIR_NAME

SETTINGS_FILE = CONFIG_DIR / "settings.json"
DB_FILE = DATA_DIR / "library.db"
OFFLINE_DIR = DATA_DIR / "offline"
ART_DIR = DATA_DIR / "art"
STREAM_DIR = CACHE_DIR / "stream"
RADIO_ART_DIR = CACHE_DIR / "radio-icons"

for _d in (CONFIG_DIR, DATA_DIR, CACHE_DIR, OFFLINE_DIR, ART_DIR, STREAM_DIR, RADIO_ART_DIR):
    _d.mkdir(parents=True, exist_ok=True)
try:
    os.chmod(CONFIG_DIR, 0o700)
except OSError:
    pass

DEFAULTS = {
    "client_id": "",
    "client_secret": "",
    "account": None,
    "roots": [],                 # [{"id": ..., "name": ...}]
    "legacy_charset": "auto",    # auto | windows-1250 | latin-1
    "stream_cache_mb": 2048,
    "last_scan": 0,
    "volume": 1.0,
    "shuffle": False,
    "repeat": "off",             # off | all | one
    "queue": [],
    "queue_index": 0,
    "queue_position_ms": 0,
    "radio_favorites": [],
    "radio_good_only": True,
    "radio_country": "RS",
    "window": {"width": 1100, "height": 760, "maximized": False},
}


class Settings:
    """Small JSON settings store. Writes are atomic and the file is private (it holds the OAuth client)."""

    def __init__(self, path: Path = SETTINGS_FILE):
        self.path = path
        self._lock = threading.RLock()
        self._data = dict(DEFAULTS)
        try:
            with open(path, encoding="utf-8") as f:
                self._data.update(json.load(f))
        except (OSError, ValueError):
            pass

    def get(self, key, default=None):
        with self._lock:
            v = self._data.get(key, DEFAULTS.get(key, default))
            return v if v is not None or key in self._data else default

    def __getitem__(self, key):
        return self.get(key)

    def set(self, key, value, save=True):
        with self._lock:
            self._data[key] = value
            if save:
                self.save()

    def update(self, **kw):
        with self._lock:
            self._data.update(kw)
            self.save()

    def save(self):
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
