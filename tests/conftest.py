import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Keep tests away from the real ~/.config, ~/.local/share and ~/.cache.
_tmp = tempfile.mkdtemp(prefix="dzuboks-test-")
for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
    os.environ[var] = os.path.join(_tmp, var.lower())


def _have(cmd):
    return shutil.which(cmd) is not None


@pytest.fixture(scope="session")
def wav(tmp_path_factory) -> Path:
    """Two seconds of 44.1 kHz stereo tone."""
    out = tmp_path_factory.mktemp("audio") / "tone.wav"
    import math
    import struct
    import wave
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        frames = bytearray()
        for i in range(44100 * 2):
            v = int(8000 * math.sin(2 * math.pi * 440 * i / 44100))
            frames += struct.pack("<hh", v, v)
        w.writeframes(bytes(frames))
    return out


@pytest.fixture(scope="session")
def mp3(wav, tmp_path_factory) -> Path:
    if not _have("lame"):
        pytest.skip("lame not installed")
    out = tmp_path_factory.mktemp("mp3") / "song.mp3"
    subprocess.run(["lame", "--quiet", "-V2", str(wav), str(out)], check=True)
    return out


@pytest.fixture(scope="session")
def flac(wav, tmp_path_factory) -> Path:
    if not _have("flac"):
        pytest.skip("flac not installed")
    out = tmp_path_factory.mktemp("flac") / "song.flac"
    subprocess.run(["flac", "--silent", "-o", str(out), str(wav)], check=True)
    return out
