"""Internet radio page: favourites, directory search (radio-browser.info), custom stations."""
from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from ..radio import Station
from .common import Cover, icon_button, run_async, scrolled

COUNTRIES = [("", "All countries"), ("RS", "Serbia"), ("HR", "Croatia"), ("BA", "Bosnia and Herzegovina"),
             ("ME", "Montenegro"), ("SI", "Slovenia"), ("MK", "North Macedonia"), ("DE", "Germany"),
             ("AT", "Austria"), ("GB", "United Kingdom"), ("US", "United States"), ("CA", "Canada"),
             ("FR", "France"), ("IT", "Italy"), ("NL", "Netherlands"), ("GR", "Greece")]


class RadioPage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="Radio", tag="radio")
        self.win = win
        self.ctx = win.ctx
        self.settings = win.ctx.settings
        self._results: list[Station] = []
        self._loaded = False
        self._search_id = 0

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bar = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=10, margin_bottom=6)
        self.entry = Gtk.SearchEntry(placeholder_text="Search stations", hexpand=True)
        self.entry.connect("search-changed", lambda *_: self.search())
        bar.append(self.entry)
        self.country = Gtk.DropDown.new_from_strings([n for _, n in COUNTRIES])
        cur = self.settings["radio_country"] or ""
        self.country.set_selected(next((i for i, (c, _) in enumerate(COUNTRIES) if c == cur), 0))
        self.country.connect("notify::selected", lambda *_: self._country_changed())
        bar.append(self.country)
        self.good = Gtk.ToggleButton(label="Good quality", active=bool(self.settings["radio_good_only"]),
                                     tooltip_text="Only ≥128 kbps MP3, ≥64 kbps AAC, FLAC or HLS")
        self.good.connect("toggled", lambda b: (self.settings.set("radio_good_only", b.get_active()), self._render()))
        bar.append(self.good)
        bar.append(icon_button("list-add-symbolic", "Add a station by URL", self._add_custom, flat=False))
        outer.append(bar)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_start=12, margin_end=12,
                               margin_bottom=12)
        clamp = Adw.Clamp(child=self.content, maximum_size=900)
        outer.append(scrolled(clamp))
        self.set_child(outer)
        self.connect("map", lambda *_: self._first_load())

    def _first_load(self):
        if not self._loaded:
            self._loaded = True
            self._render()
            self.search()

    def _country_changed(self):
        self.settings.set("radio_country", COUNTRIES[self.country.get_selected()][0])
        self.search()

    def search(self):
        self._search_id += 1
        sid = self._search_id
        q = self.entry.get_text().strip()
        cc = COUNTRIES[self.country.get_selected()][0] or None
        self._status = "Searching…"
        self._render(results_only=True)

        def done(res):
            if sid == self._search_id:
                self._results = res
                self._status = "" if res else "No stations found"
                self._render()

        def fail(e):
            if sid == self._search_id:
                self._results = []
                self._status = f"Radio directory unreachable: {e}"
                self._render()
        run_async(lambda: self.ctx.radio_api.search(q or None, cc, limit=200), done, fail)

    # ------------------------------------------------------------------ favourites

    def favorites(self) -> list[Station]:
        return [Station.from_json(d) for d in self.settings["radio_favorites"] or []]

    def is_fav(self, st: Station) -> bool:
        return any(d.get("id") == st.id for d in self.settings["radio_favorites"] or [])

    def toggle_fav(self, st: Station):
        favs = list(self.settings["radio_favorites"] or [])
        if self.is_fav(st):
            favs = [d for d in favs if d.get("id") != st.id]
        else:
            favs.append(st.to_json())
        self.settings.set("radio_favorites", favs)
        self._render()

    def _add_custom(self):
        dlg = Adw.AlertDialog(heading="Add station", body="Paste a stream URL (.mp3, .aac, .m3u, .pls or HLS).")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        name = Gtk.Entry(placeholder_text="Name")
        url = Gtk.Entry(placeholder_text="https://…", input_purpose=Gtk.InputPurpose.URL)
        box.append(name)
        box.append(url)
        dlg.set_extra_child(box)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("add", "Add")
        dlg.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("add")

        def resp(_d, r):
            u = url.get_text().strip()
            if r == "add" and u.lower().startswith(("http://", "https://")):
                favs = list(self.settings["radio_favorites"] or [])
                favs.append(Station.custom(name.get_text(), u).to_json())
                self.settings.set("radio_favorites", favs)
                self._render()
        dlg.connect("response", resp)
        dlg.present(self.win)

    # ------------------------------------------------------------------ rendering

    def _row(self, st: Station, fav_section: bool) -> Gtk.Widget:
        row = Adw.ActionRow(title=GLib.markup_escape_text(st.name or st.url),
                            subtitle=GLib.markup_escape_text(st.subtitle()), activatable=True)
        row.set_title_lines(1)
        row.set_subtitle_lines(1)
        cover = Cover(40, icon="audio-x-generic-symbolic")
        cover.set_ref(st.favicon)
        row.add_prefix(cover)
        star = Gtk.Button(icon_name="starred-symbolic" if self.is_fav(st) else "non-starred-symbolic",
                          valign=Gtk.Align.CENTER, tooltip_text="Favourite")
        star.add_css_class("flat")
        star.connect("clicked", lambda *_: self.toggle_fav(st))
        if fav_section:
            favs = self.favorites()
            i = next((k for k, f in enumerate(favs) if f.id == st.id), 0)
            if i > 0:
                row.add_suffix(icon_button("go-up-symbolic", "Move up", lambda: self._move(st.id, -1)))
        row.add_suffix(star)
        row.connect("activated", lambda *_: self.ctx.player.play_station(st))
        return row

    def _move(self, sid: str, delta: int):
        favs = list(self.settings["radio_favorites"] or [])
        i = next((k for k, d in enumerate(favs) if d.get("id") == sid), -1)
        j = i + delta
        if i >= 0 and 0 <= j < len(favs):
            favs[i], favs[j] = favs[j], favs[i]
            self.settings.set("radio_favorites", favs)
            self._render()

    def _group(self, title: str, rows: list[Gtk.Widget], empty: str = "") -> Gtk.Widget:
        g = Adw.PreferencesGroup(title=title)
        if not rows and empty:
            lbl = Gtk.Label(label=empty, xalign=0, wrap=True)
            lbl.add_css_class("dim-label")
            g.add(lbl)
        for r in rows:
            g.add(r)
        return g

    def _render(self, results_only=False):
        while (c := self.content.get_first_child()) is not None:
            self.content.remove(c)
        favs = self.favorites()
        self.content.append(self._group("Favourites", [self._row(s, True) for s in favs],
                                        "Star a station to keep it here."))
        good = self.good.get_active()
        res = [s for s in self._results if not good or s.good_quality] if not results_only else []
        status = getattr(self, "_status", "")
        g = self._group("Stations", [self._row(s, False) for s in res[:150]], status or
                        ("No stations match the filters" if self._results else ""))
        self.content.append(g)
