"""Proxy + stream cache + downloads + gapless playback through real GStreamer, against a fake (slow) Drive."""
import threading
import time
import urllib.request

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from kravos_player.cache import Downloads, StreamCache  # noqa: E402
from kravos_player.config import Settings  # noqa: E402
from kravos_player.library import Library, Track  # noqa: E402
from kravos_player.proxy import Proxy  # noqa: E402


class FakeResp:
    def __init__(self, data, delay):
        self.data, self.delay = data, delay

    def iter_content(self, n):
        for i in range(0, len(self.data), n):
            time.sleep(self.delay)
            yield self.data[i:i + n]

    def close(self):
        pass


class FakeDrive:
    def __init__(self, files, delay=0.002):
        self.files = files
        self.delay = delay
        self.full_downloads = 0
        self.ranged = 0

    def iter_download(self, fid, start=0):
        self.full_downloads += 1
        data = self.files[fid][start:]
        for i in range(0, len(data), 32 * 1024):
            time.sleep(self.delay)
            yield data[i:i + 32 * 1024]

    def open_stream(self, fid, start=0, end=None):
        self.ranged += 1
        d = self.files[fid]
        return FakeResp(d[start:(end + 1) if end is not None else None], self.delay)

    def read_range(self, fid, off, n):
        return self.files[fid][off:off + n]


def make_track(fid, data, title):
    return Track(id=fid, folder_id="f", file_name=f"{title}.mp3", mime_type="audio/mpeg", size=len(data),
                 modified_time="t", title=title, artist="A", album="B", album_artist="A", album_key="k",
                 duration_ms=2000)


@pytest.fixture
def env(mp3, tmp_path):
    data = mp3.read_bytes()
    big = bytes(range(256)) * 8000  # ~2 MB of non-audio for range tests
    files = {"s1": data, "s2": data, "big": big}
    lib = Library(tmp_path / "lib.db")
    lib.upsert_tracks([make_track("s1", data, "one"), make_track("s2", data, "two"),
                       make_track("big", big, "big")])
    settings = Settings(tmp_path / "settings.json")
    drive = FakeDrive(files)
    cache = StreamCache(drive, settings)
    cache.clear()
    dls = Downloads(drive, lib, cache)
    proxy = Proxy(lib, cache, dls, drive)
    yield dict(lib=lib, drive=drive, cache=cache, downloads=dls, proxy=proxy, settings=settings, files=files)
    proxy.shutdown()


def get(url, rng=None):
    req = urllib.request.Request(url, headers={"Range": rng} if rng else {})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status, r.headers, r.read()


def test_proxy_full_ranges_and_cache(env):
    p, big = env["proxy"], env["files"]["big"]
    st, h, body = get(p.url("big"))
    assert st == 200 and body == big and h["Accept-Ranges"] == "bytes"
    st, h, body = get(p.url("big"), "bytes=100-199")
    assert st == 206 and body == big[100:200] and h["Content-Range"] == f"bytes 100-199/{len(big)}"
    st, _, body = get(p.url("big"), "bytes=-50")
    assert body == big[-50:]
    # After the follow-along fetch completes the file is served from the cache: no more Drive traffic.
    for _ in range(100):
        if env["cache"].path("big"):
            break
        time.sleep(0.05)
    assert env["cache"].path("big") is not None
    before = (env["drive"].full_downloads, env["drive"].ranged)
    st, _, body = get(p.url("big"), "bytes=1000000-1000999")
    assert body == big[1000000:1001000]
    assert (env["drive"].full_downloads, env["drive"].ranged) == before


def test_far_seek_goes_straight_to_drive(env):
    env["drive"].delay = 0.05  # slow network: the background fetch is far behind
    big = env["files"]["big"]
    st, _, body = get(env["proxy"].url("big"), f"bytes={len(big) - 4096}-")
    assert st == 206 and body == big[-4096:]
    assert env["drive"].ranged >= 1


def test_404_and_secret(env):
    p = env["proxy"]
    with pytest.raises(urllib.error.HTTPError):
        get(f"http://127.0.0.1:{p.port}/wrong/t/s1")
    with pytest.raises(urllib.error.HTTPError):
        get(p.url("nope"))


def test_download_then_served_offline(env):
    dls = env["downloads"]
    done = threading.Event()
    dls.listeners.append(lambda tid: dls.states.get(tid) == "done" and done.set())
    dls.add([env["lib"].track("s1")])
    assert done.wait(20)
    path = dls.path("s1")
    assert path and path.read_bytes() == env["files"]["s1"]
    env["drive"].files["s1"] = b"gone"  # Drive unreachable / changed: offline copy still plays
    st, _, body = get(env["proxy"].url("s1"))
    assert body == path.read_bytes()
    dls.remove(["s1"])
    assert dls.path("s1") is None and not path.exists()


class Ctx:
    pass


def test_gapless_queue_advances(env):
    from kravos_player.player import PLAYING, STOPPED, Player
    from kravos_player.radio import RadioApi

    ctx = Ctx()
    ctx.settings = env["settings"]
    ctx.proxy = env["proxy"]
    ctx.stream_cache = env["cache"]
    ctx.downloads = env["downloads"]
    ctx.library = env["lib"]
    ctx.radio_api = RadioApi()
    player = Player(ctx)
    sink = Gst.ElementFactory.make("fakesink", None)
    sink.set_property("sync", True)
    player.pipe.set_property("audio-sink", sink)

    seen = []
    states = []
    player.connect("track-changed", lambda p: seen.append(p.current.id if p.current else None))
    player.connect("state-changed", lambda p: states.append(p.state))
    loop = GLib.MainLoop()
    player.connect("state-changed", lambda p: p.state == STOPPED and loop.quit())
    errors = []
    player.connect("error", lambda _p, m: (errors.append(m), loop.quit()))
    GLib.timeout_add_seconds(15, loop.quit)
    lib = env["lib"]
    player.play_tracks([lib.track("s1"), lib.track("s2")], 0)
    loop.run()
    assert not errors, errors
    assert seen[:2] == ["s1", "s2"], seen  # second song arrived via about-to-finish (gapless path)
    assert states[0] == PLAYING and states[-1] == STOPPED
    player.shutdown()
