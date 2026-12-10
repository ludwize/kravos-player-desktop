"""Loopback HTTP server that GStreamer plays Drive songs from.

http://127.0.0.1:<port>/<secret>/t/<fileId>  →  offline copy, else stream cache, else Drive
(with the bearer token added here, and the whole file written into the cache while it plays).
Range requests work everywhere, so seeking and gapless preloading behave like a local file.
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger(__name__)

_RANGE = re.compile(r"bytes=(\d*)-(\d*)")
CHUNK = 64 * 1024
# A reader that seeks this close to what's already downloaded just waits instead of opening a second stream.
WAIT_WINDOW = 1024 * 1024


class Proxy:
    def __init__(self, library, stream_cache, downloads, drive):
        self.lib = library
        self.cache = stream_cache
        self.downloads = downloads
        self.drive = drive
        self.secret = secrets.token_urlsafe(16)
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self):  # noqa: N802
                proxy._handle(self, head=True)

            def do_GET(self):  # noqa: N802
                proxy._handle(self, head=False)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, name="proxy", daemon=True).start()

    @property
    def port(self) -> int:
        return self.server.server_port

    def url(self, file_id: str) -> str:
        return f"http://127.0.0.1:{self.port}/{self.secret}/t/{file_id}"

    def shutdown(self):
        self.server.shutdown()

    # ------------------------------------------------------------------------

    def _handle(self, h: BaseHTTPRequestHandler, head: bool):
        parts = h.path.split("?")[0].strip("/").split("/")
        if len(parts) != 3 or parts[0] != self.secret or parts[1] != "t":
            h.send_error(404)
            return
        tid = parts[2]
        track = self.lib.track(tid)
        if track is None:
            h.send_error(404)
            return
        local = self.downloads.path(tid) or self.cache.path(tid)
        size = local.stat().st_size if local else track.size
        start, end = 0, size - 1
        partial = False
        rng = h.headers.get("Range")
        if rng:
            m = _RANGE.fullmatch(rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:  # suffix range
                    start = max(0, size - int(m.group(2)))
                partial = True
        if size <= 0 or start >= size or start > end:
            h.send_response(416)
            h.send_header("Content-Range", f"bytes */{size}")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        h.send_response(206 if partial else 200)
        h.send_header("Content-Type", track.mime_type)
        h.send_header("Accept-Ranges", "bytes")
        h.send_header("Content-Length", str(end - start + 1))
        if partial:
            h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        h.end_headers()
        if head:
            return
        try:
            if local:
                self._send_file(h, str(local), start, end)
            else:
                self._send_remote(h, tid, size, start, end)
        except (BrokenPipeError, ConnectionResetError):
            pass  # GStreamer closed the connection (seek, skip): normal
        except Exception as e:
            log.info("proxy %s: %s", tid, e)
            h.close_connection = True

    @staticmethod
    def _send_file(h, path: str, start: int, end: int):
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                b = f.read(min(CHUNK, left))
                if not b:
                    break
                h.wfile.write(b)
                left -= len(b)

    def _send_remote(self, h, tid: str, size: int, start: int, end: int):
        fetch = self.cache.fetch(tid, size)
        pos = start
        if start <= fetch.available + WAIT_WINDOW:
            fetch.readers += 1
            try:
                with fetch.open_reader() as f:
                    while pos <= end:
                        fetch.touch()
                        if not fetch.wait_for(pos):
                            break  # fetch failed or stalled: finish from Drive directly
                        f.seek(pos)
                        n = min(CHUNK, fetch.available - pos, end - pos + 1)
                        b = f.read(n)
                        if not b:
                            break
                        h.wfile.write(b)
                        pos += len(b)
            except FileNotFoundError:
                pass
            finally:
                fetch.readers -= 1
            if pos > end:
                return
        # Far seek ahead of the download (or the download failed): ranged read straight from Drive.
        r = self.drive.open_stream(tid, pos, end)
        try:
            for b in r.iter_content(CHUNK):
                h.wfile.write(b)
        finally:
            r.close()
