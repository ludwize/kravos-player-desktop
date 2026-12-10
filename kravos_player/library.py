"""SQLite music library (same model as the Android app's Room database)."""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Iterable, Optional

from .config import DB_FILE

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,
    folder_id TEXT NOT NULL,
    file_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    modified_time TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    album_artist TEXT NOT NULL,
    genre TEXT NOT NULL DEFAULT '',
    year INTEGER NOT NULL DEFAULT 0,
    track_no INTEGER NOT NULL DEFAULT 0,
    disc_no INTEGER NOT NULL DEFAULT 1,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    format TEXT NOT NULL DEFAULT '',
    sample_rate INTEGER NOT NULL DEFAULT 0,
    bits_per_sample INTEGER NOT NULL DEFAULT 0,
    bitrate_kbps INTEGER NOT NULL DEFAULT 0,
    has_embedded_art INTEGER NOT NULL DEFAULT 0,
    art TEXT,
    album_key TEXT NOT NULL,
    added_at INTEGER NOT NULL,
    play_count INTEGER NOT NULL DEFAULT 0,
    last_played_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS i_tracks_album ON tracks(album_key);
CREATE INDEX IF NOT EXISTS i_tracks_aa ON tracks(album_artist);
CREATE INDEX IF NOT EXISTS i_tracks_folder ON tracks(folder_id);
CREATE TABLE IF NOT EXISTS folders (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id TEXT,
    cover_image_id TEXT
);
CREATE INDEX IF NOT EXISTS i_folders_parent ON folders(parent_id);
CREATE TABLE IF NOT EXISTS downloads (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,          -- queued | downloading | done | failed
    path TEXT,
    bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    added_at INTEGER NOT NULL
);
"""


@dataclass
class Track:
    id: str
    folder_id: str
    file_name: str
    mime_type: str
    size: int
    modified_time: str
    title: str
    artist: str
    album: str
    album_artist: str
    genre: str = ""
    year: int = 0
    track_no: int = 0
    disc_no: int = 1
    duration_ms: int = 0
    format: str = ""
    sample_rate: int = 0
    bits_per_sample: int = 0
    bitrate_kbps: int = 0
    has_embedded_art: bool = False
    art: Optional[str] = None
    album_key: str = ""
    added_at: int = 0
    play_count: int = 0
    last_played_at: int = 0

    @property
    def extension(self) -> str:
        return self.file_name.rsplit(".", 1)[-1].lower() if "." in self.file_name else ""

    def quality(self) -> str:
        parts = [self.format]
        if self.bits_per_sample and self.sample_rate:
            parts.append(f"{self.bits_per_sample}/{self.sample_rate / 1000:g} kHz")
        elif self.sample_rate:
            parts.append(f"{self.sample_rate / 1000:g} kHz")
        if self.bitrate_kbps:
            parts.append(f"{self.bitrate_kbps} kbps")
        return " · ".join(p for p in parts if p)


TRACK_COLS = [f.name for f in fields(Track)]


@dataclass
class Album:
    key: str
    title: str
    artist: str
    year: int
    track_count: int
    art: Optional[str]


@dataclass
class Artist:
    name: str
    album_count: int
    track_count: int
    art: Optional[str]


@dataclass
class Folder:
    id: str
    name: str
    parent_id: Optional[str]
    track_count: int = 0


def _track(row) -> Track:
    t = Track(*row)
    t.has_embedded_art = bool(t.has_embedded_art)
    return t


TRACK_ORDER = "disc_no, track_no, file_name COLLATE NOCASE"


class Library:
    def __init__(self, path: Path = DB_FILE):
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.RLock()
        self.version = 0  # bumped on every library change, the UI reloads when it moves

    def _q(self, sql: str, args: Iterable = ()) -> list:
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    def _x(self, sql: str, args: Iterable = ()):
        with self._lock:
            self._db.execute(sql, tuple(args))

    def transaction(self):
        lib = self

        class Tx:
            def __enter__(self):
                lib._lock.acquire()
                lib._db.execute("BEGIN")

            def __exit__(self, et, ev, tb):
                try:
                    lib._db.execute("ROLLBACK" if et else "COMMIT")
                finally:
                    lib._lock.release()
        return Tx()

    # ---- tracks -----------------------------------------------------------

    def track(self, tid: str) -> Optional[Track]:
        rows = self._q(f"SELECT {','.join(TRACK_COLS)} FROM tracks WHERE id=?", (tid,))
        return _track(rows[0]) if rows else None

    def tracks_by_ids(self, ids: list[str]) -> list[Track]:
        out: dict[str, Track] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows = self._q(f"SELECT {','.join(TRACK_COLS)} FROM tracks WHERE id IN ({','.join('?' * len(chunk))})",
                           chunk)
            for r in rows:
                t = _track(r)
                out[t.id] = t
        return [out[i] for i in ids if i in out]

    def songs(self) -> list[Track]:
        return [_track(r) for r in self._q(
            f"SELECT {','.join(TRACK_COLS)} FROM tracks ORDER BY title COLLATE NOCASE")]

    def track_count(self) -> int:
        return self._q("SELECT COUNT(*) FROM tracks")[0][0]

    def scan_info(self) -> dict[str, str]:
        return dict(self._q("SELECT id, modified_time FROM tracks"))

    def upsert_tracks(self, tracks: list[Track]):
        if not tracks:
            return
        ids = [t.id for t in tracks]
        prev = {r[0]: r[1:] for r in self._q(
            f"SELECT id, added_at, play_count, last_played_at, art FROM tracks WHERE id IN ({','.join('?' * len(ids))})",
            ids)}
        rows = []
        for t in tracks:
            p = prev.get(t.id)
            if p:
                t.added_at, t.play_count, t.last_played_at = p[0], p[1], p[2]
                t.art = t.art or p[3]
            rows.append(tuple(getattr(t, c) for c in TRACK_COLS))
        with self.transaction():
            self._db.executemany(
                f"INSERT OR REPLACE INTO tracks ({','.join(TRACK_COLS)}) VALUES ({','.join('?' * len(TRACK_COLS))})",
                rows)
        self.version += 1

    def delete_tracks(self, ids: list[str]):
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            self._x(f"DELETE FROM tracks WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        self.version += 1

    def set_folder_art(self, folder_id: str, art: str):
        self._x("UPDATE tracks SET art=? WHERE folder_id=?", (art, folder_id))

    def set_album_art_if_missing(self, album_key: str, art: str):
        self._x("UPDATE tracks SET art=? WHERE album_key=? AND art IS NULL", (art, album_key))

    def albums_needing_embedded_art(self) -> list[Track]:
        return [_track(r) for r in self._q(
            f"SELECT {','.join(TRACK_COLS)} FROM tracks WHERE art IS NULL AND has_embedded_art=1 GROUP BY album_key")]

    def mark_compilations(self):
        self._x("UPDATE tracks SET album_artist='Various Artists' WHERE album_key IN "
                "(SELECT album_key FROM tracks WHERE album_key LIKE 'f:%' GROUP BY album_key "
                "HAVING COUNT(DISTINCT artist) > 1)")
        self.version += 1

    def mark_played(self, tid: str, now: int):
        self._x("UPDATE tracks SET play_count=play_count+1, last_played_at=? WHERE id=?", (now, tid))

    # ---- browse -------------------------------------------------------------

    def albums(self) -> list[Album]:
        return [Album(*r) for r in self._q(
            "SELECT album_key, album, album_artist, MAX(year), COUNT(*), MAX(art) FROM tracks "
            "GROUP BY album_key ORDER BY album_artist COLLATE NOCASE, MAX(year), album COLLATE NOCASE")]

    def recent_albums(self, limit: int = 30) -> list[Album]:
        return [Album(*r) for r in self._q(
            "SELECT album_key, album, album_artist, MAX(year), COUNT(*), MAX(art) FROM tracks "
            "GROUP BY album_key ORDER BY MAX(added_at) DESC LIMIT ?", (limit,))]

    def album(self, key: str) -> Optional[Album]:
        rows = self._q("SELECT album_key, album, album_artist, MAX(year), COUNT(*), MAX(art) FROM tracks "
                       "WHERE album_key=? GROUP BY album_key", (key,))
        return Album(*rows[0]) if rows else None

    def album_tracks(self, key: str) -> list[Track]:
        return [_track(r) for r in self._q(
            f"SELECT {','.join(TRACK_COLS)} FROM tracks WHERE album_key=? ORDER BY {TRACK_ORDER}", (key,))]

    def artists(self) -> list[Artist]:
        return [Artist(*r) for r in self._q(
            "SELECT album_artist, COUNT(DISTINCT album_key), COUNT(*), MAX(art) FROM tracks "
            "GROUP BY album_artist ORDER BY album_artist COLLATE NOCASE")]

    def artist_albums(self, artist: str) -> list[Album]:
        return [Album(*r) for r in self._q(
            "SELECT album_key, album, album_artist, MAX(year), COUNT(*), MAX(art) FROM tracks "
            "WHERE album_artist=? GROUP BY album_key ORDER BY MAX(year), album COLLATE NOCASE", (artist,))]

    def artist_tracks(self, artist: str) -> list[Track]:
        return [_track(r) for r in self._q(
            f"SELECT {','.join(TRACK_COLS)} FROM tracks WHERE album_artist=? OR artist=? "
            f"ORDER BY year, album_key, {TRACK_ORDER}", (artist, artist))]

    # ---- folders -------------------------------------------------------------

    def replace_folders(self, folders: list[tuple[str, str, Optional[str], Optional[str]]]):
        with self.transaction():
            self._db.execute("DELETE FROM folders")
            self._db.executemany("INSERT OR REPLACE INTO folders VALUES (?,?,?,?)", folders)

    def upsert_folders(self, folders):
        with self.transaction():
            self._db.executemany("INSERT OR REPLACE INTO folders VALUES (?,?,?,?)", folders)

    def child_folders(self, parent_id: Optional[str]) -> list[Folder]:
        where = "parent_id IS NULL" if parent_id is None else "parent_id=?"
        args = () if parent_id is None else (parent_id,)
        return [Folder(*r) for r in self._q(
            f"SELECT f.id, f.name, f.parent_id, (SELECT COUNT(*) FROM tracks t WHERE t.folder_id=f.id) "
            f"FROM folders f WHERE {where} ORDER BY f.name COLLATE NOCASE", args)]

    def folder_tracks(self, folder_id: str) -> list[Track]:
        return [_track(r) for r in self._q(
            f"SELECT {','.join(TRACK_COLS)} FROM tracks WHERE folder_id=? ORDER BY {TRACK_ORDER}", (folder_id,))]

    # ---- downloads -------------------------------------------------------------

    def download_states(self) -> dict[str, str]:
        return dict(self._q("SELECT id, state FROM downloads"))

    def download_rows(self) -> list[tuple]:
        return self._q("SELECT id, state, path, bytes, error FROM downloads ORDER BY added_at")

    def set_download(self, tid: str, state: str, path: Optional[str] = None, nbytes: int = 0,
                     error: Optional[str] = None, now: int = 0):
        self._x("INSERT INTO downloads (id, state, path, bytes, error, added_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET state=excluded.state, path=COALESCE(excluded.path, path), "
                "bytes=excluded.bytes, error=excluded.error", (tid, state, path, nbytes, error, now))

    def remove_download(self, tid: str):
        self._x("DELETE FROM downloads WHERE id=?", (tid,))

    def downloaded_path(self, tid: str) -> Optional[str]:
        rows = self._q("SELECT path FROM downloads WHERE id=? AND state='done'", (tid,))
        return rows[0][0] if rows else None
