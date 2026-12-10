"""Application entry point: wires the services together and owns the main window."""
from __future__ import annotations

import logging
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import __version__  # noqa: E402
from .art import ArtStore  # noqa: E402
from .auth import GoogleAuth  # noqa: E402
from .cache import Downloads, StreamCache  # noqa: E402
from .config import APP_ID, APP_NAME, Settings  # noqa: E402
from .drive import Drive  # noqa: E402
from .library import Library  # noqa: E402
from .proxy import Proxy  # noqa: E402
from .radio import RadioApi  # noqa: E402
from .scanner import Scanner  # noqa: E402

log = logging.getLogger("kravos_player")
REPO = "ludwize/kravos-player-desktop"


class Context:
    """All long-lived services, shared by the UI."""

    def __init__(self):
        self.settings = Settings()
        self.auth = GoogleAuth(self.settings)
        self.drive = Drive(self.auth)
        self.library = Library()
        self.art = ArtStore(self.drive)
        self.scanner = Scanner(self.drive, self.library, self.settings, self.art)
        self.stream_cache = StreamCache(self.drive, self.settings)
        self.downloads = Downloads(self.drive, self.library, self.stream_cache)
        self.proxy = Proxy(self.library, self.stream_cache, self.downloads, self.drive)
        self.radio_api = RadioApi()
        from .cast import CAST_PORT, CastManager
        self.cast = CastManager(lambda ip: Proxy(self.library, self.stream_cache, self.downloads, self.drive,
                                                 host=ip, port=CAST_PORT, public_ip=ip, art_store=self.art))
        # UI callbacks for download changes; a callback returning False is dropped.
        self.downloads_changed: list = []
        self.downloads.listeners.append(lambda tid: GLib.idle_add(self._dispatch_download, tid))
        from .player import Player
        self.player = Player(self)

    def _dispatch_download(self, tid):
        keep = []
        for cb in self.downloads_changed:
            try:
                if cb(tid) is not False:
                    keep.append(cb)
            except Exception:
                log.exception("download callback")
                keep.append(cb)
        self.downloads_changed[:] = keep
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.ctx = None
        self.win = None
        self.mpris = None
        self.restart_requested = False
        self._offered = None
        self._updating = False

    def do_startup(self):
        Adw.Application.do_startup(self)
        GLib.set_application_name(APP_NAME)
        # Running from a checkout: let GTK find the icons in data/icons.
        src_icons = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "icons")
        if os.path.isdir(src_icons):
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(src_icons)
        Gtk.Window.set_default_icon_name(APP_ID)
        self.ctx = Context()
        from .ui import common
        common.ART_STORE = self.ctx.art
        css = Gtk.CssProvider()
        css.load_from_string(common.CSS) if hasattr(css, "load_from_string") else css.load_from_data(common.CSS, -1)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._actions()
        try:
            from .mpris import Mpris
            self.mpris = Mpris(self, self.ctx.player, self.ctx.art)
        except Exception as e:
            log.warning("MPRIS unavailable: %s", e)
        self.ctx.player.restore()

    def do_activate(self):
        if self.win is None:
            from .ui.window import MainWindow
            self.win = MainWindow(self, self.ctx)
            if self.ctx.auth.connected and self.ctx.settings["roots"]:
                GLib.timeout_add_seconds(3, self._auto_scan)
            GLib.timeout_add_seconds(8, lambda: (self._check_update(), False)[1])
            GLib.timeout_add_seconds(6 * 3600, self._check_update)
            self.ctx.cast.start_discovery()
        self.win.present()

    def _auto_scan(self):
        # Pick up new music on Drive a few seconds after start (incremental: only changed files are read).
        if not self.ctx.scanner.running:
            self.ctx.scanner.start(False)
        return False

    def _actions(self):
        def add(name, cb, accels=()):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: cb())
            self.add_action(a)
            if accels:
                self.set_accels_for_action(f"app.{name}", list(accels))
        add("quit", self.quit, ["<Ctrl>q"])
        add("preferences", lambda: self.win and self.win.present_preferences(), ["<Ctrl>comma"])
        add("scan", lambda: self.ctx.scanner.start(False), ["<Ctrl>r"])
        add("about", self._about)
        add("shortcuts", self._shortcuts, ["<Ctrl>question"])
        add("check-update", lambda: self._check_update(manual=True))
        self.set_accels_for_action("win.search", ["<Ctrl>f"])
        self.set_accels_for_action("win.next", ["<Ctrl>Right"])
        self.set_accels_for_action("win.previous", ["<Ctrl>Left"])
        self.set_accels_for_action("win.play-pause", ["<Ctrl>p"])

    def _about(self):
        about = Adw.AboutDialog(
            application_name=APP_NAME, application_icon=APP_ID, version=__version__,
            developer_name="Goran Kravos", website=f"https://github.com/{REPO}",
            issue_url=f"https://github.com/{REPO}/issues", license_type=Gtk.License.MIT_X11,
            comments="Your music from Google Drive — MP3 and FLAC, offline downloads, internet radio.")
        about.present(self.win)

    def _shortcuts(self):
        dlg = Adw.AlertDialog(heading="Keyboard Shortcuts", body=(
            "Space — play / pause\nCtrl+→ / Ctrl+← — next / previous\nCtrl+F — search\n"
            "Ctrl+R — scan library\nCtrl+, — preferences\nCtrl+Q — quit"))
        dlg.add_response("ok", "OK")
        dlg.present(self.win)

    # ------------------------------------------------------------------ updates

    def _check_update(self, manual: bool = False):
        from . import updater
        from .ui.common import run_async

        def done(rel):
            if not self.win:
                return
            if rel is None:
                if manual:
                    self.win.toast(f"Džuboks {__version__} is the newest version")
                return
            if not manual and rel.version == self._offered:
                return
            self._offered = rel.version
            if updater.installed_from_rpm():
                self.win.toast(f"Džuboks {rel.version} is available", "Update", lambda: self.update_to(rel))
            else:
                self.win.toast(f"Džuboks {rel.version} is available", "Open",
                               lambda: Gtk.UriLauncher.new(rel.page).launch(self.win, None, None))

        def fail(e):
            if manual and self.win:
                self.win.toast(f"Couldn't check for updates: {e}")
        run_async(updater.available, done, fail)
        return True  # keep the periodic timer

    def update_to(self, rel):
        from . import updater
        from .ui.common import run_async
        win = self.win
        if self._updating:
            return
        self._updating = True
        win.show_progress_banner(f"Downloading Džuboks {rel.version}…")

        def progress(f):
            GLib.idle_add(lambda: (win.show_progress_banner(f"Downloading Džuboks {rel.version}… {f:.0%}"), False)[1])

        def downloaded(path):
            win.show_progress_banner("Installing — enter your password in the system prompt…")
            updater.install(path, installed)

        def installed(ok, msg):
            self._updating = False
            win.hide_progress_banner()
            if ok:
                win.toast(f"Updated to {rel.version}", "Restart", self.restart)
            else:
                win.toast(f"Update not installed: {msg}")

        def fail(e):
            self._updating = False
            win.hide_progress_banner()
            win.toast(f"Update failed: {e}")
        run_async(lambda: updater.download(rel, progress), downloaded, fail)

    def restart(self):
        self.restart_requested = True
        self.quit()

    def do_shutdown(self):
        if self.ctx:
            self.ctx.player.shutdown()
            self.ctx.cast.shutdown()
            self.ctx.settings.save()
            self.ctx.proxy.shutdown()
        Adw.Application.do_shutdown(self)



def main():
    logging.basicConfig(level=logging.DEBUG if os.environ.get("DZUBOKS_DEBUG") else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = App()
    code = app.run(sys.argv)
    if app.restart_requested:
        # The new version's files are on disk now: start it in place of this process.
        launcher = "/usr/bin/dzuboks" if os.path.exists("/usr/bin/dzuboks") else sys.argv[0]
        os.execv(sys.executable, [sys.executable, launcher])
    return code


if __name__ == "__main__":
    sys.exit(main())
