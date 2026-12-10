"""Offline page: downloaded songs, progress, storage."""
from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from .common import fmt_bytes, run_async
from .pages import TrackList, pill


class DownloadsPage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="Downloads", tag="downloads")
        self.win = win
        self.ctx = win.ctx
        self.stack = Gtk.Stack()
        self.stack.add_named(Adw.StatusPage(
            icon_name="folder-download-symbolic", title="Nothing downloaded",
            description="Download albums, folders or songs to play them without internet."), "empty")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bar = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=8, margin_bottom=4)
        self.summary = Gtk.Label(xalign=0, hexpand=True)
        self.summary.add_css_class("dim-label")
        bar.append(self.summary)
        bar.append(pill("Play all", "media-playback-start-symbolic", self._play_all, True))
        self.retry = pill("Retry failed", "view-refresh-symbolic", self.ctx.downloads.retry_failed)
        bar.append(self.retry)
        box.append(bar)
        self.progress = Gtk.ProgressBar(margin_start=12, margin_end=12, show_text=True, visible=False)
        box.append(self.progress)
        self.list = TrackList(self.ctx, show_art=True, show_number=False,
                              subtitle=lambda t: self._sub(t))
        box.append(self.list)
        self.stack.add_named(box, "list")
        self.set_child(self.stack)
        self._dirty = True
        self.connect("map", lambda *_: self.reload())

    def _sub(self, t):
        st = self.ctx.downloads.states.get(t.id)
        base = f"{t.artist} · {t.album}"
        if st == "downloading":
            p = self.ctx.downloads.progress.get(t.id)
            return f"Downloading{f' {p:.0%}' if p else '…'} · {base}"
        if st == "queued":
            return f"Waiting · {base}"
        if st == "failed":
            return f"Failed · {base}"
        return base

    def _play_all(self):
        tracks = [t for t in self.list.tracks() if self.ctx.downloads.is_downloaded(t.id)]
        self.ctx.player.play_tracks(tracks, 0)

    def on_change(self, _tid):
        # Progress ticks arrive often; reload at most once a second, and only while visible.
        if not self.get_mapped() or getattr(self, "_pending", False):
            return
        self._pending = True

        def fire():
            self._pending = False
            if self.get_mapped():
                self.reload()
            return False
        GLib.timeout_add(1000, fire)

    def reload(self):
        dl = self.ctx.downloads
        ids = list(dl.states.keys())

        def done(res):
            tracks, usage = res
            self.stack.set_visible_child_name("list" if tracks else "empty")
            self.list.set_tracks(tracks)
            n_done = sum(1 for t in tracks if dl.states.get(t.id) == "done")
            failed = sum(1 for t in tracks if dl.states.get(t.id) == "failed")
            pending = len(tracks) - n_done - failed
            self.summary.set_label(f"{n_done} songs offline · {fmt_bytes(usage)}"
                                   + (f" · {failed} failed" if failed else ""))
            self.retry.set_visible(failed > 0)
            self.progress.set_visible(pending > 0)
            if pending:
                self.progress.set_fraction(n_done / max(1, len(tracks) - failed))
                self.progress.set_text(f"{pending} left")
        run_async(lambda: (self.ctx.library.tracks_by_ids(ids), dl.usage()), done)
