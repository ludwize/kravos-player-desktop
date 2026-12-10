"""Library pages: albums, artists, songs, folders, album/artist detail, and the shared track list."""
from __future__ import annotations

import weakref
from typing import Callable, Optional

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from ..library import Album, Artist, Folder, Track
from .common import Cover, Item, fmt_time, fold, icon_button, run_async, scrolled


def track_key(t: Track) -> str:
    return f"{t.title} {t.artist} {t.album} {t.album_artist}"


def track_menu(t: Track, downloaded: bool) -> Gio.Menu:
    m = Gio.Menu()
    sec = Gio.Menu()
    for label, action in (("Play next", "win.play-next"), ("Add to queue", "win.enqueue")):
        it = Gio.MenuItem.new(label, None)
        it.set_action_and_target_value(action, GLib.Variant("s", t.id))
        sec.append_item(it)
    m.append_section(None, sec)
    sec = Gio.Menu()
    it = Gio.MenuItem.new("Remove download" if downloaded else "Download", None)
    it.set_action_and_target_value("win.remove-download" if downloaded else "win.download", GLib.Variant("s", t.id))
    sec.append_item(it)
    m.append_section(None, sec)
    sec = Gio.Menu()
    for label, action, val in (("Go to album", "win.go-album", t.album_key),
                               ("Go to artist", "win.go-artist", t.album_artist)):
        it = Gio.MenuItem.new(label, None)
        it.set_action_and_target_value(action, GLib.Variant("s", val))
        sec.append_item(it)
    m.append_section(None, sec)
    return m


class TrackRow(Gtk.Box):
    def __init__(self, show_art: bool, show_number: bool):
        super().__init__(spacing=12)
        self.add_css_class("track-row")
        self.track: Optional[Track] = None
        self.show_art = show_art
        self.num = Gtk.Label(width_chars=3, xalign=1)
        self.num.add_css_class("numeric-dim")
        self.cover = Cover(40)
        self.playing_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
        self.playing_icon.add_css_class("accent")
        lead = Gtk.Stack()
        lead.set_hhomogeneous(True)
        lead.add_named(self.cover if show_art else self.num, "lead")
        lead.add_named(self.playing_icon, "playing")
        self.lead = lead
        if show_art or show_number:
            self.append(lead)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("title")
        self.sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.sub.add_css_class("dim-label")
        self.sub.add_css_class("caption")
        box.append(self.title)
        box.append(self.sub)
        self.append(box)
        self.offline = Gtk.Image.new_from_icon_name("folder-download-symbolic")
        self.offline.set_tooltip_text("Downloaded")
        self.offline.add_css_class("dim-label")
        self.append(self.offline)
        self.dur = Gtk.Label()
        self.dur.add_css_class("numeric-dim")
        self.append(self.dur)
        self.menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER)
        self.menu.add_css_class("flat")
        self.append(self.menu)

    def bind(self, t: Track, ctx, subtitle: str):
        self.track = t
        self.num.set_label(str(t.track_no) if t.track_no else "")
        if self.show_art:
            self.cover.set_ref(t.art)
        self.title.set_label(t.title)
        self.sub.set_label(subtitle)
        self.sub.set_visible(bool(subtitle))
        self.dur.set_label(fmt_time(t.duration_ms) if t.duration_ms else "")
        self.refresh(ctx)

    def refresh(self, ctx):
        t = self.track
        if t is None:
            return
        cur = ctx.player.current
        playing = cur is not None and cur.id == t.id and ctx.player.station is None
        self.lead.set_visible_child_name("playing" if playing else "lead")
        (self.add_css_class if playing else self.remove_css_class)("playing")
        state = ctx.downloads.states.get(t.id)
        self.offline.set_visible(state in ("done", "downloading", "queued"))
        self.offline.set_from_icon_name("folder-download-symbolic" if state == "done" else "content-loading-symbolic")
        self.menu.set_menu_model(track_menu(t, state == "done"))


class TrackList(Gtk.Box):
    """Virtualized list of tracks; double-click / Enter plays the (filtered) list from that row."""

    def __init__(self, ctx, show_art=False, show_number=True, subtitle: Callable[[Track], str] = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        self.ctx = ctx
        self.subtitle = subtitle or (lambda t: t.artist)
        self.store = Gio.ListStore(item_type=Item)
        self._query = ""
        self.filter = Gtk.CustomFilter.new(self._match)
        self.model = Gtk.FilterListModel(model=self.store, filter=self.filter)
        sel = Gtk.NoSelection(model=self.model)
        fac = Gtk.SignalListItemFactory()
        self._rows: set[TrackRow] = set()

        def setup(_f, li):
            row = TrackRow(show_art, show_number)
            li.set_child(row)

        def bind(_f, li):
            row = li.get_child()
            t = li.get_item().obj
            row.bind(t, ctx, self.subtitle(t))
            self._rows.add(row)

        def unbind(_f, li):
            self._rows.discard(li.get_child())

        fac.connect("setup", setup)
        fac.connect("bind", bind)
        fac.connect("unbind", unbind)
        self.view = Gtk.ListView(model=sel, factory=fac, single_click_activate=False)
        self.view.add_css_class("rich-list")
        self.view.connect("activate", self._activate)
        self.append(scrolled(self.view))
        # Weak references: pages come and go, the player and download manager stay.
        ref = weakref.ref(self)

        def on_track(*_):
            s = ref()
            if s is not None:
                s.refresh_rows()

        def on_dl(tid):
            s = ref()
            if s is None:
                return False
            s._on_download(tid)
            return True
        ctx.player.connect("track-changed", on_track)
        ctx.downloads_changed.append(on_dl)

    def _on_download(self, tid):
        for r in list(self._rows):
            if r.track and r.track.id == tid:
                r.refresh(self.ctx)

    def refresh_rows(self):
        for r in list(self._rows):
            r.refresh(self.ctx)

    def set_tracks(self, tracks: list[Track]):
        self.store.splice(0, self.store.get_n_items(), [Item(t, fold(track_key(t))) for t in tracks])

    def tracks(self) -> list[Track]:
        return [self.model.get_item(i).obj for i in range(self.model.get_n_items())]

    def _match(self, item) -> bool:
        return not self._query or all(w in item.key for w in self._query.split())

    def set_query(self, q: str):
        self._query = fold(q.strip())
        self.filter.changed(Gtk.FilterChange.DIFFERENT)

    def _activate(self, _view, pos):
        self.ctx.player.play_tracks(self.tracks(), pos)


# ---------------------------------------------------------------------- albums

class AlbumCell(Gtk.Box):
    SIZE = 168

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("album-cell")
        self.cover = Cover(self.SIZE, radius="cover-large")
        self.append(self.cover)
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=18)
        self.title.add_css_class("title")
        self.sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=18)
        self.sub.add_css_class("dim-label")
        self.sub.add_css_class("caption")
        self.append(self.title)
        self.append(self.sub)

    def bind(self, a: Album, subtitle: str):
        self.cover.set_ref(a.art)
        self.title.set_label(a.title)
        self.title.set_tooltip_text(a.title)
        self.sub.set_label(subtitle)


def album_grid(on_open: Callable[[Album], None], subtitle=lambda a: a.artist):
    store = Gio.ListStore(item_type=Item)
    flt_state = {"q": ""}
    flt = Gtk.CustomFilter.new(lambda it: not flt_state["q"] or all(w in it.key for w in flt_state["q"].split()))
    model = Gtk.FilterListModel(model=store, filter=flt)
    fac = Gtk.SignalListItemFactory()
    fac.connect("setup", lambda _f, li: li.set_child(AlbumCell()))
    fac.connect("bind", lambda _f, li: li.get_child().bind(li.get_item().obj, subtitle(li.get_item().obj)))
    grid = Gtk.GridView(model=Gtk.NoSelection(model=model), factory=fac, max_columns=12, min_columns=2,
                        single_click_activate=True)
    grid.connect("activate", lambda _g, pos: on_open(model.get_item(pos).obj))

    def set_query(q):
        flt_state["q"] = fold(q.strip())
        flt.changed(Gtk.FilterChange.DIFFERENT)
    grid.set_query = set_query
    grid.store = store
    return grid


class AlbumsPage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="Albums", tag="albums")
        self.win = win
        self.grid = album_grid(win.show_album_obj)
        self.empty = Adw.StatusPage(icon_name="media-optical-cd-audio-symbolic", title="No albums yet",
                                    description="Choose music folders in Preferences, then scan the library.")
        self.stack = Gtk.Stack()
        self.stack.add_named(scrolled(self.grid), "grid")
        self.stack.add_named(self.empty, "empty")
        self.set_child(self.stack)

    def reload(self):
        def done(albums):
            self.grid.store.splice(0, self.grid.store.get_n_items(),
                                   [Item(a, fold(f"{a.title} {a.artist}")) for a in albums])
            self.stack.set_visible_child_name("grid" if albums else "empty")
        run_async(self.win.ctx.library.albums, done)

    def set_query(self, q):
        self.grid.set_query(q)


def detail_header(cover_ref: Optional[str], title: str, subtitle: str, info: str,
                  buttons: list[Gtk.Widget], round_cover=False) -> Gtk.Widget:
    box = Gtk.Box(spacing=24, margin_top=18, margin_bottom=12, margin_start=18, margin_end=18)
    cover = Cover(160, icon="avatar-default-symbolic" if round_cover else "folder-music-symbolic",
                  radius="cover-round" if round_cover else "cover-large")
    cover.set_ref(cover_ref)
    box.append(cover)
    col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER, hexpand=True)
    t = Gtk.Label(label=title, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
    t.add_css_class("title-1")
    col.append(t)
    if subtitle:
        s = Gtk.Label(label=subtitle, xalign=0, wrap=True)
        s.add_css_class("title-4")
        col.append(s)
    if info:
        i = Gtk.Label(label=info, xalign=0, wrap=True)
        i.add_css_class("dim-label")
        col.append(i)
    bb = Gtk.Box(spacing=8, margin_top=8)
    for b in buttons:
        bb.append(b)
    col.append(bb)
    box.append(col)
    return box


def pill(label: str, icon: str, cb, suggested=False) -> Gtk.Button:
    content = Adw.ButtonContent(label=label, icon_name=icon)
    b = Gtk.Button(child=content)
    b.add_css_class("pill")
    if suggested:
        b.add_css_class("suggested-action")
    b.connect("clicked", lambda *_: cb())
    return b


class AlbumDetail(Adw.NavigationPage):
    def __init__(self, win, album: Album):
        super().__init__(title=album.title, tag=f"album:{album.key}")
        self.win = win
        ctx = win.ctx
        tracks = ctx.library.album_tracks(album.key)
        self.tracks = tracks
        total = sum(t.duration_ms for t in tracks)
        discs = len({t.disc_no for t in tracks}) > 1
        info = " · ".join(x for x in [
            str(album.year) if album.year else "",
            f"{len(tracks)} songs", fmt_time(total) if total else "",
            tracks[0].quality() if tracks else ""] if x)
        dl_all = all(ctx.downloads.is_downloaded(t.id) for t in tracks)
        self.dl_button = pill("Remove download" if dl_all else "Download", "folder-download-symbolic",
                              self._toggle_download)
        header = detail_header(album.art, album.title, "", info, [
            pill("Play", "media-playback-start-symbolic", lambda: ctx.player.play_tracks(tracks, 0), True),
            pill("Shuffle", "media-playlist-shuffle-symbolic", lambda: ctx.player.play_tracks(tracks, 0, shuffle=True)),
            icon_button("list-add-symbolic", "Add to queue", lambda: ctx.player.enqueue(tracks), flat=False),
            self.dl_button,
        ])
        link = Gtk.LinkButton(label=album.artist, halign=Gtk.Align.START)
        link.connect("activate-link", lambda *_: (win.show_artist(album.artist), True)[1])
        header.get_last_child().insert_child_after(link, header.get_last_child().get_first_child())

        def sub(t: Track):
            parts = []
            if discs:
                parts.append(f"Disc {t.disc_no}")
            if t.artist != album.artist:
                parts.append(t.artist)
            return " · ".join(parts)
        self.list = TrackList(ctx, show_art=False, show_number=True, subtitle=sub)
        self.list.set_tracks(tracks)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(header)
        box.append(Gtk.Separator())
        box.append(self.list)
        self.set_child(box)

    def _toggle_download(self):
        ctx = self.win.ctx
        if all(ctx.downloads.is_downloaded(t.id) for t in self.tracks):
            ctx.downloads.remove([t.id for t in self.tracks])
            self.dl_button.get_child().set_label("Download")
        else:
            ctx.downloads.add(self.tracks)
            self.dl_button.get_child().set_label("Remove download")
            self.win.toast(f"Downloading {len(self.tracks)} songs for offline listening")


# ---------------------------------------------------------------------- artists

class ArtistsPage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="Artists", tag="artists")
        self.win = win
        self.store = Gio.ListStore(item_type=Item)
        self._q = ""
        self.flt = Gtk.CustomFilter.new(lambda it: not self._q or all(w in it.key for w in self._q.split()))
        model = Gtk.FilterListModel(model=self.store, filter=self.flt)
        fac = Gtk.SignalListItemFactory()

        def setup(_f, li):
            row = Gtk.Box(spacing=12)
            row.add_css_class("track-row")
            cover = Cover(48, icon="avatar-default-symbolic", radius="cover-round")
            row.append(cover)
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
            n = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
            n.add_css_class("title")
            s = Gtk.Label(xalign=0)
            s.add_css_class("dim-label")
            s.add_css_class("caption")
            col.append(n)
            col.append(s)
            row.append(col)
            row.parts = (cover, n, s)
            li.set_child(row)

        def bind(_f, li):
            a: Artist = li.get_item().obj
            cover, n, s = li.get_child().parts
            cover.set_ref(a.art)
            n.set_label(a.name)
            s.set_label(f"{a.album_count} album{'s' if a.album_count != 1 else ''} · {a.track_count} songs")
        fac.connect("setup", setup)
        fac.connect("bind", bind)
        view = Gtk.ListView(model=Gtk.NoSelection(model=model), factory=fac, single_click_activate=True)
        view.add_css_class("rich-list")
        view.connect("activate", lambda _v, pos: win.show_artist(model.get_item(pos).obj.name))
        self.set_child(scrolled(view))

    def reload(self):
        run_async(self.win.ctx.library.artists,
                  lambda arts: self.store.splice(0, self.store.get_n_items(), [Item(a, fold(a.name)) for a in arts]))

    def set_query(self, q):
        self._q = fold(q.strip())
        self.flt.changed(Gtk.FilterChange.DIFFERENT)


class ArtistDetail(Adw.NavigationPage):
    def __init__(self, win, name: str):
        super().__init__(title=name, tag=f"artist:{name}")
        ctx = win.ctx
        albums = ctx.library.artist_albums(name)
        tracks_fn = lambda: ctx.library.artist_tracks(name)  # noqa: E731
        n_tracks = sum(a.track_count for a in albums)
        header = detail_header(albums[0].art if albums else None, name, "",
                               f"{len(albums)} albums · {n_tracks} songs", [
                                   pill("Play", "media-playback-start-symbolic",
                                        lambda: ctx.player.play_tracks(tracks_fn(), 0), True),
                                   pill("Shuffle", "media-playlist-shuffle-symbolic",
                                        lambda: ctx.player.play_tracks(tracks_fn(), 0, shuffle=True)),
                               ], round_cover=True)
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, max_children_per_line=10,
                           margin_start=12, margin_end=12, activate_on_single_click=True, valign=Gtk.Align.START)
        for a in albums:
            cell = AlbumCell()
            cell.bind(a, str(a.year) if a.year else f"{a.track_count} songs")
            cell.album = a
            flow.append(cell)
        flow.connect("child-activated", lambda _f, child: win.show_album_obj(child.get_child().album))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(header)
        box.append(flow)
        self.set_child(scrolled(box))


# ---------------------------------------------------------------------- songs

class SongsPage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="Songs", tag="songs")
        self.win = win
        self.list = TrackList(win.ctx, show_art=True, show_number=False,
                              subtitle=lambda t: f"{t.artist} · {t.album}")
        bar = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=8, margin_bottom=4)
        self.count = Gtk.Label(xalign=0, hexpand=True)
        self.count.add_css_class("dim-label")
        bar.append(self.count)
        bar.append(pill("Shuffle all", "media-playlist-shuffle-symbolic",
                        lambda: win.ctx.player.play_tracks(self.list.tracks(), 0, shuffle=True), True))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(bar)
        box.append(self.list)
        self.set_child(box)
        self.list.model.connect("items-changed", lambda *_: self._count())

    def _count(self):
        self.count.set_label(f"{self.list.model.get_n_items()} songs")

    def reload(self):
        run_async(self.win.ctx.library.songs, self.list.set_tracks)

    def set_query(self, q):
        self.list.set_query(q)


# ---------------------------------------------------------------------- folders

class FolderPage(Adw.NavigationPage):
    def __init__(self, win, folder: Optional[Folder]):
        super().__init__(title=folder.name if folder else "Folders", tag=f"folder:{folder.id if folder else ''}")
        self.win = win
        self.folder = folder
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(self.box)
        if folder is not None:
            self.reload()

    def reload(self):
        ctx = self.win.ctx
        fid = self.folder.id if self.folder else None
        run_async(lambda: (ctx.library.child_folders(fid), ctx.library.folder_tracks(fid) if fid else []),
                  self._show)

    def _show(self, res):
        folders, tracks = res
        while (c := self.box.get_first_child()) is not None:
            self.box.remove(c)
        if not folders and not tracks:
            self.box.append(Adw.StatusPage(icon_name="folder-symbolic", title="Empty folder", vexpand=True))
            return
        if folders:
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, margin_start=12, margin_end=12,
                             margin_top=12, margin_bottom=12)
            lb.add_css_class("boxed-list")
            for f in folders:
                row = Adw.ActionRow(title=GLib.markup_escape_text(f.name), activatable=True,
                                    subtitle=f"{f.track_count} songs" if f.track_count else "")
                row.add_prefix(Gtk.Image.new_from_icon_name("folder-symbolic"))
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
                row.connect("activated", lambda _r, f=f: self.win.folders_nav.push(FolderPage(self.win, f)))
                lb.append(row)
            if tracks:
                self.box.append(lb)
            else:
                self.box.append(scrolled(Adw.Clamp(child=lb, maximum_size=900)))
        if tracks:
            bar = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=8)
            bar.append(pill("Play", "media-playback-start-symbolic",
                            lambda: self.win.ctx.player.play_tracks(tracks, 0), True))
            bar.append(pill("Download", "folder-download-symbolic", lambda: (
                self.win.ctx.downloads.add(tracks), self.win.toast(f"Downloading {len(tracks)} songs"))))
            self.box.append(bar)
            tl = TrackList(self.win.ctx, show_art=False, show_number=True, subtitle=lambda t: t.artist)
            tl.set_tracks(tracks)
            self.box.append(tl)
