"""Walks the chosen Drive folders, reads tags over Range requests and fills the library."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable, Optional

from .auth import NotAuthorized
from .drive import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, Drive, DriveError, DriveFile, DriveSource, mime_for_extension
from .library import Library, Track
from .tags import AudioTags, BufferedRangeSource, FileNameInfo, TagReader

log = logging.getLogger(__name__)

PARALLEL = 6
MAX_ART_BYTES = 12 * 1024 * 1024


@dataclass
class ScanState:
    running: bool = False
    phase: str = ""
    done: int = 0
    total: int = 0
    error: Optional[str] = None
    last_result: Optional[str] = None


@dataclass
class _Node:
    id: str
    name: str
    parent_id: Optional[str]
    depth: int
    parent_name: Optional[str]


def describe(e: BaseException) -> str:
    if isinstance(e, NotAuthorized):
        return "Google Drive needs to be (re)connected"
    if isinstance(e, DriveError):
        return f"Drive error {e.code}"
    return str(e) or type(e).__name__


def pick_cover(images: list[DriveFile]) -> Optional[DriveFile]:
    def rank(f: DriveFile) -> int:
        n = f.name.rsplit(".", 1)[0].lower()
        if n == "cover":
            return 0
        if n == "folder":
            return 1
        if n == "front":
            return 2
        if n.startswith("cover"):
            return 3
        if "front" in n:
            return 4
        if n == "album" or n.startswith("albumart"):
            return 5
        if "cover" in n:
            return 6
        if "back" in n or "cd" in n or "inlay" in n:
            return 9
        return 7
    return min(images, key=rank) if images else None


def build_track(f: DriveFile, node: _Node, tags: AudioTags, cover_id: Optional[str], now: int) -> Track:
    fn = FileNameInfo.parse(f.name)
    title = tags.title or fn.title
    album = tags.album or (node.name if node.depth >= 1 else "Unknown Album")
    artist = (tags.artist or tags.album_artist or fn.artist
              or (node.parent_name if node.depth >= 2 else None) or "Unknown Artist")
    album_artist = tags.album_artist or artist
    if tags.album_artist:
        album_key = "a:" + album_artist.lower().strip() + "|" + album.lower().strip()
    else:
        album_key = "f:" + node.id + "|" + album.lower().strip()
    return Track(
        id=f.id, folder_id=node.id, file_name=f.name, mime_type=mime_for_extension(f.extension, f.mime_type),
        size=f.size, modified_time=f.modified_time, title=title, artist=artist, album=album,
        album_artist=album_artist, genre=tags.genre or "", year=tags.year or 0,
        track_no=tags.track or fn.track or 0, disc_no=tags.disc or fn.disc or 1, duration_ms=tags.duration_ms,
        format=tags.format or f.extension.upper(), sample_rate=tags.sample_rate,
        bits_per_sample=tags.bits_per_sample, bitrate_kbps=tags.bitrate_kbps,
        has_embedded_art=tags.picture is not None, art=f"drive:{cover_id}" if cover_id else None,
        album_key=album_key, added_at=now,
    )


class Scanner:
    def __init__(self, drive: Drive, library: Library, settings, art_store):
        self.drive = drive
        self.lib = library
        self.settings = settings
        self.art = art_store
        self.state = ScanState()
        self.listeners: list[Callable[[ScanState], None]] = []
        self._thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _set(self, **kw):
        self.state = replace(self.state, **kw)
        for cb in list(self.listeners):
            try:
                cb(self.state)
            except Exception:
                log.exception("scan listener")

    def start(self, full: bool = False):
        if self.running:
            return
        self._cancel.clear()

        def run():
            try:
                self._scan(full)
            except _Cancelled:
                self._set(running=False, phase="Cancelled")
            except Exception as e:
                log.exception("scan failed")
                self._set(running=False, error=describe(e))
        self._thread = threading.Thread(target=run, name="scan", daemon=True)
        self._thread.start()

    def cancel(self):
        self._cancel.set()

    def _check(self):
        if self._cancel.is_set():
            raise _Cancelled()

    def _scan(self, full: bool):
        roots = self.settings["roots"] or []
        self.state = ScanState()
        self._set(running=True, phase="Reading folders…")
        if not roots:
            self._set(running=False, last_result="No music folders selected")
            return
        if not self.settings["account"]:
            try:
                self.settings.set("account", self.drive.about())
            except Exception:
                pass

        # 1) Walk the folder tree.
        nodes: dict[str, _Node] = {}
        audio: list[tuple[DriveFile, _Node]] = []
        covers: dict[str, str] = {}
        walk_errors = 0
        queue = deque(_Node(r["id"], r["name"], None, 0, None) for r in roots)
        while queue:
            self._check()
            n = queue.popleft()
            if n.id in nodes:
                continue
            nodes[n.id] = n
            try:
                children = self.drive.list_children(n.id)
            except NotAuthorized:
                raise
            except Exception as e:
                log.warning("list failed for %s: %s", n.name, e)
                walk_errors += 1
                continue
            images = []
            for c in children:
                if c.is_folder:
                    queue.append(_Node(c.id, c.name, n.id, n.depth + 1, n.name))
                elif c.extension in AUDIO_EXTENSIONS:
                    audio.append((c, n))
                elif c.extension in IMAGE_EXTENSIONS or c.mime_type.startswith("image/"):
                    images.append(c)
            cover = pick_cover(images)
            if cover:
                covers[n.id] = cover.id
            self._set(phase=f"Reading folders… {len(nodes)} folders, {len(audio)} songs")

        # 2) What needs (re)reading.
        known = self.lib.scan_info()
        seen = {f.id for f, _ in audio}
        todo = [(f, n) for f, n in audio if full or known.get(f.id) != f.modified_time]
        self._set(phase="Reading tags…", done=0, total=len(todo))

        legacy = self.settings["legacy_charset"] or "auto"
        pictures: dict[str, tuple[DriveFile, object]] = {}
        buf: list[Track] = []
        lock = threading.Lock()
        now = int(time.time() * 1000)
        counter = [0]

        def flush(force=False):
            with lock:
                if not force and len(buf) < 40:
                    return
                batch = buf[:]
                buf.clear()
            self.lib.upsert_tracks(batch)

        def work(item):
            f, node = item
            if self._cancel.is_set():
                return
            try:
                tags = TagReader(legacy).read(BufferedRangeSource(DriveSource(self.drive, f)), f.extension)
            except NotAuthorized:
                raise
            except Exception as e:
                log.info("tags failed for %s: %s", f.name, e)
                tags = AudioTags(format=f.extension.upper())
            t = build_track(f, node, tags, covers.get(node.id), now)
            with lock:
                if tags.picture:
                    pictures[f.id] = (f, tags.picture)
                buf.append(t)
                counter[0] += 1
                done = counter[0]
            if done % 5 == 0 or done == len(todo):
                self._set(done=done)
            flush()

        with ThreadPoolExecutor(PARALLEL, thread_name_prefix="tags") as pool:
            for fut in [pool.submit(work, it) for it in todo]:
                fut.result()
        flush(True)
        self._check()

        # 3) Folder covers win over embedded art; refresh them for unchanged tracks too.
        self._set(phase="Album art…")
        for folder_id, image_id in covers.items():
            self.lib.set_folder_art(folder_id, f"drive:{image_id}")

        # 4) Extract embedded art once per album that has nothing else.
        for t in self.lib.albums_needing_embedded_art():
            self._check()
            try:
                got = pictures.get(t.id)
                if got is None:
                    df = DriveFile(t.id, t.file_name, t.mime_type, t.size, t.modified_time)
                    tg = TagReader(legacy).read(BufferedRangeSource(DriveSource(self.drive, df)), df.extension)
                    if not tg.picture:
                        continue
                    got = (df, tg.picture)
                f, ref = got
                if ref.length <= 0 or ref.length > MAX_ART_BYTES:
                    continue
                data = TagReader(legacy).read_picture(DriveSource(self.drive, f), ref)
                art = self.art.save_embedded(t.album_key, data)
                if art:
                    self.lib.set_album_art_if_missing(t.album_key, art)
            except NotAuthorized:
                raise
            except Exception as e:
                log.info("art failed for %s: %s", t.file_name, e)

        # 5) Remove what disappeared — only when the whole tree was readable.
        removed = 0
        folder_rows = [(n.id, n.name, n.parent_id, covers.get(n.id)) for n in nodes.values()]
        if walk_errors == 0:
            gone = [i for i in known if i not in seen]
            self.lib.delete_tracks(gone)
            removed = len(gone)
            self.lib.replace_folders(folder_rows)
        else:
            self.lib.upsert_folders(folder_rows)
        self.lib.mark_compilations()

        self.settings.set("last_scan", int(time.time()))
        summary = f"{len(audio)} songs"
        if todo:
            summary += f", {len(todo)} read"
        if removed:
            summary += f", {removed} removed"
        if walk_errors:
            summary += f" — {walk_errors} folders could not be read"
        self.state = ScanState()
        self._set(running=False, last_result=summary)


class _Cancelled(Exception):
    pass
