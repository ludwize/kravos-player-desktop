"""First run: OAuth client, Google sign-in, choosing music folders on Drive."""
from __future__ import annotations

from typing import Callable

from gi.repository import Adw, Gio, GLib, Gtk

from ..auth import parse_client_json
from .common import run_async, scrolled

HELP = ("Džuboks uses your own Google Cloud OAuth client (type “Desktop app”, Drive API enabled, "
        "scope drive.readonly) — the same Cloud project as the Android app works. "
        "Download its client_secret_….json and open it here.")


class SetupPage(Gtk.Box):
    """Shown until Drive is connected and at least one music folder is chosen."""

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctx = win.ctx
        self.status = Adw.StatusPage(icon_name="net.kravos.Dzuboks", vexpand=True)
        self.append(self.status)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER,
                            width_request=420)
        self.status.set_child(self.body)
        self.refresh()

    def _clear(self):
        while (c := self.body.get_first_child()) is not None:
            self.body.remove(c)

    def refresh(self):
        self._clear()
        auth = self.ctx.auth
        if not auth.has_client:
            self.status.set_title("Connect Google Drive")
            self.status.set_description(HELP)
            b = Gtk.Button(label="Open client_secret.json…", halign=Gtk.Align.CENTER)
            b.add_css_class("pill")
            b.add_css_class("suggested-action")
            b.connect("clicked", lambda *_: self._pick_json())
            self.body.append(b)
            exp = Adw.PreferencesGroup()
            row = Adw.ExpanderRow(title="Enter client ID and secret manually")
            cid = Adw.EntryRow(title="Client ID")
            sec = Adw.PasswordEntryRow(title="Client secret")
            save = Gtk.Button(label="Save", valign=Gtk.Align.CENTER)
            save.add_css_class("flat")
            save.connect("clicked", lambda *_: self._save_manual(cid.get_text(), sec.get_text()))
            sec.add_suffix(save)
            row.add_row(cid)
            row.add_row(sec)
            exp.add(row)
            self.body.append(exp)
        elif not auth.connected or auth.needs_reauth:
            self.status.set_title("Sign in to Google")
            self.status.set_description("Your browser opens Google's sign-in page. Džuboks only gets read "
                                        "access to Drive and never changes your files.")
            self.signin = Gtk.Button(label="Sign in with Google", halign=Gtk.Align.CENTER)
            self.signin.add_css_class("pill")
            self.signin.add_css_class("suggested-action")
            self.signin.connect("clicked", lambda *_: self.win.sign_in(self.signin))
            self.body.append(self.signin)
            other = Gtk.Button(label="Use a different OAuth client", halign=Gtk.Align.CENTER)
            other.add_css_class("flat")
            other.connect("clicked", lambda *_: (self.ctx.auth.set_client("", ""), self.refresh()))
            self.body.append(other)
        else:
            acc = self.ctx.settings["account"] or "your Google account"
            self.status.set_title("Choose your music")
            self.status.set_description(f"Connected as {acc}. Pick one or more Drive folders with music; "
                                        "everything inside them (subfolders too) goes into the library.")
            b = Gtk.Button(label="Choose folders on Drive…", halign=Gtk.Align.CENTER)
            b.add_css_class("pill")
            b.add_css_class("suggested-action")
            b.connect("clicked", lambda *_: self.win.choose_folder())
            self.body.append(b)

    def _pick_json(self):
        dlg = Gtk.FileDialog(title="OAuth client file")
        f = Gtk.FileFilter()
        f.set_name("JSON")
        f.add_pattern("*.json")
        filters = Gio.ListStore(item_type=Gtk.FileFilter)
        filters.append(f)
        dlg.set_filters(filters)

        def done(d, res):
            try:
                file = d.open_finish(res)
            except GLib.Error:
                return
            try:
                ok, data, _ = file.load_contents(None)
                cid, sec = parse_client_json(data.decode())
            except Exception as e:  # noqa: BLE001
                self.win.toast(str(e))
                return
            self.ctx.auth.set_client(cid, sec)
            self.refresh()
        dlg.open(self.win, None, done)

    def _save_manual(self, cid: str, sec: str):
        if not cid.strip().endswith(".apps.googleusercontent.com"):
            self.win.toast("That doesn't look like a Google OAuth client ID")
            return
        self.ctx.auth.set_client(cid, sec)
        self.refresh()


class DrivePicker(Adw.Dialog):
    """Browse My Drive / Shared with me and add a folder as a music root."""

    def __init__(self, win, on_pick: Callable[[str, str], None]):
        super().__init__(title="Choose a music folder", content_width=520, content_height=600)
        self.win = win
        self.drive = win.ctx.drive
        self.on_pick = on_pick
        self.nav = Adw.NavigationView()
        self.set_child(self.nav)
        self.nav.add(self._root_page())

    def _page(self, title: str, tag: str, add: tuple[str, str] | None) -> tuple[Adw.NavigationPage, Gtk.Box]:
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        tv.set_content(content)
        if add:
            fid, name = add
            b = Gtk.Button(label="Add this folder")
            b.add_css_class("suggested-action")
            b.connect("clicked", lambda *_: (self.on_pick(fid, name), self.close()))
            hb.pack_end(b)
        page = Adw.NavigationPage(title=title, tag=tag, child=tv)
        return page, content

    def _root_page(self):
        page, content = self._page("Google Drive", "home", None)
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, margin_start=12, margin_end=12, margin_top=12)
        lb.add_css_class("boxed-list")
        for title, icon, fid in (("My Drive", "drive-harddisk-symbolic", "root"),
                                 ("Shared with me", "folder-publicshare-symbolic", "__shared__")):
            row = Adw.ActionRow(title=title, activatable=True)
            row.add_prefix(Gtk.Image.new_from_icon_name(icon))
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r, fid=fid, title=title: self._open(fid, title))
            lb.append(row)
        content.append(lb)
        return page

    def _open(self, fid: str, name: str):
        add = None if fid == "__shared__" else (fid, name)
        self._n = getattr(self, "_n", 0) + 1
        page, content = self._page(name, f"f{self._n}:{fid}", add)
        spinner = Gtk.Spinner(spinning=True, width_request=32, height_request=32, vexpand=True,
                              halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        content.append(spinner)
        self.nav.push(page)

        def load():
            if fid == "__shared__":
                return self.drive.shared_folders()
            return self.drive.list_children(fid, folders_only=True)

        def done(folders):
            content.remove(spinner)
            if not folders:
                content.append(Adw.StatusPage(icon_name="folder-symbolic", title="No subfolders", vexpand=True,
                                              description="Use “Add this folder” to add it." if add else ""))
                return
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, margin_start=12, margin_end=12,
                             margin_top=12, margin_bottom=12)
            lb.add_css_class("boxed-list")
            for f in folders:
                row = Adw.ActionRow(title=GLib.markup_escape_text(f.name), activatable=True)
                row.add_prefix(Gtk.Image.new_from_icon_name("folder-symbolic"))
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
                row.connect("activated", lambda _r, f=f: self._open(f.id, f.name))
                lb.append(row)
            content.append(scrolled(lb))

        def fail(e):
            content.remove(spinner)
            content.append(Adw.StatusPage(icon_name="dialog-error-symbolic", title="Couldn't read Drive",
                                          description=GLib.markup_escape_text(str(e)), vexpand=True))
        run_async(load, done, fail)
