"""HTTP server that songs are played from.

http://<host>:<port>/<secret>/t/<fileId>  →  offline copy, else stream cache, else Drive
(with the bearer token added here, and the whole file written into the cache while it plays).
Range requests work everywhere, so seeking and gapless preloading behave like a local file.

Two instances run: one on 127.0.0.1 for GStreamer, and, while casting, one on the LAN for the
Chromecast (which cannot send our OAuth header). The LAN one also serves album art (/a/<trackId>)
and relays plain-HTTP radio streams (/r/<key>), because Chromecasts refuse non-HTTPS media.
Every URL carries a random per-session secret, so other devices on the network can't browse it.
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
    def __init__(self, library, stream_cache, downloads, drive, host: str = "127.0.0.1", port: int = 0,
                 public_ip: str = "", art_store=None):
        self.lib = library
        self.cache = stream_cache
        self.downloads = downloads
        self.drive = drive
        self.art = art_store
        self.public_ip = public_ip or host
        self.secret = secrets.token_urlsafe(16)
        self.radios: dict[str, str] = {}
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self):  # noqa: N802
                proxy._handle(self, head=True)

            def do_GET(self):  # noqa: N802
                proxy._handle(self, head=False)

            def log_message(self, *a):
                pass

        try:
            self.server = ThreadingHTTPServer((host, port), Handler)
        except OSError:
            if not port:
                raise
            self.server = ThreadingHTTPServer((host, 0), Handler)  # fixed port busy: any port
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, name="proxy", daemon=True).start()

    @property
    def port(self) -> int:
        return self.server.server_port

    @property
    def base(self) -> str:
        return f"http://{self.public_ip}:{self.port}/{self.secret}"

    def url(self, file_id: str) -> str:
        return f"{self.base}/t/{file_id}"

    def art_url(self, track_id: str) -> str:
        return f"{self.base}/a/{track_id}"

    def radio_url(self, url: str) -> str:
        key = secrets.token_hex(8)
        self.radios[key] = url
        return f"{self.base}/r/{key}"

    def shutdown(self):
        self.server.shutdown()
        self.server.server_close()

    # ------------------------------------------------------------------------

    def _handle(self, h: BaseHTTPRequestHandler, head: bool):
        parts = h.path.split("?")[0].strip("/").split("/")
        if len(parts) != 3 or parts[0] != self.secret or parts[1] not in ("t", "a", "r"):
            h.send_error(404)
            return
        kind, tid = parts[1], parts[2]
        if kind == "r":
            self._relay_radio(h, tid, head)
            return
        if kind == "a":
            self._send_art(h, tid, head)
            return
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
        h.send_header("Access-Control-Allow-Origin", "*")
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

    def _send_art(self, h, tid: str, head: bool):
        t = self.lib.track(tid)
        path = self.art.resolve_blocking(t.art) if (t and self.art) else None
        if not path:
            h.send_error(404)
            return
        data = path.read_bytes()
        h.send_response(200)
        h.send_header("Content-Type", "image/jpeg")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Access-Control-Allow-Origin", "*")
        h.send_header("Cache-Control", "max-age=86400")
        h.end_headers()
        if not head:
            h.wfile.write(data)

    def _relay_radio(self, h, key: str, head: bool):
        url = self.radios.get(key)
        if not url:
            h.send_error(404)
            return
        import requests
        from .config import USER_AGENT
        try:
            r = requests.get(url, stream=True, timeout=(8, 30), headers={"User-Agent": USER_AGENT})
        except requests.RequestException:
            h.send_error(502)
            return
        try:
            if r.status_code != 200:
                h.send_error(502)
                return
            h.send_response(200)
            h.send_header("Content-Type", r.headers.get("Content-Type", "audio/mpeg"))
            h.send_header("Cache-Control", "no-cache")
            h.send_header("Access-Control-Allow-Origin", "*")
            h.send_header("Connection", "close")
            h.end_headers()
            h.close_connection = True
            if head:
                return
            for b in r.iter_content(16 * 1024):
                h.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            r.close()
