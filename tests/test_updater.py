import hashlib
import http.server
import os
import threading

import pytest

from kravos_player import updater


def test_newer():
    assert updater.newer("1.0.10", "1.0.9")
    assert updater.newer("v1.1.0", "1.0.99")
    assert not updater.newer("1.0.4", "1.0.4")
    assert not updater.newer("1.0.3", "1.0.4")


@pytest.fixture
def server(tmp_path):
    data = b"RPM" * 5000
    (tmp_path / "dzuboks-9.9.9-1.fc45.noarch.rpm").write_bytes(data)

    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(tmp_path), **kw)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/dzuboks-9.9.9-1.fc45.noarch.rpm", data
    srv.shutdown()


def rel(url, data, sha=None):
    return updater.Release("9.9.9", url, "dzuboks-9.9.9-1.fc45.noarch.rpm", len(data),
                           sha or hashlib.sha256(data).hexdigest(), "https://example")


def test_download_verifies_checksum(server):
    url, data = server
    seen = []
    p = updater.download(rel(url, data), seen.append)
    assert p.read_bytes() == data and seen and seen[-1] == 1.0
    with pytest.raises(IOError, match="Checksum"):
        updater.download(rel(url, data, sha="0" * 64))
    assert not list(updater.UPDATE_DIR.glob("*.part"))


def test_rejects_odd_names(server):
    url, data = server
    r = rel(url, data)
    r.name = "../evil.rpm"
    with pytest.raises(IOError):
        updater.download(r)


@pytest.mark.parametrize("code,ok", [(0, True), (126, False), (1, False)])
def test_install_runs_pkexec_dnf(tmp_path, monkeypatch, code, ok):
    from gi.repository import GLib
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "args"
    (bindir / "pkexec").write_text(f"#!/bin/sh\necho \"$@\" > {log}\necho dnf output\nexit {code}\n")
    os.chmod(bindir / "pkexec", 0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    rpm = tmp_path / "x.rpm"
    rpm.write_bytes(b"x")
    result = []
    loop = GLib.MainLoop()
    updater.install(rpm, lambda o, m: (result.append((o, m)), loop.quit()))
    GLib.timeout_add_seconds(10, loop.quit)
    loop.run()
    assert result and result[0][0] is ok
    assert log.read_text().split() == ["dnf", "install", "-y", str(rpm)]
    if code == 126:
        assert result[0][1] == "Update cancelled"
