"""Preferences: account, music folders, tag charset, storage."""
from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from .common import fmt_bytes, run_async

CACHE_SIZES = [512, 1024, 2048, 5120, 10240, 20480]
CHARSETS = [("auto", "Automatic (detect Windows-1250)"), ("windows-1250", "Windows-1250 (ex-YU rips)"),
            ("latin-1", "ISO-8859-1 (by the spec)")]


class Preferences(Adw.PreferencesDialog):
    def __init__(self, win):
        super().__init__(title="Preferences")
        self.win = win
        self.ctx = ctx = win.ctx
        page = Adw.PreferencesPage(title="General", icon_name="emblem-system-symbolic")
        self.add(page)

        # account
        acc = Adw.PreferencesGroup(title="Google Drive")
        page.add(acc)
        self.acc_row = Adw.ActionRow(title=(ctx.settings["account"] or "Connected") if ctx.auth.connected
                                     else "Not connected",
                                     subtitle="Read-only access")
        if ctx.auth.connected:
            out = Gtk.Button(label="Sign out", valign=Gtk.Align.CENTER)
            out.add_css_class("destructive-action")
            out.connect("clicked", lambda *_: self._sign_out())
        else:
            out = Gtk.Button(label="Sign in", valign=Gtk.Align.CENTER)
            out.add_css_class("suggested-action")
            out.connect("clicked", lambda *_: (self.close(), win.sign_in() if ctx.auth.has_client
                                                else win.refresh_setup_force()))
        self.acc_row.add_suffix(out)
        acc.add(self.acc_row)

        # folders
        self.folders = Adw.PreferencesGroup(title="Music folders",
                                            description="Everything inside these Drive folders is in the library.")
        add = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Add folder")
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: win.choose_folder(after=self._render_folders))
        self.folders.set_header_suffix(add)
        page.add(self.folders)
        self._folder_rows = []
        self._render_folders()

        scan = Adw.PreferencesGroup(title="Library")
        page.add(scan)
        last = ctx.settings["last_scan"]
        when = GLib.DateTime.new_from_unix_local(last).format("%d.%m.%Y %H:%M") if last else "never"
        r = Adw.ActionRow(title="Scan for changes", subtitle=f"Last scan: {when} · {ctx.library.track_count()} songs")
        b = Gtk.Button(label="Scan", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: (ctx.scanner.start(False), self.close()))
        r.add_suffix(b)
        scan.add(r)
        r = Adw.ActionRow(title="Full rescan", subtitle="Re-read the tags of every song (after changing the charset)")
        b = Gtk.Button(label="Rescan", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: (ctx.scanner.start(True), self.close()))
        r.add_suffix(b)
        scan.add(r)
        cs = Adw.ComboRow(title="Old tag encoding", subtitle="How ID3v1/ID3v2 Latin text is decoded")
        cs.set_model(Gtk.StringList.new([n for _, n in CHARSETS]))
        cur = ctx.settings["legacy_charset"] or "auto"
        cs.set_selected(next((i for i, (k, _) in enumerate(CHARSETS) if k == cur), 0))
        cs.connect("notify::selected", lambda row, _p: ctx.settings.set("legacy_charset",
                                                                         CHARSETS[row.get_selected()][0]))
        scan.add(cs)

        # storage
        st = Adw.PreferencesGroup(title="Storage")
        page.add(st)
        self.cache_row = Adw.ComboRow(title="Streaming cache", subtitle="…")
        self.cache_row.set_model(Gtk.StringList.new([fmt_bytes(mb * 1024 * 1024) for mb in CACHE_SIZES]))
        cur = int(ctx.settings["stream_cache_mb"] or 2048)
        self.cache_row.set_selected(min(range(len(CACHE_SIZES)), key=lambda i: abs(CACHE_SIZES[i] - cur)))
        self.cache_row.connect("notify::selected", self._cache_size)
        clear = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)
        clear.connect("clicked", lambda *_: (ctx.stream_cache.clear(), self._usage()))
        self.cache_row.add_suffix(clear)
        st.add(self.cache_row)
        self.off_row = Adw.ActionRow(title="Downloads", subtitle="…")
        rm = Gtk.Button(label="Remove all", valign=Gtk.Align.CENTER)
        rm.add_css_class("destructive-action")
        rm.connect("clicked", lambda *_: self._remove_all())
        self.off_row.add_suffix(rm)
        st.add(self.off_row)
        self._usage()

        upd = Adw.PreferencesGroup(title="Updates")
        page.add(upd)
        from .. import __version__
        r = Adw.ActionRow(title=f"Džuboks {__version__}",
                          subtitle="Checked at start and every 6 hours; installing asks for your password")
        b = Gtk.Button(label="Check now", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: win.get_application().activate_action("check-update", None))
        r.add_suffix(b)
        upd.add(r)

    def _render_folders(self):
        for r in self._folder_rows:
            self.folders.remove(r)
        self._folder_rows = []
        roots = self.ctx.settings["roots"] or []
        if not roots:
            r = Adw.ActionRow(title="No folders yet")
            self.folders.add(r)
            self._folder_rows.append(r)
        for root in roots:
            r = Adw.ActionRow(title=GLib.markup_escape_text(root["name"]))
            r.add_prefix(Gtk.Image.new_from_icon_name("folder-music-symbolic"))
            b = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove")
            b.add_css_class("flat")
            b.connect("clicked", lambda *_, rid=root["id"]: self._remove_root(rid))
            r.add_suffix(b)
            self.folders.add(r)
            self._folder_rows.append(r)

    def _remove_root(self, rid):
        s = self.ctx.settings
        s.set("roots", [r for r in s["roots"] if r["id"] != rid])
        self._render_folders()
        self.win.toast("Folder removed — scanning to update the library")
        self.ctx.scanner.start(False)

    def _cache_size(self, row, _p):
        self.ctx.settings.set("stream_cache_mb", CACHE_SIZES[row.get_selected()])
        run_async(self.ctx.stream_cache.evict, lambda _r: self._usage())

    def _usage(self):
        ctx = self.ctx
        run_async(lambda: (ctx.stream_cache.usage(), ctx.downloads.usage(),
                           sum(1 for v in ctx.downloads.states.values() if v == "done")),
                  lambda r: (self.cache_row.set_subtitle(f"{fmt_bytes(r[0])} used · recently played songs"),
                             self.off_row.set_subtitle(f"{r[2]} songs · {fmt_bytes(r[1])}")))

    def _remove_all(self):
        dlg = Adw.AlertDialog(heading="Remove all downloads?",
                              body="Songs stay in your library and on Drive.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("remove", "Remove")
        dlg.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)

        def resp(_d, r):
            if r == "remove":
                self.ctx.downloads.remove_all()
                self._usage()
        dlg.connect("response", resp)
        dlg.present(self)

    def _sign_out(self):
        dlg = Adw.AlertDialog(heading="Sign out of Google Drive?",
                              body="The library and downloads stay; streaming stops until you sign in again.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("out", "Sign out")
        dlg.set_response_appearance("out", Adw.ResponseAppearance.DESTRUCTIVE)

        def resp(_d, r):
            if r == "out":
                run_async(self.ctx.auth.sign_out, lambda _r: (self.close(), self.win.refresh_setup()))
        dlg.connect("response", resp)
        dlg.present(self)
