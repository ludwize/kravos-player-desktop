"""Main window."""
from __future__ import annotations

from typing import Callable, Optional

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from ..config import APP_NAME
from ..scanner import ScanState
from .common import run_async, toast
from .downloads_page import DownloadsPage
from .pages import AlbumDetail, AlbumsPage, ArtistDetail, ArtistsPage, FolderPage, SongsPage
from .playerbar import PlayerBar
from .prefs import Preferences
from .radio_page import RadioPage
from .setup import DrivePicker, SetupPage

SEARCHABLE = ("albums", "artists", "songs")


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, ctx):
        super().__init__(application=app, title=APP_NAME)
        self.ctx = ctx
        w = ctx.settings["window"] or {}
        self.set_default_size(w.get("width", 1100), w.get("height", 760))
        if w.get("maximized"):
            self.maximize()
        self.set_size_request(760, 520)

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        self.root = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.toasts.set_child(self.root)

        # --- setup
        setup_tv = Adw.ToolbarView()
        setup_tv.add_top_bar(Adw.HeaderBar(show_title=False))
        self.setup = SetupPage(self)
        setup_tv.set_content(self.setup)
        self.root.add_named(setup_tv, "setup")

        # --- main
        self.views = Adw.ViewStack()
        self.albums = AlbumsPage(self)
        self.artists = ArtistsPage(self)
        self.songs = SongsPage(self)
        self.folders_root = FolderPage(self, None)
        self.radio = RadioPage(self)
        self.downloads = DownloadsPage(self)
        self.navs: dict[str, Adw.NavigationView] = {}
        for name, title, icon, page in (
                ("albums", "Albums", "media-optical-cd-audio-symbolic", self.albums),
                ("artists", "Artists", "system-users-symbolic", self.artists),
                ("songs", "Songs", "audio-x-generic-symbolic", self.songs),
                ("folders", "Folders", "folder-symbolic", self.folders_root),
                ("radio", "Radio", "network-wireless-symbolic", self.radio),
                ("downloads", "Downloads", "folder-download-symbolic", self.downloads)):
            nav = Adw.NavigationView()
            nav.add(page)
            self.navs[name] = nav
            self.views.add_titled_with_icon(nav, name, title, icon)
        self.folders_nav = self.navs["folders"]
        self.views.connect("notify::visible-child-name", lambda *_: self._tab_changed())

        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        switcher = Adw.ViewSwitcher(stack=self.views, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        self.search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text="Search (Ctrl+F)")
        header.pack_start(self.search_btn)
        menu = Gio.Menu()
        s1 = Gio.Menu()
        s1.append("Scan Library", "app.scan")
        s1.append("Preferences", "app.preferences")
        menu.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append("Check for Updates", "app.check-update")
        s2.append("Keyboard Shortcuts", "app.shortcuts")
        s2.append(f"About {APP_NAME}", "app.about")
        menu.append_section(None, s2)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                       tooltip_text="Main menu"))
        tv.add_top_bar(header)

        self.search_bar = Gtk.SearchBar()
        self.search = Gtk.SearchEntry(placeholder_text="Search albums, artists, songs", width_request=420)
        self.search_bar.set_child(self.search)
        self.search_bar.connect_entry(self.search)
        self.search_btn.bind_property("active", self.search_bar, "search-mode-enabled",
                                      GObject.BindingFlags.BIDIRECTIONAL)
        self.search.connect("search-changed", lambda *_: self._search())
        tv.add_top_bar(self.search_bar)

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", lambda *_: self._banner_action())
        self._banner_kind = None
        tv.add_top_bar(self.banner)

        tv.set_content(self.views)
        self.playerbar = PlayerBar(self)
        tv.add_bottom_bar(self.playerbar)
        self.root.add_named(tv, "main")

        self._install_actions()
        ctx.scanner.listeners.append(lambda st: GLib.idle_add(self._scan_state, st))
        ctx.auth.listeners.append(lambda: GLib.idle_add(self._auth_changed))
        ctx.player.connect("error", lambda _p, msg: self.toast(msg))
        ctx.downloads_changed.append(self.downloads.on_change)
        self.connect("close-request", self._on_close)
        self.refresh_setup()
        self.reload_library()

    # ------------------------------------------------------------------ helpers

    def toast(self, text: str, button: Optional[str] = None, action: Optional[Callable] = None):
        toast(self.toasts, text, button, action)

    def refresh_setup(self):
        ctx = self.ctx
        has_library = ctx.library.track_count() > 0
        ready = ctx.auth.has_client and ctx.auth.connected and bool(ctx.settings["roots"])
        if ready or has_library:
            self.root.set_visible_child_name("main")
        else:
            self.setup.refresh()
            self.root.set_visible_child_name("setup")
        if has_library and (not ctx.auth.connected or ctx.auth.needs_reauth):
            self._show_banner("reauth", "Google Drive is not connected — only downloaded songs can play",
                              "Sign in")
        elif self._banner_kind == "reauth":
            self._hide_banner()

    def refresh_setup_force(self):
        """Show the setup screen even when a library exists (e.g. to enter an OAuth client)."""
        self.setup.refresh()
        self.root.set_visible_child_name("setup")

    def reload_library(self):
        self.albums.reload()
        self.artists.reload()
        self.songs.reload()
        self.folders_root.reload()

    def _tab_changed(self):
        name = self.views.get_visible_child_name()
        if self.search.get_text() and name in SEARCHABLE:
            self._apply_search(name)

    def _search(self):
        name = self.views.get_visible_child_name()
        if name not in SEARCHABLE and self.search.get_text():
            self.views.set_visible_child_name("songs")
            name = "songs"
        for n in SEARCHABLE:
            self._apply_search(n)

    def _apply_search(self, name):
        q = self.search.get_text()
        {"albums": self.albums, "artists": self.artists, "songs": self.songs}[name].set_query(q)
        nav = self.navs[name]
        if q and nav.get_visible_page() is not nav.find_page(name):
            nav.pop_to_tag(name)

    # ------------------------------------------------------------------ navigation

    def show_album_obj(self, album):
        self.views.set_visible_child_name("albums")
        nav = self.navs["albums"]
        nav.pop_to_tag("albums")
        nav.push(AlbumDetail(self, album))

    def show_album(self, key: str):
        a = self.ctx.library.album(key)
        if a:
            self.show_album_obj(a)

    def show_artist(self, name: str):
        self.views.set_visible_child_name("artists")
        nav = self.navs["artists"]
        nav.pop_to_tag("artists")
        nav.push(ArtistDetail(self, name))

    # ------------------------------------------------------------------ actions

    def _install_actions(self):
        lib = self.ctx.library
        p = self.ctx.player

        def act(name, fn):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            a.connect("activate", lambda _a, v: fn(v.get_string()))
            self.add_action(a)

        def one(tid):
            t = lib.track(tid)
            return [t] if t else []
        act("play-next", lambda tid: (p.play_next(one(tid)), self.toast("Playing next")))
        act("enqueue", lambda tid: (p.enqueue(one(tid)), self.toast("Added to queue")))
        act("download", lambda tid: (self.ctx.downloads.add(one(tid)), self.toast("Downloading for offline")))
        act("remove-download", lambda tid: self.ctx.downloads.remove([tid]))
        act("go-album", self.show_album)
        act("go-artist", self.show_artist)
        for name, fn in (("play-pause", p.play_pause), ("next", p.next), ("previous", p.previous),
                         ("search", lambda: self.search_btn.set_active(not self.search_btn.get_active()))):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_, fn=fn: fn())
            self.add_action(a)

        # Space toggles playback unless a text field or button wants it (bubble phase).
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.BUBBLE)

        def on_key(_c, keyval, _code, state):
            from gi.repository import Gdk
            if keyval == Gdk.KEY_space and not (state & Gdk.ModifierType.CONTROL_MASK):
                focus = self.get_focus()
                if isinstance(focus, (Gtk.Text, Gtk.Editable, Gtk.Button)):
                    return False
                p.play_pause()
                return True
            return False
        keys.connect("key-pressed", on_key)
        self.add_controller(keys)

    def present_preferences(self):
        Preferences(self).present(self)

    def choose_folder(self, after: Optional[Callable] = None):
        if not self.ctx.auth.connected:
            self.toast("Sign in to Google Drive first")
            return

        def picked(fid, name):
            roots = list(self.ctx.settings["roots"] or [])
            if any(r["id"] == fid for r in roots):
                self.toast(f"“{name}” is already in the library")
                return
            roots.append({"id": fid, "name": name})
            self.ctx.settings.set("roots", roots)
            self.root.set_visible_child_name("main")
            self.ctx.scanner.start(False)
            if after:
                after()
        DrivePicker(self, picked).present(self)

    def sign_in(self, button: Optional[Gtk.Button] = None):
        if button:
            button.set_sensitive(False)
            button.set_label("Waiting for the browser…")

        def open_url(url):
            GLib.idle_add(lambda: (Gtk.UriLauncher.new(url).launch(self, None, None), False)[1])

        def work():
            self.ctx.auth.sign_in(open_url)
            acc = self.ctx.drive.about()
            self.ctx.settings.set("account", acc)
            return acc

        def done(acc):
            self.toast(f"Connected as {acc}")
            self.refresh_setup()
            if not self.ctx.settings["roots"]:
                self.choose_folder()

        def fail(e):
            if button:
                button.set_sensitive(True)
                button.set_label("Sign in with Google")
            self.toast(f"Sign-in failed: {e}")
        run_async(work, done, fail)

    # ------------------------------------------------------------------ banner / state

    def _show_banner(self, kind, title, button=None):
        self._banner_kind = kind
        self.banner.set_title(GLib.markup_escape_text(title))
        self.banner.set_button_label(button)
        self.banner.set_revealed(True)

    def show_progress_banner(self, text):
        self._show_banner("update", text)

    def hide_progress_banner(self):
        if self._banner_kind == "update":
            self._hide_banner()

    def _hide_banner(self):
        self._banner_kind = None
        self.banner.set_revealed(False)

    def _banner_action(self):
        if self._banner_kind == "scan":
            self.ctx.scanner.cancel()
        elif self._banner_kind == "reauth":
            if not self.ctx.auth.has_client:
                self.refresh_setup_force()
            else:
                self.sign_in()
        elif self._banner_kind == "error":
            self._hide_banner()

    def _scan_state(self, st: ScanState):
        if st.running:
            text = st.phase
            if st.total:
                text = f"{st.phase} {st.done}/{st.total}"
            self._show_banner("scan", text, "Cancel")
        else:
            if self._banner_kind == "scan":
                self._hide_banner()
            if st.error:
                self._show_banner("error", f"Scan failed: {st.error}", "Dismiss")
                if "connected" in st.error:
                    self.refresh_setup()
            elif st.last_result:
                self.toast(f"Library updated: {st.last_result}")
            self.reload_library()
            self.refresh_setup()
        return False

    def _auth_changed(self):
        self.refresh_setup()
        return False

    def _on_close(self, *_):
        w, h = self.get_default_size()
        self.ctx.settings.set("window", {"width": w, "height": h, "maximized": self.is_maximized()})
        return False


