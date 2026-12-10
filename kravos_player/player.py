"""Playback engine: GStreamer playbin with gapless transitions (about-to-finish), queue, shuffle/repeat, radio."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Optional, Union

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, GObject, Gst  # noqa: E402

from .config import USER_AGENT  # noqa: E402
from .library import Track  # noqa: E402
from .radio import Station  # noqa: E402

log = logging.getLogger(__name__)

STOPPED, PLAYING, PAUSED = "stopped", "playing", "paused"
GST_PLAY_FLAG_AUDIO = 1 << 1
GST_PLAY_FLAG_SOFT_VOLUME = 1 << 4


class Player(GObject.Object):
    __gsignals__ = {
        "track-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "queue-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "options-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "seeked": (GObject.SignalFlags.RUN_FIRST, None, (GObject.TYPE_INT64,)),
        "error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "cast-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, app_ctx):
        super().__init__()
        Gst.init(None)
        self.ctx = app_ctx
        self.settings = app_ctx.settings
        self.proxy = app_ctx.proxy
        self.cache = app_ctx.stream_cache
        self.radio_api = app_ctx.radio_api

        self.queue: list[Track] = []
        self.index = -1
        self._original: Optional[list[Track]] = None  # play order before shuffle
        self.shuffle = bool(self.settings["shuffle"])
        self.repeat = self.settings["repeat"] or "off"
        self.station: Optional[Station] = None
        self.radio_title: Optional[str] = None
        self.state = STOPPED
        self.cast = None  # CastSession while playing on a Chromecast

        self._lock = threading.Lock()
        self._pending_index: Optional[int] = None
        self._loaded = False
        self._resume_ms = 0
        self._errors = 0
        self._last_save = 0.0

        self.pipe = Gst.ElementFactory.make("playbin", "player")
        if self.pipe is None:
            raise RuntimeError("GStreamer playbin is missing (install gstreamer1-plugins-base)")
        self.pipe.set_property("flags", GST_PLAY_FLAG_AUDIO | GST_PLAY_FLAG_SOFT_VOLUME)
        fake = Gst.ElementFactory.make("fakesink", None)
        if fake:
            self.pipe.set_property("video-sink", fake)
        self.pipe.connect("about-to-finish", self._on_about_to_finish)
        self.pipe.connect("source-setup", self._on_source_setup)
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        self.volume = float(self.settings["volume"] or 1.0)
        self._apply_volume()
        GLib.timeout_add_seconds(10, self._periodic_save)

    # ------------------------------------------------------------------ current item

    @property
    def mode(self) -> Optional[str]:
        if self.station:
            return "radio"
        return "music" if self.current else None

    @property
    def current(self) -> Optional[Track]:
        return self.queue[self.index] if 0 <= self.index < len(self.queue) else None

    def uri_for(self, t: Track) -> str:
        return self.proxy.url(t.id)

    # ------------------------------------------------------------------ queue ops

    def play_tracks(self, tracks: list[Track], start: int = 0, shuffle: Optional[bool] = None):
        if not tracks:
            return
        self.station = None
        if shuffle is not None and shuffle != self.shuffle:
            self.shuffle = shuffle
            self.settings.set("shuffle", shuffle)
            self.emit("options-changed")
        self.queue = list(tracks)
        self._original = None
        self.index = start
        if self.shuffle:
            self._shuffle_queue(keep_current=shuffle is None)
        self.emit("queue-changed")
        self._load(play=True)

    def play_next(self, tracks: list[Track]):
        if not self.queue or self.station:
            self.play_tracks(tracks)
            return
        at = self.index + 1
        self.queue[at:at] = tracks
        if self._original is not None:
            self._original.extend(tracks)
        self.emit("queue-changed")
        self._prefetch_next()

    def enqueue(self, tracks: list[Track]):
        if not self.queue or self.station:
            self.play_tracks(tracks)
            return
        self.queue.extend(tracks)
        if self._original is not None:
            self._original.extend(tracks)
        self.emit("queue-changed")

    def remove_at(self, i: int):
        if not (0 <= i < len(self.queue)) or i == self.index:
            return
        t = self.queue.pop(i)
        if self._original is not None and t in self._original:
            self._original.remove(t)
        if i < self.index:
            self.index -= 1
        self.emit("queue-changed")

    def clear_queue(self):
        self.stop()
        self.queue = []
        self._original = None
        self.index = -1
        self.emit("queue-changed")
        self.emit("track-changed")
        self._save_state()

    def jump(self, i: int):
        if 0 <= i < len(self.queue):
            self.station = None
            self.index = i
            self._load(play=True)

    def _shuffle_queue(self, keep_current: bool = True):
        self._original = list(self.queue)
        cur = self.current
        rest = [t for k, t in enumerate(self.queue) if k != self.index]
        random.shuffle(rest)
        if keep_current and cur is not None:
            self.queue = [cur] + rest
        else:
            self.queue = rest if cur is None else rest + [cur]
            random.shuffle(self.queue)
        self.index = 0

    def set_shuffle(self, on: bool):
        if on == self.shuffle:
            return
        self.shuffle = on
        self.settings.set("shuffle", on)
        if self.queue:
            with self._lock:
                if on:
                    self._shuffle_queue()
                elif self._original is not None:
                    cur = self.current
                    self.queue = self._original
                    self._original = None
                    self.index = self.queue.index(cur) if cur in self.queue else 0
            self.emit("queue-changed")
            self._prefetch_next()
        self.emit("options-changed")

    def cycle_repeat(self):
        self.repeat = {"off": "all", "all": "one", "one": "off"}[self.repeat]
        self.settings.set("repeat", self.repeat)
        self.emit("options-changed")

    def set_repeat(self, mode: str):
        if mode in ("off", "all", "one"):
            self.repeat = mode
            self.settings.set("repeat", mode)
            self.emit("options-changed")

    def _next_index(self, auto: bool) -> Optional[int]:
        if not self.queue:
            return None
        if auto and self.repeat == "one":
            return self.index
        if self.index + 1 < len(self.queue):
            return self.index + 1
        return 0 if self.repeat == "all" else None

    # ------------------------------------------------------------------ transport

    def _load(self, play: bool, seek_ms: int = 0):
        t = self.current
        if t is None:
            return
        self._pending_index = None
        if self.cast:
            self._resume_ms = 0
            self.cast.load_track(t, seek_ms, autoplay=play)
            self._loaded = True
            self._set_state(PLAYING if play else PAUSED)
            self._track_started()
            return
        self._resume_ms = seek_ms
        self.pipe.set_state(Gst.State.READY)
        self.pipe.set_property("uri", self.uri_for(t))
        self._loaded = True
        self.pipe.set_state(Gst.State.PLAYING if play else Gst.State.PAUSED)
        self._set_state(PLAYING if play else PAUSED)
        self._track_started()

    def _track_started(self):
        t = self.current
        if t:
            self.ctx.library.mark_played(t.id, int(time.time() * 1000))
        self.emit("track-changed")
        self._prefetch_next()
        self._save_state()

    def _prefetch_next(self):
        if self.station:
            return
        n = self._next_index(auto=False)
        if n is not None and n != self.index:
            t = self.queue[n]
            if not self.ctx.downloads.is_downloaded(t.id):
                threading.Thread(target=self.cache.prefetch, args=(t.id, t.size), daemon=True).start()

    def play(self):
        if self.cast:
            if self.station and not self._loaded:
                self.play_station(self.station)
            elif not self._loaded:
                self._load(play=True, seek_ms=self._resume_ms)
            else:
                self.cast.play()
                self._set_state(PLAYING)
            return
        if self.station:
            self.pipe.set_state(Gst.State.PLAYING)
            self._set_state(PLAYING)
            return
        if self.current is None:
            return
        if not self._loaded:
            self._load(play=True, seek_ms=self._resume_ms)
            return
        self.pipe.set_state(Gst.State.PLAYING)
        self._set_state(PLAYING)

    def pause(self):
        if self.cast:
            if self.station:
                self.cast.stop()
                self._loaded = False
            else:
                self.cast.pause()
            self._set_state(PAUSED)
            self._save_state()
            return
        if self.station:
            # Live streams can't really pause: stop and reconnect on play.
            self.pipe.set_state(Gst.State.NULL)
            self._loaded = False
            self._set_state(PAUSED)
            return
        self.pipe.set_state(Gst.State.PAUSED)
        self._set_state(PAUSED)
        self._save_state()

    def play_pause(self):
        if self.state == PLAYING:
            self.pause()
        elif self.station and not self._loaded:
            self.play_station(self.station)
        else:
            self.play()

    def stop(self):
        self._save_state()
        if self.cast:
            self.cast.stop()
        self.pipe.set_state(Gst.State.NULL)
        self._loaded = False
        self._set_state(STOPPED)

    def next(self):
        if self.station:
            return
        n = self._next_index(auto=False)
        if n is None:
            return
        self.index = n
        self._load(play=True)

    def previous(self):
        if self.station:
            return
        if self.position_ms() > 3000 or self.index == 0:
            self.seek(0)
            return
        self.index -= 1
        self._load(play=True)

    def seek(self, ms: int):
        if self.cast and self._loaded and not self.station:
            self.cast.seek(ms)
            self.emit("seeked", ms * 1000)
            return
        if self.station or not self._loaded:
            self._resume_ms = ms
            return
        ok = self.pipe.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                   max(0, ms) * Gst.MSECOND)
        if ok:
            self.emit("seeked", ms * 1000)

    def position_ms(self) -> int:
        if self.cast and self._loaded:
            return self.cast.position_ms()
        if not self._loaded:
            return self._resume_ms
        ok, pos = self.pipe.query_position(Gst.Format.TIME)
        return pos // Gst.MSECOND if ok and pos >= 0 else 0

    def duration_ms(self) -> int:
        if self.station:
            return 0
        t = self.current
        if self.cast:
            return t.duration_ms if t else 0
        if self._loaded:
            ok, dur = self.pipe.query_duration(Gst.Format.TIME)
            if ok and dur > 0:
                return dur // Gst.MSECOND
        return t.duration_ms if t else 0

    def set_volume(self, v: float):
        self.volume = max(0.0, min(1.0, v))
        if self.cast:
            self.cast.set_volume(self.volume)
        else:
            self._apply_volume()
        self.settings.set("volume", self.volume, save=False)
        self.emit("options-changed")

    def _apply_volume(self):
        self.pipe.set_property("volume", self.volume ** 3)  # perceptual curve

    def _set_state(self, st: str):
        if st != self.state:
            self.state = st
            self.emit("state-changed")

    # ------------------------------------------------------------------ radio

    def play_station(self, st: Station):
        self.station = st
        self.radio_title = None
        self.pipe.set_state(Gst.State.NULL)
        self._loaded = False
        self._set_state(PLAYING)
        self.emit("track-changed")

        def resolve():
            url = self.radio_api.resolve_stream_url(st.url)
            self.radio_api.click(st)
            GLib.idle_add(start, url)

        def start(url):
            if self.station is not st:
                return False
            if self.cast:
                self.cast.load_station(st, url)
                self._loaded = True
                return False
            self.pipe.set_property("uri", url)
            self._loaded = True
            self.pipe.set_state(Gst.State.PLAYING)
            return False
        threading.Thread(target=resolve, daemon=True).start()

    # ------------------------------------------------------------------ gstreamer callbacks

    def _on_source_setup(self, _pipe, source):
        if source.find_property("user-agent"):
            source.set_property("user-agent", USER_AGENT)
        if self.station is None and source.find_property("timeout"):
            source.set_property("timeout", 30)

    def _on_about_to_finish(self, _pipe):
        # Streaming thread: queue the next song so the transition is gapless.
        with self._lock:
            if self.station:
                return
            n = self._next_index(auto=True)
            if n is None:
                return
            self._pending_index = n
            self.pipe.set_property("uri", self.uri_for(self.queue[n]))

    def _on_message(self, _bus, msg: Gst.Message):
        t = msg.type
        if t == Gst.MessageType.STREAM_START:
            with self._lock:
                pending = self._pending_index
                self._pending_index = None
            if pending is not None:
                self.index = pending
                self._track_started()
        elif t == Gst.MessageType.ASYNC_DONE:
            self._errors = 0
            if self._resume_ms and not self.station:
                ms, self._resume_ms = self._resume_ms, 0
                self.seek(ms)
        elif t == Gst.MessageType.EOS:
            self.pipe.set_state(Gst.State.NULL)
            self._loaded = False
            if self.queue and not self.station:
                self.index = 0 if self.repeat == "all" else self.index
            self._resume_ms = 0
            self._set_state(STOPPED)
        elif t == Gst.MessageType.TAG and self.station:
            tags = msg.parse_tag()
            ok, title = tags.get_string("title")
            if ok and title and title != self.radio_title:
                self.radio_title = title.strip()
                self.emit("track-changed")
        elif t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log.warning("gst error: %s (%s)", err.message, dbg)
            self.pipe.set_state(Gst.State.NULL)
            self._loaded = False
            what = self.station.name if self.station else (self.current.title if self.current else "")
            self.emit("error", f"Can't play “{what}”: {err.message}")
            self._errors += 1
            if not self.station and self._errors < 5 and self._next_index(auto=False) is not None:
                GLib.timeout_add(800, self._skip_after_error)
            else:
                self._errors = 0
                self._set_state(STOPPED)

    def _skip_after_error(self):
        n = self._next_index(auto=False)
        if n is not None:
            self.index = n
            self._load(play=True)
        return False

    # ------------------------------------------------------------------ chromecast

    def start_cast(self, session):
        """Moves playback to a Chromecast, continuing where the computer was."""
        was_playing = self.state == PLAYING
        pos = 0 if self.station else self.position_ms()
        self.pipe.set_state(Gst.State.NULL)
        self._loaded = False
        if self.cast:
            self.cast.close()
        self.cast = session
        session.set_volume(self.volume)
        self.emit("cast-changed")
        if self.station:
            if was_playing:
                self.play_station(self.station)
            else:
                self._set_state(PAUSED)
        elif self.current:
            self._load(play=was_playing, seek_ms=pos)

    def stop_cast(self):
        """Back to the computer's speakers, paused at the same spot."""
        s = self.cast
        if s is None:
            return
        pos = 0 if self.station else s.position_ms()
        self.cast = None
        s.close()
        self._loaded = False
        self._resume_ms = pos
        self._apply_volume()
        self._set_state(PAUSED if self.item else STOPPED)
        self.emit("cast-changed")
        self.emit("track-changed")

    def on_cast_status(self, session, status):
        """From pychromecast's thread."""
        GLib.idle_add(self._cast_status, session, status)

    def _cast_status(self, session, status):
        if session is not self.cast:
            return False
        if status is None:  # load failed
            what = self.station.name if self.station else (self.current.title if self.current else "")
            self.emit("error", f"The Chromecast couldn't play “{what}”")
            if not self.station and self._next_index(auto=False) is not None:
                GLib.timeout_add(800, self._skip_after_error)
            return False
        st = status.player_state
        if st in ("PLAYING", "BUFFERING"):
            self._set_state(PLAYING)
        elif st == "PAUSED":
            self._set_state(PAUSED)
        elif st == "IDLE" and not session.recently_loaded():
            reason = status.idle_reason
            if reason == "FINISHED" and not self.station:
                n = self._next_index(auto=True)
                if n is not None:
                    self.index = n
                    self._load(play=True)
                else:
                    self._loaded = False
                    self._set_state(STOPPED)
            elif reason == "ERROR":
                self._loaded = False
                self.emit("error", "Playback on the Chromecast failed")
                if not self.station and self._next_index(auto=False) is not None:
                    GLib.timeout_add(800, self._skip_after_error)
                else:
                    self._set_state(STOPPED)
            elif reason == "CANCELLED":
                # Stopped from the TV remote or another phone.
                self._loaded = False
                self._set_state(PAUSED)
        if self.station and status.title and status.title != self.station.name and status.title != self.radio_title:
            self.radio_title = status.title
            self.emit("track-changed")
        return False

    # ------------------------------------------------------------------ persistence

    def restore(self):
        ids = self.settings["queue"] or []
        if not ids:
            return
        tracks = self.ctx.library.tracks_by_ids(ids)
        if not tracks:
            return
        self.queue = tracks
        self.index = min(max(0, int(self.settings["queue_index"] or 0)), len(tracks) - 1)
        self._resume_ms = int(self.settings["queue_position_ms"] or 0)
        self._loaded = False
        self.emit("queue-changed")
        self.emit("track-changed")

    def _save_state(self):
        if self.station:
            return
        self.settings.update(queue=[t.id for t in self.queue], queue_index=max(0, self.index),
                             queue_position_ms=self.position_ms() if self.current else 0, volume=self.volume)
        self._last_save = time.monotonic()

    def _periodic_save(self):
        if self.state == PLAYING and not self.station:
            self.settings.set("queue_position_ms", self.position_ms())
        return True

    def shutdown(self):
        self._save_state()
        if self.cast:
            # The songs come from this computer, so the TV can't go on without it.
            self.cast.close(wait=True)
            self.cast = None
        self.pipe.set_state(Gst.State.NULL)

    @property
    def item(self) -> Union[Track, Station, None]:
        return self.station or self.current
