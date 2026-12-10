"""Shared UI helpers: async runner, cover images with a thumbnail cache, list items, formatting."""
from __future__ import annotations

import logging
import threading
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk  # noqa: E402

log = logging.getLogger(__name__)

_pool = ThreadPoolExecutor(4, thread_name_prefix="ui-bg")


def run_async(fn: Callable[[], Any], done: Optional[Callable[[Any], None]] = None,
              error: Optional[Callable[[Exception], None]] = None):
    """Runs `fn` off the UI thread; `done(result)` / `error(exc)` run back on the UI thread."""
    def work():
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001
            log.warning("background task failed: %s", e, exc_info=log.isEnabledFor(logging.DEBUG))
            if error:
                GLib.idle_add(lambda exc=e: (error(exc), False)[1])
            return
        if done:
            GLib.idle_add(lambda: (done(res), False)[1])
    threading.Thread(target=work, daemon=True).start()


def fmt_time(ms: int) -> str:
    s = max(0, int(ms // 1000))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


_FOLD = str.maketrans({"đ": "dj", "Đ": "dj", "ß": "ss", "ø": "o", "ł": "l"})


def fold(s: str) -> str:
    """Case- and diacritics-insensitive form for searching ("Đorđe" ~ "djordje", "čokolada" ~ "cokolada")."""
    s = s.translate(_FOLD).lower()
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


class Item(GObject.Object):
    """Wraps any Python object for Gio.ListStore."""

    def __init__(self, obj, key: str = ""):
        super().__init__()
        self.obj = obj
        self.key = key


def store_of(objs, key: Callable[[Any], str] = lambda o: "") -> Gio.ListStore:
    st = Gio.ListStore(item_type=Item)
    st.splice(0, 0, [Item(o, fold(key(o))) for o in objs])
    return st


# ---------------------------------------------------------------------- covers

class TextureCache:
    def __init__(self, capacity: int = 600):
        self.cap = capacity
        self._d: "OrderedDict[tuple, Gdk.Texture]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            t = self._d.get(key)
            if t is not None:
                self._d.move_to_end(key)
            return t

    def put(self, key, tex):
        with self._lock:
            self._d[key] = tex
            self._d.move_to_end(key)
            while len(self._d) > self.cap:
                self._d.popitem(last=False)


TEXTURES = TextureCache()
ART_STORE = None  # set by the app


def load_texture(path: str, size: int) -> Optional[Gdk.Texture]:
    try:
        pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
        return Gdk.Texture.new_for_pixbuf(pb)
    except GLib.Error:
        return None


class Cover(Gtk.Stack):
    """Square album art with rounded corners and a placeholder icon; loads asynchronously."""

    def __init__(self, size: int = 48, icon: str = "folder-music-symbolic", radius: str = "cover"):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.size = size
        self.set_size_request(size, size)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.add_css_class(radius)
        self._ph = Gtk.Image.new_from_icon_name(icon)
        self._ph.set_pixel_size(max(16, size // 3))
        self._ph.add_css_class("dim-label")
        self._pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER)
        self.add_named(self._ph, "ph")
        self.add_named(self._pic, "pic")
        self.set_visible_child_name("ph")
        self._ref: Optional[str] = None
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)

    def set_icon(self, icon: str):
        self._ph.set_from_icon_name(icon)

    def set_ref(self, ref: Optional[str]):
        if ref == self._ref and self.get_visible_child_name() == "pic":
            return
        self._ref = ref
        self.set_transition_type(Gtk.StackTransitionType.NONE)
        self.set_visible_child_name("ph")
        self.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        if not ref or ART_STORE is None:
            return
        px = self.size * max(1, self.get_scale_factor())
        key = (ref, px)
        tex = TEXTURES.get(key)
        if tex is not None:
            self._show(tex)
            return

        def got(path):
            if path is None:
                return
            tex = load_texture(str(path), px)
            if tex is None:
                return
            TEXTURES.put(key, tex)
            GLib.idle_add(self._apply, ref, tex)
        ART_STORE.fetch(ref, lambda p: _pool.submit(got, p))

    def _apply(self, ref, tex):
        if ref == self._ref:
            self._show(tex)
        return False

    def _show(self, tex):
        self._pic.set_paintable(tex)
        self.set_visible_child_name("pic")


def toast(widget: Gtk.Widget, text: str, button: Optional[str] = None, action: Optional[Callable] = None,
          timeout: int = 4):
    root = widget.get_root()
    overlay = getattr(root, "toasts", None)
    if overlay is None:
        log.info("toast: %s", text)
        return
    t = Adw.Toast.new(text)
    t.set_timeout(timeout)
    if button and action:
        t.set_button_label(button)
        t.connect("button-clicked", lambda *_: action())
    overlay.add_toast(t)


def icon_button(icon: str, tooltip: str, cb: Optional[Callable] = None, flat: bool = True) -> Gtk.Button:
    b = Gtk.Button(icon_name=icon, tooltip_text=tooltip, valign=Gtk.Align.CENTER)
    if flat:
        b.add_css_class("flat")
    if cb:
        b.connect("clicked", lambda *_: cb())
    return b


def scrolled(child: Gtk.Widget) -> Gtk.ScrolledWindow:
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    sw.set_child(child)
    return sw


CSS = """
.cover { border-radius: 6px; background: alpha(currentColor, 0.08); }
.cover-round { border-radius: 999px; background: alpha(currentColor, 0.08); }
.cover-large { border-radius: 12px; background: alpha(currentColor, 0.08); }
.album-cell { padding: 8px; border-radius: 12px; }
.album-cell .title { font-weight: bold; }
.playerbar { padding: 6px 12px; border-top: 1px solid alpha(currentColor, 0.12); }
.playerbar .now-title { font-weight: bold; }
.track-row { padding: 6px 8px; }
.track-row.playing .title { color: @accent_color; font-weight: bold; }
.numeric-dim { font-feature-settings: "tnum"; opacity: 0.6; }
.position-scale { min-width: 260px; }
"""
