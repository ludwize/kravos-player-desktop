"""Internet radio: radio-browser.info directory, favourites, playlist (.pls/.m3u) resolving."""
from __future__ import annotations

import logging
import random
import socket
import uuid
from dataclasses import asdict, dataclass
from typing import Optional

import requests

from .config import USER_AGENT

log = logging.getLogger(__name__)

FALLBACK_SERVERS = ["de1.api.radio-browser.info", "de2.api.radio-browser.info",
                    "fi1.api.radio-browser.info", "nl1.api.radio-browser.info"]


@dataclass
class Station:
    id: str
    name: str
    url: str
    favicon: Optional[str] = None
    homepage: Optional[str] = None
    codec: str = ""
    bitrate: int = 0
    country_code: str = ""
    tags: str = ""
    hls: bool = False
    votes: int = 0
    clicks: int = 0

    @property
    def good_quality(self) -> bool:
        c = self.codec.upper()
        return c == "FLAC" or self.bitrate >= 128 or (c.startswith("AAC") and self.bitrate >= 64) or \
            (self.bitrate == 0 and self.hls)

    def quality_label(self) -> str:
        parts = []
        if self.codec and self.codec.upper() != "UNKNOWN":
            parts.append(self.codec.upper())
        if self.bitrate:
            parts.append(f"{self.bitrate}k")
        if self.hls:
            parts.append("HLS")
        return " ".join(parts)

    def subtitle(self) -> str:
        bits = [self.country_code, self.quality_label()]
        tags = ", ".join(t for t in self.tags.split(",")[:3] if t)
        if tags:
            bits.append(tags)
        return " · ".join(b for b in bits if b)

    def to_json(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_json(d: dict) -> "Station":
        known = {k: d[k] for k in Station.__dataclass_fields__ if k in d}
        return Station(**known)

    @staticmethod
    def custom(name: str, url: str) -> "Station":
        return Station(id="custom-" + uuid.uuid4().hex[:12], name=name.strip() or url, url=url.strip())


class RadioApi:
    def __init__(self):
        self._servers: Optional[list[str]] = None
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT

    def _server_list(self) -> list[str]:
        if self._servers:
            return self._servers
        found = []
        try:
            for info in socket.getaddrinfo("all.api.radio-browser.info", 443, proto=socket.IPPROTO_TCP):
                try:
                    host = socket.gethostbyaddr(info[4][0])[0]
                    if host.endswith("radio-browser.info") and host not in found:
                        found.append(host)
                except OSError:
                    pass
        except OSError:
            pass
        random.shuffle(found)
        servers = []
        for s in found + FALLBACK_SERVERS:
            if s not in servers:
                servers.append(s)
        self._servers = ["https://" + s for s in servers]
        return self._servers

    def search(self, name: Optional[str] = None, country: Optional[str] = None, order: str = "clickcount",
               limit: int = 300) -> list[Station]:
        params = {"order": order, "reverse": "true", "hidebroken": "true", "limit": str(limit)}
        if name and name.strip():
            params["name"] = name.strip()
        if country:
            params["countrycode"] = country
        last: Optional[Exception] = None
        for server in self._server_list():
            try:
                r = self.http.get(f"{server}/json/stations/search", params=params, timeout=(8, 15))
                r.raise_for_status()
                return self._parse(r.json())
            except Exception as e:
                last = e
        raise last or IOError("No radio-browser server reachable")

    @staticmethod
    def _parse(arr) -> list[Station]:
        out, seen = [], set()
        for o in arr:
            url = o.get("url_resolved") or o.get("url") or ""
            if not url.lower().startswith("http"):
                continue
            name = (o.get("name") or "").strip()
            key = name.lower() + "|" + url.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(Station(
                id=o.get("stationuuid", ""), name=name, url=url, favicon=o.get("favicon") or None,
                homepage=o.get("homepage") or None, codec=o.get("codec") or "", bitrate=int(o.get("bitrate") or 0),
                country_code=o.get("countrycode") or "", tags=o.get("tags") or "", hls=o.get("hls") == 1,
                votes=int(o.get("votes") or 0), clicks=int(o.get("clickcount") or 0)))
        return out

    def click(self, station: Station):
        """Tells the directory a station was played (keeps its popularity ranking useful)."""
        if station.id.startswith("custom-"):
            return
        try:
            self.http.get(f"{self._server_list()[0]}/json/url/{station.id}", timeout=8).close()
        except Exception:
            pass

    def resolve_stream_url(self, url: str) -> str:
        """Turns a .pls/.m3u playlist link into the stream URL inside it; other links are returned as-is."""
        lower = url.lower().split("?")[0]
        looks_playlist = lower.endswith(".pls") or (lower.endswith(".m3u") and not lower.endswith(".m3u8"))
        try:
            with self.http.get(url, stream=True, timeout=(8, 10)) as r:
                ctype = r.headers.get("Content-Type", "").lower()
                is_pl = looks_playlist or "scpls" in ctype or ("x-mpegurl" in ctype and not lower.endswith(".m3u8"))
                if not is_pl:
                    return url
                text = r.raw.read(64 * 1024, decode_content=True).decode("utf-8", errors="replace")
            for line in text.splitlines():
                line = line.strip()
                v = line.split("=", 1)[1].strip() if "=" in line and not line.lower().startswith("http") else line
                if v.lower().startswith(("http://", "https://")):
                    return v
        except Exception as e:
            log.info("resolve %s: %s", url, e)
        return url
