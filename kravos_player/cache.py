"""Stream cache (LRU, size-limited) and offline downloads (never evicted)."""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path
from queue import Queue
from typing import Callable, Optional

from .auth import NotAuthorized
from .config import OFFLINE_DIR, STREAM_DIR
from .drive import Drive

log = logging.getLogger(__name__)

CHUNK = 128 * 1024


def dir_bytes(d: Path) -> int:
    total = 0
    for p in d.iterdir():
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


class Fetch:
    """Downloads one whole Drive file into the stream cache while readers follow along."""

    def __init__(self, cache: "StreamCache", file_id: str, size: int):
        self.cache = cache
        self.id = file_id
        self.size = size
        self.part = STREAM_DIR / f"{file_id}.part"
        self.final = STREAM_DIR / file_id
        self.available = 0
        self.done = False
        self.failed = False
        self.cancelled = False
        self.cond = threading.Condition()
        self.last_access = time.monotonic()
        self.readers = 0
        self._out = open(self.part, "wb")  # exists before any reader tries to open it
        self.thread = threading.Thread(target=self._run, name=f"fetch-{file_id[:8]}", daemon=True)
        self.thread.start()

    def touch(self):
        self.last_access = time.monotonic()

    def cancel(self):
        self.cancelled = True

    def _run(self):
        try:
            with self._out as out:
                for chunk in self.cache.drive.iter_download(self.id):
                    if self.cancelled:
                        raise _Stop()
                    out.write(chunk)
                    out.flush()
                    with self.cond:
                        self.available += len(chunk)
                        self.cond.notify_all()
            if self.size and self.available != self.size:
                raise IOError(f"short download {self.available}/{self.size}")
            os.replace(self.part, self.final)
            with self.cond:
                self.done = True
                self.cond.notify_all()
            self.cache.evict()
        except Exception as e:
            if not isinstance(e, _Stop):
                log.info("fetch %s failed: %s", self.id, e)
            self._out.close()
            with self.cond:
                self.failed = True
                self.cond.notify_all()
            # Readers may still hold the file open; unlinking is safe on Linux.
            self.part.unlink(missing_ok=True)
        finally:
            self.cache._finished(self)

    def open_reader(self):
        try:
            return open(self.part, "rb")
        except FileNotFoundError:
            return open(self.final, "rb")

    def wait_for(self, pos: int, timeout: float = 30) -> bool:
        """Blocks until byte `pos` is on disk. False if the fetch failed/was cancelled or timed out."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while self.available <= pos and not self.done and not self.failed:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 1.0))
            return self.available > pos


class _Stop(Exception):
    pass


class StreamCache:
    MAX_FETCHES = 3

    def __init__(self, drive: Drive, settings):
        self.drive = drive
        self.settings = settings
        self._lock = threading.Lock()
        self._fetches: dict[str, Fetch] = {}
        for p in STREAM_DIR.glob("*.part"):
            p.unlink(missing_ok=True)

    def path(self, file_id: str) -> Optional[Path]:
        p = STREAM_DIR / file_id
        if p.exists():
            try:
                os.utime(p)
            except OSError:
                pass
            return p
        return None

    def fetch(self, file_id: str, size: int) -> Fetch:
        with self._lock:
            f = self._fetches.get(file_id)
            if f and not f.failed:
                f.touch()
                return f
            active = [x for x in self._fetches.values() if not x.done and not x.failed]
            if len(active) >= self.MAX_FETCHES:
                idle = sorted((x for x in active if x.readers == 0), key=lambda x: x.last_access)
                for x in idle[:len(active) - self.MAX_FETCHES + 1]:
                    x.cancel()
            f = Fetch(self, file_id, size)
            self._fetches[file_id] = f
            return f

    def prefetch(self, file_id: str, size: int):
        if not self.path(file_id):
            self.fetch(file_id, size)

    def _finished(self, f: Fetch):
        with self._lock:
            if self._fetches.get(f.id) is f and (f.failed or f.done):
                self._fetches.pop(f.id, None)

    def limit_bytes(self) -> int:
        return int(self.settings["stream_cache_mb"] or 2048) * 1024 * 1024

    def usage(self) -> int:
        return dir_bytes(STREAM_DIR)

    def evict(self):
        limit = self.limit_bytes()
        files = []
        for p in STREAM_DIR.iterdir():
            if p.suffix == ".part":
                continue
            try:
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
        total = sum(s for _, s, _ in files)
        for _, size, p in sorted(files):
            if total <= limit:
                break
            if p.name in self._fetches:
                continue
            p.unlink(missing_ok=True)
            total -= size

    def clear(self):
        with self._lock:
            for f in self._fetches.values():
                f.cancel()
        for p in STREAM_DIR.iterdir():
            if p.suffix != ".part":
                p.unlink(missing_ok=True)


class Downloads:
    """Offline copies of tracks: queued, two at a time, kept until removed."""

    WORKERS = 2

    def __init__(self, drive: Drive, library, stream_cache: StreamCache):
        self.drive = drive
        self.lib = library
        self.stream = stream_cache
        self.states: dict[str, str] = library.download_states()
        self.progress: dict[str, float] = {}
        self.listeners: list[Callable[[str], None]] = []
        self._q: Queue = Queue()
        self._cancelled: set[str] = set()
        # Anything interrupted last time starts again.
        for tid, st in list(self.states.items()):
            if st in ("queued", "downloading"):
                self._q.put(tid)
                self.states[tid] = "queued"
        for i in range(self.WORKERS):
            threading.Thread(target=self._worker, name=f"dl-{i}", daemon=True).start()

    def _emit(self, tid: str):
        for cb in list(self.listeners):
            try:
                cb(tid)
            except Exception:
                log.exception("download listener")

    def path(self, tid: str) -> Optional[Path]:
        if self.states.get(tid) != "done":
            return None
        p = self.lib.downloaded_path(tid)
        return Path(p) if p and os.path.exists(p) else None

    def is_downloaded(self, tid: str) -> bool:
        return self.states.get(tid) == "done"

    def add(self, tracks):
        now = int(time.time() * 1000)
        for t in tracks:
            if self.states.get(t.id) in ("done", "queued", "downloading"):
                continue
            self._cancelled.discard(t.id)
            self.states[t.id] = "queued"
            self.lib.set_download(t.id, "queued", now=now)
            self._q.put(t.id)
            self._emit(t.id)

    def remove(self, ids):
        for tid in ids:
            self._cancelled.add(tid)
            p = self.lib.downloaded_path(tid)
            for f in (p, ):
                if f:
                    Path(f).unlink(missing_ok=True)
            for part in OFFLINE_DIR.glob(f"{tid}.*"):
                part.unlink(missing_ok=True)
            self.lib.remove_download(tid)
            self.states.pop(tid, None)
            self.progress.pop(tid, None)
            self._emit(tid)

    def remove_all(self):
        self.remove(list(self.states.keys()))

    def retry_failed(self):
        failed = [tid for tid, s in self.states.items() if s == "failed"]
        tracks = self.lib.tracks_by_ids(failed)
        for t in tracks:
            self.states.pop(t.id, None)
        self.add(tracks)

    def usage(self) -> int:
        return dir_bytes(OFFLINE_DIR)

    def _worker(self):
        while True:
            tid = self._q.get()
            if tid in self._cancelled or self.states.get(tid) != "queued":
                continue
            t = self.lib.track(tid)
            if t is None:
                self.remove([tid])
                continue
            ext = t.extension or "bin"
            final = OFFLINE_DIR / f"{tid}.{ext}"
            part = OFFLINE_DIR / f"{tid}.{ext}.part"
            self.states[tid] = "downloading"
            self.lib.set_download(tid, "downloading")
            self._emit(tid)
            try:
                cached = self.stream.path(tid)
                if cached:
                    shutil.copyfile(cached, part)
                else:
                    got = 0
                    last = 0.0
                    with open(part, "wb") as out:
                        for chunk in self.drive.iter_download(tid):
                            if tid in self._cancelled:
                                raise _Stop()
                            out.write(chunk)
                            got += len(chunk)
                            if t.size and time.monotonic() - last > 0.4:
                                last = time.monotonic()
                                self.progress[tid] = got / t.size
                                self._emit(tid)
                if tid in self._cancelled:
                    raise _Stop()
                os.replace(part, final)
                self.states[tid] = "done"
                self.progress.pop(tid, None)
                self.lib.set_download(tid, "done", str(final), final.stat().st_size)
            except _Stop:
                part.unlink(missing_ok=True)
                continue
            except NotAuthorized as e:
                part.unlink(missing_ok=True)
                self.states[tid] = "failed"
                self.lib.set_download(tid, "failed", error=str(e))
            except Exception as e:
                log.warning("download %s failed: %s", t.file_name, e)
                part.unlink(missing_ok=True)
                self.states[tid] = "failed"
                self.lib.set_download(tid, "failed", error=str(e)[:300])
            self._emit(tid)
