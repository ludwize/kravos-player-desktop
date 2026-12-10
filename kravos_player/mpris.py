"""MPRIS2 on the session bus: media keys, GNOME's media controls, playerctl."""
from __future__ import annotations

import logging

from gi.repository import Gio, GLib

from .config import APP_ID, APP_NAME
from .player import PAUSED, PLAYING

log = logging.getLogger(__name__)

XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/><method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/><method name="Previous"/><method name="Pause"/><method name="PlayPause"/>
    <method name="Stop"/><method name="Play"/>
    <method name="Seek"><arg direction="in" name="Offset" type="x"/></method>
    <method name="SetPosition"><arg direction="in" name="TrackId" type="o"/><arg direction="in" name="Position" type="x"/></method>
    <method name="OpenUri"><arg direction="in" name="Uri" type="s"/></method>
    <signal name="Seeked"><arg name="Position" type="x"/></signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="readwrite"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Shuffle" type="b" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""
ROOT = "org.mpris.MediaPlayer2"
PLAYER = "org.mpris.MediaPlayer2.Player"
PATH = "/org/mpris/MediaPlayer2"


class Mpris:
    def __init__(self, app, player, art_store):
        self.app = app
        self.player = player
        self.art = art_store
        self.conn = None
        self._ids = []
        self._art_path = ""
        node = Gio.DBusNodeInfo.new_for_xml(XML)
        self._ifaces = {i.name: i for i in node.interfaces}
        Gio.bus_own_name(Gio.BusType.SESSION, "org.mpris.MediaPlayer2.dzuboks", Gio.BusNameOwnerFlags.NONE,
                         self._on_bus, None, None)
        player.connect("track-changed", lambda *_: self._track_changed())
        player.connect("state-changed", lambda *_: self._changed(PLAYER, ["PlaybackStatus", "CanPlay", "CanPause"]))
        player.connect("options-changed", lambda *_: self._changed(PLAYER, ["LoopStatus", "Shuffle", "Volume"]))
        player.connect("queue-changed", lambda *_: self._changed(PLAYER, ["CanGoNext", "CanGoPrevious"]))
        player.connect("seeked", lambda _p, us: self._emit_seeked(us))

    def _on_bus(self, conn, _name):
        self.conn = conn
        for name, iface in self._ifaces.items():
            try:
                self._ids.append(conn.register_object(PATH, iface, self._call, self._get, self._set))
            except GLib.Error as e:
                log.warning("mpris register %s: %s", name, e)

    # ---------------------------------------------------------------- methods

    def _call(self, _conn, _sender, _path, _iface, method, params, inv):
        p = self.player
        if method == "Raise":
            self.app.activate()
        elif method == "Quit":
            self.app.quit()
        elif method in ("Play",):
            p.play()
        elif method == "Pause":
            p.pause()
        elif method == "PlayPause":
            p.play_pause()
        elif method == "Stop":
            p.stop()
        elif method == "Next":
            p.next()
        elif method == "Previous":
            p.previous()
        elif method == "Seek":
            off = params.unpack()[0]
            p.seek(p.position_ms() + off // 1000)
        elif method == "SetPosition":
            _tid, pos = params.unpack()
            p.seek(pos // 1000)
        inv.return_value(None)

    def _get(self, _conn, _sender, _path, iface, prop):
        v = self._props(iface).get(prop)
        return v

    def _set(self, _conn, _sender, _path, _iface, prop, value):
        v = value.unpack()
        if prop == "Volume":
            self.player.set_volume(float(v))
        elif prop == "Shuffle":
            self.player.set_shuffle(bool(v))
        elif prop == "LoopStatus":
            self.player.set_repeat({"None": "off", "Playlist": "all", "Track": "one"}.get(v, "off"))
        return True

    # ---------------------------------------------------------------- properties

    def _props(self, iface: str) -> dict:
        p = self.player
        if iface == ROOT:
            return {
                "CanQuit": GLib.Variant("b", True), "CanRaise": GLib.Variant("b", True),
                "HasTrackList": GLib.Variant("b", False), "Identity": GLib.Variant("s", APP_NAME),
                "DesktopEntry": GLib.Variant("s", APP_ID),
                "SupportedUriSchemes": GLib.Variant("as", []), "SupportedMimeTypes": GLib.Variant("as", []),
            }
        status = {PLAYING: "Playing", PAUSED: "Paused"}.get(p.state, "Stopped")
        has = p.item is not None
        return {
            "PlaybackStatus": GLib.Variant("s", status),
            "LoopStatus": GLib.Variant("s", {"off": "None", "all": "Playlist", "one": "Track"}[p.repeat]),
            "Rate": GLib.Variant("d", 1.0),
            "Shuffle": GLib.Variant("b", p.shuffle),
            "Metadata": self._metadata(),
            "Volume": GLib.Variant("d", p.volume),
            "Position": GLib.Variant("x", p.position_ms() * 1000),
            "MinimumRate": GLib.Variant("d", 1.0), "MaximumRate": GLib.Variant("d", 1.0),
            "CanGoNext": GLib.Variant("b", p.mode == "music" and p._next_index(False) is not None),
            "CanGoPrevious": GLib.Variant("b", p.mode == "music"),
            "CanPlay": GLib.Variant("b", has), "CanPause": GLib.Variant("b", has),
            "CanSeek": GLib.Variant("b", p.mode == "music"),
            "CanControl": GLib.Variant("b", True),
        }

    def _metadata(self) -> GLib.Variant:
        p = self.player
        md = {}
        if p.station:
            st = p.station
            md["mpris:trackid"] = GLib.Variant("o", "/net/kravos/Dzuboks/radio")
            md["xesam:title"] = GLib.Variant("s", p.radio_title or st.name)
            md["xesam:artist"] = GLib.Variant("as", [st.name])
        elif p.current:
            t = p.current
            md["mpris:trackid"] = GLib.Variant("o", f"/net/kravos/Dzuboks/track/{abs(hash(t.id))}")
            md["xesam:title"] = GLib.Variant("s", t.title)
            md["xesam:artist"] = GLib.Variant("as", [t.artist])
            md["xesam:album"] = GLib.Variant("s", t.album)
            md["xesam:albumArtist"] = GLib.Variant("as", [t.album_artist])
            if t.track_no:
                md["xesam:trackNumber"] = GLib.Variant("i", t.track_no)
            md["mpris:length"] = GLib.Variant("x", p.duration_ms() * 1000)
        else:
            md["mpris:trackid"] = GLib.Variant("o", "/org/mpris/MediaPlayer2/TrackList/NoTrack")
        if self._art_path:
            md["mpris:artUrl"] = GLib.Variant("s", "file://" + self._art_path)
        return GLib.Variant("a{sv}", md)

    def _track_changed(self):
        p = self.player
        ref = p.station.favicon if p.station else (p.current.art if p.current else None)
        local = self.art.local_path(ref)
        self._art_path = str(local) if local else ""
        self._changed(PLAYER, ["Metadata", "CanGoNext", "CanGoPrevious", "CanSeek"])
        if ref and not local:
            def got(path):
                if path:
                    GLib.idle_add(self._art_ready, ref, str(path))
            self.art.fetch(ref, got)

    def _art_ready(self, ref, path):
        p = self.player
        cur = p.station.favicon if p.station else (p.current.art if p.current else None)
        if cur == ref:
            self._art_path = path
            self._changed(PLAYER, ["Metadata"])
        return False

    def _changed(self, iface: str, names: list[str]):
        if not self.conn:
            return
        props = self._props(iface)
        changed = {n: props[n] for n in names if n in props}
        try:
            self.conn.emit_signal(None, PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                                  GLib.Variant("(sa{sv}as)", (iface, changed, [])))
        except GLib.Error as e:
            log.debug("mpris emit: %s", e)

    def _emit_seeked(self, us: int):
        if self.conn:
            self.conn.emit_signal(None, PATH, PLAYER, "Seeked", GLib.Variant("(x)", (us,)))
