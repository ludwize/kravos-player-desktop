"""Album art: Drive cover images and extracted embedded pictures, scaled and kept on disk."""
from __future__ import annotations

import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

import requests

from .config import ART_DIR, RADIO_ART_DIR, USER_AGENT

log = logging.getLogger(__name__)
ART_SIZE = 640


def sha1(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()


def save_scaled(data: bytes, out: Path, size: int = ART_SIZE) -> Optional[Path]:
    """Decode, scale down to `size` and save as JPEG. Returns None when the bytes are not an image."""
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf, GLib

    try:
        loader = GdkPixbuf.PixbufLoader()
        loader.write(data)
        loader.close()
        pb = loader.get_pixbuf()
    except GLib.Error:
        return None
    if pb is None:
        return None
    w, h = pb.get_width(), pb.get_height()
    scale = size / max(w, h)
    if scale < 1:
        pb = pb.scale_simple(max(1, int(w * scale)), max(1, int(h * scale)), GdkPixbuf.InterpType.BILINEAR)
    if pb.get_has_alpha():
        flat = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, pb.get_width(), pb.get_height())
        flat.fill(0x202020ff)
        pb.composite(flat, 0, 0, pb.get_width(), pb.get_height(), 0, 0, 1, 1, GdkPixbuf.InterpType.NEAREST, 255)
        pb = flat
    tmp = out.with_suffix(".tmp")
    pb.savev(str(tmp), "jpeg", ["quality"], ["88"])
    tmp.replace(out)
    return out


class ArtStore:
    """Turns an art reference into a local file.

    References: "drive:<fileId>" (cover.jpg/folder.jpg on Drive), "file:<path>" (extracted embedded art),
    or an http(s) URL (radio station icon).
    """

    def __init__(self, drive):
        self.drive = drive
        self._pool = ThreadPoolExecutor(4, thread_name_prefix="art")
        self._lock = threading.Lock()
        self._pending: dict[str, list[Callable]] = {}
        self._failed: set[str] = set()

    def local_path(self, ref: Optional[str]) -> Optional[Path]:
        """The file if it is already on disk (never blocks on the network)."""
        if not ref:
            return None
        if ref.startswith("file:"):
            p = Path(ref[5:])
            return p if p.exists() else None
        p = self._target(ref)
        return p if p.exists() else None

    def _target(self, ref: str) -> Path:
        if ref.startswith("drive:"):
            return ART_DIR / f"d_{ref[6:]}.jpg"
        return RADIO_ART_DIR / f"{sha1(ref)}.jpg"

    def fetch(self, ref: Optional[str], callback: Callable[[Optional[Path]], None]):
        """Calls `callback(path)` from a worker thread once the file is available (or None)."""
        if not ref:
            callback(None)
            return
        p = self.local_path(ref)
        if p or ref.startswith("file:") or ref in self._failed:
            callback(p)
            return
        with self._lock:
            if ref in self._pending:
                self._pending[ref].append(callback)
                return
            self._pending[ref] = [callback]
        self._pool.submit(self._load, ref)

    def resolve_blocking(self, ref: Optional[str]) -> Optional[Path]:
        if not ref:
            return None
        p = self.local_path(ref)
        if p or ref.startswith("file:"):
            return p
        try:
            return self._download(ref)
        except Exception:
            return None

    def _download(self, ref: str) -> Optional[Path]:
        if ref.startswith("drive:"):
            data = self.drive.download(ref[6:])
        else:
            r = requests.get(ref, timeout=10, headers={"User-Agent": USER_AGENT})
            r.raise_for_status()
            if len(r.content) > 4 * 1024 * 1024:
                return None
            data = r.content
        return save_scaled(data, self._target(ref), ART_SIZE if ref.startswith("drive:") else 192)

    def _load(self, ref: str):
        path = None
        try:
            path = self._download(ref)
        except Exception as e:
            log.info("art %s failed: %s", ref, e)
        if path is None:
            self._failed.add(ref)
        with self._lock:
            cbs = self._pending.pop(ref, [])
        for cb in cbs:
            try:
                cb(path)
            except Exception:
                log.exception("art callback")

    def save_embedded(self, album_key: str, data: bytes) -> Optional[str]:
        out = save_scaled(data, ART_DIR / f"e_{sha1(album_key)}.jpg")
        return f"file:{out}" if out else None
