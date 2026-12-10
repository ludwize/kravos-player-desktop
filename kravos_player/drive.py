"""Google Drive v3 client (read-only): folder listing, Range reads, streaming and downloads."""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterator, Optional

import requests
from requests.adapters import HTTPAdapter

from .auth import GoogleAuth, NotAuthorized
from .config import USER_AGENT

log = logging.getLogger(__name__)

BASE = "https://www.googleapis.com/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
AUDIO_EXTENSIONS = {"mp3", "flac", "m4a", "aac", "ogg", "oga", "opus", "wav"}
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}


def mime_for_extension(ext: str, fallback: str = "application/octet-stream") -> str:
    return {
        "mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4", "aac": "audio/mp4",
        "ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav",
    }.get(ext, fallback)


class DriveError(IOError):
    def __init__(self, code: int, message: str):
        super().__init__(f"Drive error {code}: {message[:300]}")
        self.code = code


@dataclass
class DriveFile:
    id: str
    name: str
    mime_type: str
    size: int
    modified_time: str

    @property
    def is_folder(self) -> bool:
        return self.mime_type == FOLDER_MIME

    @property
    def extension(self) -> str:
        return self.name.rsplit(".", 1)[-1].lower() if "." in self.name else ""


def media_url(file_id: str) -> str:
    return f"{BASE}/files/{file_id}?alt=media&supportsAllDrives=true"


class Drive:
    def __init__(self, auth: GoogleAuth):
        self.auth = auth
        self._local = threading.local()

    @property
    def http(self) -> requests.Session:
        # One session per thread: requests.Session isn't guaranteed thread-safe.
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            s.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=8))
            s.headers["User-Agent"] = USER_AGENT
            self._local.s = s
        return s

    # -- low level -------------------------------------------------------------

    def _request(self, url: str, params=None, headers=None, stream=False, timeout=30) -> requests.Response:
        tok = self.auth.token()
        h = dict(headers or {})
        h["Authorization"] = f"Bearer {tok}"
        r = self.http.get(url, params=params, headers=h, stream=stream, timeout=timeout)
        if r.status_code == 401:
            r.close()
            self.auth.invalidate(tok)
            h["Authorization"] = f"Bearer {self.auth.token()}"
            r = self.http.get(url, params=params, headers=h, stream=stream, timeout=timeout)
            if r.status_code == 401:
                r.close()
                raise NotAuthorized("Google Drive rejected the token")
        return r

    def _retrying(self, fn: Callable):
        attempt = 0
        while True:
            try:
                return fn()
            except NotAuthorized:
                raise
            except DriveError as e:
                retry = e.code == 429 or e.code >= 500 or (e.code == 403 and "ateLimit" in str(e))
                if not retry or attempt >= 5:
                    raise
            except requests.RequestException:
                if attempt >= 3:
                    raise
            time.sleep((0.5 * (1 << attempt)) + random.random() * 0.3)
            attempt += 1

    # -- metadata ----------------------------------------------------------------

    def about(self) -> Optional[str]:
        def go():
            r = self._request(f"{BASE}/about", params={"fields": "user(displayName,emailAddress)"})
            if r.status_code != 200:
                raise DriveError(r.status_code, r.text)
            u = r.json().get("user", {})
            return u.get("emailAddress") or u.get("displayName")
        return self._retrying(go)

    def query(self, q: str, order_by: Optional[str] = "folder,name") -> list[DriveFile]:
        out: list[DriveFile] = []
        page: Optional[str] = None
        while True:
            params = {
                "q": q,
                "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if order_by:
                params["orderBy"] = order_by
            if page:
                params["pageToken"] = page

            def go():
                r = self._request(f"{BASE}/files", params=params)
                if r.status_code != 200:
                    raise DriveError(r.status_code, r.text)
                return r.json()
            data = self._retrying(go)
            for f in data.get("files", []):
                out.append(DriveFile(f["id"], f.get("name", ""), f.get("mimeType", ""),
                                     int(f.get("size", 0) or 0), f.get("modifiedTime", "")))
            page = data.get("nextPageToken")
            if not page:
                return out

    def list_children(self, folder_id: str, folders_only: bool = False) -> list[DriveFile]:
        fid = folder_id.replace("'", "\\'")
        q = f"'{fid}' in parents and trashed = false"
        if folders_only:
            q += f" and mimeType = '{FOLDER_MIME}'"
        return self.query(q)

    def shared_folders(self) -> list[DriveFile]:
        res = self.query(f"sharedWithMe = true and mimeType = '{FOLDER_MIME}' and trashed = false", order_by=None)
        return sorted(res, key=lambda f: f.name.lower())

    # -- content -----------------------------------------------------------------

    def read_range(self, file_id: str, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""

        def go():
            r = self._request(media_url(file_id), headers={"Range": f"bytes={offset}-{offset + length - 1}"},
                              stream=True)
            try:
                if r.status_code == 416:
                    return b""
                if r.status_code not in (200, 206):
                    raise DriveError(r.status_code, r.text)
                if r.status_code == 206:
                    return r.content
                # Server ignored Range: skip and read only what we asked for.
                buf = bytearray()
                skipped = 0
                for chunk in r.iter_content(65536):
                    if skipped < offset:
                        need = offset - skipped
                        if len(chunk) <= need:
                            skipped += len(chunk)
                            continue
                        chunk = chunk[need:]
                        skipped = offset
                    buf += chunk
                    if len(buf) >= length:
                        break
                return bytes(buf[:length])
            finally:
                r.close()
        return self._retrying(go)

    def open_stream(self, file_id: str, start: int = 0, end: Optional[int] = None) -> requests.Response:
        """Streaming GET (optionally ranged). Caller closes the response."""
        headers = {}
        if start > 0 or end is not None:
            headers["Range"] = f"bytes={start}-{'' if end is None else end}"

        def go():
            r = self._request(media_url(file_id), headers=headers, stream=True, timeout=(15, 60))
            if r.status_code not in (200, 206):
                body = r.text
                r.close()
                raise DriveError(r.status_code, body)
            return r
        return self._retrying(go)

    def download(self, file_id: str) -> bytes:
        r = self.open_stream(file_id)
        try:
            return r.content
        finally:
            r.close()

    def iter_download(self, file_id: str, start: int = 0) -> Iterator[bytes]:
        r = self.open_stream(file_id, start)
        try:
            yield from r.iter_content(128 * 1024)
        finally:
            r.close()


class DriveSource:
    """RangeSource over a Drive file, for the tag reader."""

    def __init__(self, drive: Drive, f: DriveFile):
        self.drive = drive
        self.id = f.id
        self.size = f.size

    def read(self, offset: int, length: int) -> bytes:
        return self.drive.read_range(self.id, offset, length)
