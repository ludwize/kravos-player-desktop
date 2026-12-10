"""Chromecast: discovery on the LAN (mDNS) and a playback session on the Default Media Receiver.

The Chromecast fetches media itself, so songs are offered through a LAN instance of the proxy
(port CAST_PORT, random secret in every URL). pychromecast is optional: without it the cast button
explains what to install.
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

CAST_PORT = 47870
INSTALL_HINT = "sudo dnf install python3-chromecast   (or: pip install --user pychromecast)"

try:
    import pychromecast
    from pychromecast.discovery import CastBrowser, SimpleCastListener
    import zeroconf
    AVAILABLE = True
except Exception as _e:  # pragma: no cover - depends on the system
    log.info("Chromecast support disabled: %s", _e)
    AVAILABLE = False


@dataclass
class Device:
    uuid: str
    name: str
    model: str
    host: str
    is_group: bool


def lan_ip_towards(host: str) -> str:
    """The local address the OS would use to reach `host` (no packet is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 8009))
        return s.getsockname()[0]
    finally:
        s.close()


class CastManager:
    def __init__(self, make_lan_proxy: Callable[[str], object]):
        self.make_lan_proxy = make_lan_proxy
        self.devices: dict[str, Device] = {}
        self.listeners: list[Callable[[], None]] = []
        self._browser = None
        self._zconf = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return AVAILABLE

    def start_discovery(self):
        if not AVAILABLE or self._browser is not None:
            return
        try:
            self._zconf = zeroconf.Zeroconf()
            self._browser = CastBrowser(SimpleCastListener(self._changed, self._removed, self._changed),
                                        self._zconf)
            self._browser.start_discovery()
        except Exception as e:
            log.warning("Chromecast discovery failed: %s", e)
            self._browser = None

    def _changed(self, uuid, _service=None):
        info = self._browser.devices.get(uuid) if self._browser else None
        if info is None:
            return
        with self._lock:
            self.devices[str(uuid)] = Device(str(uuid), info.friendly_name or "Chromecast", info.model_name or "",
                                             info.host, info.cast_type == "group")
        self._notify()

    def _removed(self, uuid, _service=None, _info=None):
        with self._lock:
            self.devices.pop(str(uuid), None)
        self._notify()

    def _notify(self):
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:
                log.exception("cast listener")

    def device_list(self) -> list[Device]:
        with self._lock:
            return sorted(self.devices.values(), key=lambda d: (d.is_group, d.name.lower()))

    def connect(self, uuid: str, on_status: Callable[["CastSession", object], None]) -> "CastSession":
        """Blocking (a few seconds): call from a worker thread."""
        import uuid as uuidlib
        info = self._browser.devices.get(uuidlib.UUID(uuid)) if self._browser else None
        if info is None:
            raise IOError("The Chromecast is no longer on the network")
        cc = pychromecast.get_chromecast_from_cast_info(info, self._zconf, tries=2, timeout=10)
        cc.wait(timeout=15)
        proxy = self.make_lan_proxy(lan_ip_towards(info.host))
        return CastSession(cc, self.devices[uuid], proxy, on_status)

    def shutdown(self):
        try:
            if self._browser:
                self._browser.stop_discovery()
            if self._zconf:
                self._zconf.close()
        except Exception:
            pass


class CastSession:
    def __init__(self, cc, device: Device, proxy, on_status):
        self.cc = cc
        self.device = device
        self.proxy = proxy
        self.mc = cc.media_controller
        self.on_status = on_status
        self.load_token = 0          # bumps on every load; status for an older load is ignored
        self._loaded_at = 0.0
        session = self

        class Listener:
            def new_media_status(self, status):
                session.on_status(session, status)

            def load_media_failed(self, *args):
                session.on_status(session, None)

        self.mc.register_status_listener(Listener())

    @property
    def name(self) -> str:
        return self.device.name

    def _bg(self, fn, *a, **kw):
        def run():
            try:
                fn(*a, **kw)
            except Exception as e:
                log.warning("cast call %s failed: %s", getattr(fn, "__name__", fn), e)
        threading.Thread(target=run, daemon=True).start()

    def load_track(self, t, seek_ms: int = 0, autoplay: bool = True):
        self.load_token += 1
        self._loaded_at = time.monotonic()
        url = self.proxy.url(t.id)
        thumb = self.proxy.art_url(t.id) if t.art else None
        md = {"metadataType": 3, "title": t.title, "artist": t.artist, "albumName": t.album,
              "albumArtist": t.album_artist}
        if t.track_no:
            md["trackNumber"] = t.track_no
        if thumb:
            md["images"] = [{"url": thumb}]
        self._bg(self.mc.play_media, url, t.mime_type, title=t.title, thumb=thumb,
                 current_time=seek_ms / 1000 if seek_ms else None, autoplay=autoplay,
                 stream_type="BUFFERED", metadata=md)

    def load_station(self, st, stream_url: str):
        self.load_token += 1
        self._loaded_at = time.monotonic()
        url = stream_url if stream_url.lower().startswith("https://") else self.proxy.radio_url(stream_url)
        ctype = "application/x-mpegURL" if st.hls else (
            "audio/aac" if st.codec.upper().startswith("AAC") else
            "audio/flac" if st.codec.upper() == "FLAC" else
            "audio/ogg" if st.codec.upper() in ("OGG", "OPUS", "VORBIS") else "audio/mpeg")
        md = {"metadataType": 3, "title": st.name, "artist": "Internet radio"}
        if st.favicon and st.favicon.lower().startswith("https://"):
            md["images"] = [{"url": st.favicon}]
        self._bg(self.mc.play_media, url, ctype, title=st.name, autoplay=True, stream_type="LIVE", metadata=md)

    def recently_loaded(self) -> bool:
        return time.monotonic() - self._loaded_at < 4

    def play(self):
        self._bg(self.mc.play)

    def pause(self):
        self._bg(self.mc.pause)

    def stop(self):
        self._bg(self.mc.stop)

    def seek(self, ms: int):
        self._bg(self.mc.seek, ms / 1000)

    def set_volume(self, v: float):
        fn = getattr(self.cc, "set_volume", None) or self.cc.socket_client.receiver_controller.set_volume
        self._bg(fn, max(0.0, min(1.0, v)))

    def position_ms(self) -> int:
        st = self.mc.status
        try:
            pos = st.adjusted_current_time
        except Exception:
            pos = st.current_time
        return int((pos or 0) * 1000)

    def close(self, wait: bool = False):
        def run():
            try:
                self.cc.quit_app()
                self.cc.disconnect(timeout=5)
            except Exception as e:
                log.info("cast close: %s", e)
            try:
                self.proxy.shutdown()
            except Exception:
                pass
        t = threading.Thread(target=run, daemon=True)
        t.start()
        if wait:
            t.join(6)
