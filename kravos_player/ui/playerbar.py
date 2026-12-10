"""Bottom player bar: now playing, transport, position, volume, queue."""
from __future__ import annotations

from gi.repository import Adw, GLib, Gtk, Pango

from ..player import PLAYING
from .common import Cover, fmt_time, icon_button


class PlayerBar(Gtk.Box):
    def __init__(self, win):
        super().__init__(spacing=12)
        self.add_css_class("playerbar")
        self.win = win
        self.player = p = win.ctx.player

        # now playing
        left = Gtk.Box(spacing=10, hexpand=True, width_request=220)
        self.cover = Cover(56)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self._go_album())
        self.cover.add_controller(click)
        self.cover.set_cursor_from_name("pointer")
        left.append(self.cover)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
        self.title.add_css_class("now-title")
        self.sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
        self.sub.add_css_class("dim-label")
        self.quality = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.quality.add_css_class("caption")
        self.quality.add_css_class("dim-label")
        col.append(self.title)
        col.append(self.sub)
        col.append(self.quality)
        left.append(col)
        self.append(left)

        # transport + position
        mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        buttons = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        self.shuffle = Gtk.ToggleButton(icon_name="media-playlist-shuffle-symbolic", tooltip_text="Shuffle")
        self.shuffle.add_css_class("flat")
        self._sh_handler = self.shuffle.connect("toggled", lambda b: p.set_shuffle(b.get_active()))
        self.prev = icon_button("media-skip-backward-symbolic", "Previous", p.previous)
        self.play = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Play/Pause")
        self.play.add_css_class("circular")
        self.play.add_css_class("suggested-action")
        self.play.set_size_request(42, 42)
        self.play.connect("clicked", lambda *_: p.play_pause())
        self.next = icon_button("media-skip-forward-symbolic", "Next", p.next)
        self.repeat = icon_button("media-playlist-repeat-symbolic", "Repeat", p.cycle_repeat)
        for b in (self.shuffle, self.prev, self.play, self.next, self.repeat):
            buttons.append(b)
        mid.append(buttons)
        pos = Gtk.Box(spacing=6)
        self.elapsed = Gtk.Label(label="0:00", width_chars=6, xalign=1)
        self.elapsed.add_css_class("numeric-dim")
        self.scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, draw_value=False)
        self.scale.add_css_class("position-scale")
        self.scale.set_range(0, 1)
        self.scale.connect("change-value", self._on_seek)
        self.total = Gtk.Label(label="0:00", width_chars=6, xalign=0)
        self.total.add_css_class("numeric-dim")
        pos.append(self.elapsed)
        pos.append(self.scale)
        pos.append(self.total)
        mid.append(pos)
        self.append(mid)

        # right: queue + volume
        right = Gtk.Box(spacing=6, hexpand=True, halign=Gtk.Align.END, valign=Gtk.Align.CENTER)
        self.queue_btn = Gtk.MenuButton(icon_name="view-list-symbolic", tooltip_text="Queue")
        self.queue_btn.add_css_class("flat")
        self.queue_pop = QueuePopover(win)
        self.queue_btn.set_popover(self.queue_pop)
        right.append(self.queue_btn)
        self.cast_btn = Gtk.MenuButton(icon_name="net.kravos.Dzuboks-cast-symbolic", tooltip_text="Cast")
        self.cast_btn.add_css_class("flat")
        self.cast_btn.set_popover(CastPopover(win))
        right.append(self.cast_btn)
        self.vol_icon = Gtk.Image.new_from_icon_name("audio-volume-high-symbolic")
        right.append(self.vol_icon)
        self.vol = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, draw_value=False, width_request=110)
        self.vol.set_range(0, 1)
        self.vol.set_increments(0.05, 0.1)
        self.vol.set_value(p.volume)
        self.vol.connect("value-changed", lambda s: p.set_volume(s.get_value()))
        right.append(self.vol)
        self.append(right)

        p.connect("track-changed", lambda *_: self._update_track())
        p.connect("state-changed", lambda *_: self._update_state())
        p.connect("options-changed", lambda *_: self._update_options())
        p.connect("cast-changed", lambda *_: (self._update_cast(), self._update_track()))
        GLib.timeout_add(500, self._tick)
        self._update_track()
        self._update_state()
        self._update_options()
        self._update_cast()

    def _update_cast(self):
        cast = self.player.cast
        (self.cast_btn.add_css_class if cast else self.cast_btn.remove_css_class)("accent")
        self.cast_btn.set_tooltip_text(f"Casting to {cast.name}" if cast else "Cast to a Chromecast")

    def _go_album(self):
        t = self.player.current
        if t and not self.player.station:
            self.win.show_album(t.album_key)

    def _update_track(self):
        p = self.player
        if p.station:
            st = p.station
            self.cover.set_ref(st.favicon)
            self.title.set_label(p.radio_title or st.name)
            self.sub.set_label(st.name if p.radio_title else "Internet radio")
            self.quality.set_label(f"Casting to {p.cast.name}" if p.cast else (st.quality_label() or "Live"))
            self.elapsed.set_label("LIVE")
            self.total.set_label("")
        elif p.current:
            t = p.current
            self.cover.set_ref(t.art)
            self.title.set_label(t.title)
            self.sub.set_label(f"{t.artist} — {t.album}")
            self.quality.set_label(f"Casting to {p.cast.name}" if p.cast else t.quality())
        else:
            self.cover.set_ref(None)
            self.title.set_label("Nothing playing")
            self.sub.set_label("")
            self.quality.set_label("")
            self.elapsed.set_label("0:00")
            self.total.set_label("0:00")
            self.scale.set_value(0)
        live = p.station is not None
        for w in (self.prev, self.next, self.shuffle, self.repeat):
            w.set_sensitive(not live)
        self.scale.set_sensitive(not live and p.current is not None)
        self.set_sensitive(True)
        title = p.radio_title or (p.station.name if p.station else (p.current.title if p.current else None))
        self.win.set_title(f"{title} — Džuboks" if title else "Džuboks")

    def _update_state(self):
        playing = self.player.state == PLAYING
        self.play.set_icon_name("media-playback-pause-symbolic" if playing else "media-playback-start-symbolic")

    def _update_options(self):
        p = self.player
        with self.shuffle.handler_block(self._sh_handler):
            self.shuffle.set_active(p.shuffle)
        icon = {"off": "media-playlist-repeat-symbolic", "all": "media-playlist-repeat-symbolic",
                "one": "media-playlist-repeat-song-symbolic"}[p.repeat]
        self.repeat.set_icon_name(icon)
        self.repeat.set_tooltip_text({"off": "Repeat: off", "all": "Repeat: all", "one": "Repeat: one"}[p.repeat])
        (self.repeat.remove_css_class if p.repeat == "off" else self.repeat.add_css_class)("accent")
        if abs(self.vol.get_value() - p.volume) > 0.001:
            self.vol.set_value(p.volume)
        v = p.volume
        self.vol_icon.set_from_icon_name("audio-volume-muted-symbolic" if v == 0 else
                                         "audio-volume-low-symbolic" if v < 0.34 else
                                         "audio-volume-medium-symbolic" if v < 0.67 else
                                         "audio-volume-high-symbolic")

    def _tick(self):
        p = self.player
        if p.station or p.current is None:
            return True
        dur = p.duration_ms()
        pos = p.position_ms()
        if dur > 0:
            self.scale.set_range(0, dur)
            self.scale.set_value(min(pos, dur))
        self.elapsed.set_label(fmt_time(pos))
        self.total.set_label(fmt_time(dur) if dur else "")
        return True

    def _on_seek(self, _scale, _scroll, value):
        self.player.seek(int(value))
        return False


class QueuePopover(Gtk.Popover):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.player = win.ctx.player
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=420)
        head = Gtk.Box(spacing=6)
        self.label = Gtk.Label(xalign=0, hexpand=True)
        self.label.add_css_class("heading")
        head.append(self.label)
        head.append(icon_button("edit-clear-all-symbolic", "Clear queue", self.player.clear_queue))
        box.append(head)
        self.lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.lb.add_css_class("navigation-sidebar")
        self.lb.connect("row-activated", lambda _l, row: (self.player.jump(row.index), self.popdown()))
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=420,
                                max_content_height=520, propagate_natural_height=True)
        sw.set_child(self.lb)
        box.append(sw)
        self.set_child(box)
        self.connect("show", lambda *_: self._render())

    def _render(self):
        p = self.player
        while (r := self.lb.get_first_child()) is not None:
            self.lb.remove(r)
        self.label.set_label(f"Queue · {len(p.queue)}")
        start = max(0, p.index - 20)
        current_row = None
        for i, t in enumerate(p.queue[start:start + 300], start):
            row = Gtk.ListBoxRow()
            row.index = i
            b = Gtk.Box(spacing=8, margin_top=4, margin_bottom=4)
            ico = Gtk.Image()
            if i == p.index:
                ico.set_from_icon_name("media-playback-start-symbolic")
            ico.set_size_request(16, -1)
            b.append(ico)
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            tl = Gtk.Label(label=t.title, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            if i == p.index:
                tl.add_css_class("heading")
            sl = Gtk.Label(label=t.artist, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            sl.add_css_class("dim-label")
            sl.add_css_class("caption")
            col.append(tl)
            col.append(sl)
            b.append(col)
            if i != p.index:
                rm = icon_button("list-remove-symbolic", "Remove", lambda i=i: (p.remove_at(i), self._render()))
                b.append(rm)
            row.set_child(b)
            self.lb.append(row)
            if i == p.index:
                current_row = row
        if current_row is not None:
            GLib.idle_add(lambda: (current_row.grab_focus(), False)[1])


class CastPopover(Gtk.Popover):
    """Chromecasts found on the network; pick one to move playback there."""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.ctx = win.ctx
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, width_request=320,
                           margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        self.set_child(self.box)
        self._connecting = None
        self.connect("show", lambda *_: self._render())
        self.ctx.cast.listeners.append(lambda: GLib.idle_add(self._refresh_if_open))

    def _refresh_if_open(self):
        if self.get_visible():
            self._render()
        return False

    def _render(self):
        from ..cast import INSTALL_HINT
        while (c := self.box.get_first_child()) is not None:
            self.box.remove(c)
        title = Gtk.Label(label="Play on", xalign=0)
        title.add_css_class("heading")
        self.box.append(title)
        cm = self.ctx.cast
        if not cm.available:
            lbl = Gtk.Label(label="Chromecast support needs the pychromecast library:", xalign=0, wrap=True)
            self.box.append(lbl)
            cmd = Gtk.Label(label=INSTALL_HINT, xalign=0, wrap=True, selectable=True)
            cmd.add_css_class("monospace")
            self.box.append(cmd)
            self.box.append(Gtk.Label(label="Then restart Džuboks.", xalign=0))
            return
        cm.start_discovery()
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class("boxed-list")
        cur = self.ctx.player.cast
        here = Adw.ActionRow(title="This computer", activatable=True)
        here.add_prefix(Gtk.Image.new_from_icon_name("computer-symbolic"))
        if cur is None:
            here.add_suffix(Gtk.Image.new_from_icon_name("object-select-symbolic"))
        here.connect("activated", lambda *_: (self.ctx.player.stop_cast(), self.popdown()))
        lb.append(here)
        for d in cm.device_list():
            row = Adw.ActionRow(title=GLib.markup_escape_text(d.name),
                                subtitle=GLib.markup_escape_text("Speaker group" if d.is_group else d.model),
                                activatable=True)
            row.add_prefix(Gtk.Image.new_from_icon_name(
                "audio-speakers-symbolic" if d.is_group or "audio" in d.model.lower() else "video-display-symbolic"))
            if cur is not None and cur.device.uuid == d.uuid:
                row.add_suffix(Gtk.Image.new_from_icon_name("object-select-symbolic"))
            elif self._connecting == d.uuid:
                row.add_suffix(Gtk.Spinner(spinning=True))
            row.connect("activated", lambda _r, d=d: self._connect(d))
            lb.append(row)
        self.box.append(lb)
        if not cm.device_list():
            hint = Gtk.Box(spacing=8)
            hint.append(Gtk.Spinner(spinning=True))
            lbl = Gtk.Label(label="Looking for Chromecasts on your network…", xalign=0, wrap=True)
            lbl.add_css_class("dim-label")
            hint.append(lbl)
            self.box.append(hint)

    def _connect(self, d):
        from .common import run_async
        p = self.ctx.player
        if p.cast is not None and p.cast.device.uuid == d.uuid:
            self.popdown()
            return
        self._connecting = d.uuid
        self._render()

        def done(session):
            self._connecting = None
            p.start_cast(session)
            self.popdown()
            self.win.toast(f"Casting to {d.name}")

        def fail(e):
            self._connecting = None
            self._render()
            self.win.toast(f"Couldn't connect to {d.name}: {e}")
        run_async(lambda: self.ctx.cast.connect(d.uuid, p.on_cast_status), done, fail)
