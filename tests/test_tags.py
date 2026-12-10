import shutil
import struct

import pytest

from kravos_player.tags import (BufferedRangeSource, BytesSource, FileNameInfo, TagReader, parse_genre,
                                LEGACY_LATIN1)

mutagen = pytest.importorskip("mutagen")
from mutagen.flac import FLAC, Picture  # noqa: E402
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK  # noqa: E402

JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")  # tiny (not decodable) JPEG marker blob


class CountingSource(BytesSource):
    def __init__(self, data):
        super().__init__(data)
        self.calls = 0

    def read(self, offset, length):
        self.calls += 1
        return super().read(offset, length)


def test_mp3_id3v24_tags_art_and_duration(mp3, tmp_path):
    p = tmp_path / "a.mp3"
    shutil.copy(mp3, p)
    id3 = ID3()
    id3.add(TIT2(encoding=3, text="Ćevapi u Đakovu"))
    id3.add(TPE1(encoding=3, text="Bijelo Dugme"))
    id3.add(TPE2(encoding=3, text="Bijelo Dugme"))
    id3.add(TALB(encoding=3, text="Kad bi' bio bijelo dugme"))
    id3.add(TRCK(encoding=3, text="3/10"))
    id3.add(TPOS(encoding=3, text="1/2"))
    id3.add(TDRC(encoding=3, text="1974-11-01"))
    id3.add(TCON(encoding=3, text="(17)"))
    id3.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Front", data=JPEG))
    id3.save(p, v2_version=4)
    data = p.read_bytes()
    src = CountingSource(data)
    t = TagReader().read(BufferedRangeSource(src), "mp3")
    assert t.title == "Ćevapi u Đakovu"
    assert t.artist == "Bijelo Dugme"
    assert t.album == "Kad bi' bio bijelo dugme"
    assert (t.track, t.disc, t.year) == (3, 1, 1974)
    assert t.genre == "Rock"
    assert t.format == "MP3" and t.sample_rate == 44100 and t.channels == 2
    assert 1900 <= t.duration_ms <= 2200, t.duration_ms
    assert t.bitrate_kbps > 0
    assert t.picture is not None and t.picture.type == 3
    assert TagReader().read_picture(BytesSource(data), t.picture) == JPEG
    assert src.calls <= 4, "tags should come from a handful of range reads"


def test_mp3_id3v23_utf16(mp3, tmp_path):
    p = tmp_path / "b.mp3"
    shutil.copy(mp3, p)
    id3 = ID3()
    id3.add(TIT2(encoding=1, text="Šta će mi pare"))
    id3.add(TPE1(encoding=1, text="Željko"))
    id3.save(p, v2_version=3)
    t = TagReader().read(BytesSource(p.read_bytes()), "mp3")
    assert t.title == "Šta će mi pare"
    assert t.artist == "Željko"


def _id3v23_latin(frames: dict[str, bytes]) -> bytes:
    body = b""
    for fid, raw in frames.items():
        payload = b"\x00" + raw
        body += fid.encode() + struct.pack(">I", len(payload)) + b"\x00\x00" + payload
    size = len(body)
    ss = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    return b"ID3\x03\x00\x00" + ss + body


def test_cp1250_detection_in_latin_frames(mp3):
    audio = mp3.read_bytes()
    tag = _id3v23_latin({"TIT2": "Čačak, Čačak".encode("cp1250"), "TPE1": "Đorđe Balašević".encode("cp1250")})
    t = TagReader().read(BytesSource(tag + audio), "mp3")
    assert t.title == "Čačak, Čačak"
    assert t.artist == "Đorđe Balašević"
    # Forced Latin-1 keeps the spec behaviour.
    t2 = TagReader(LEGACY_LATIN1).read(BytesSource(tag + audio), "mp3")
    assert t2.title == "Èaèak, Èaèak"


def test_plain_latin1_stays_latin1(mp3):
    tag = _id3v23_latin({"TIT2": "Café Noël".encode("latin-1")})
    t = TagReader().read(BytesSource(tag + mp3.read_bytes()), "mp3")
    assert t.title == "Café Noël"


def test_id3v1_fallback_cp1250(mp3):
    v1 = bytearray(128)
    v1[0:3] = b"TAG"
    v1[3:3 + 12] = "Ružica si bila".encode("cp1250")[:12]
    v1[33:33 + 7] = "Đ. Novk".encode("cp1250")
    v1[93:97] = b"1985"
    v1[126] = 7
    v1[127] = 13
    t = TagReader().read(BytesSource(mp3.read_bytes() + bytes(v1)), "mp3")
    assert t.title == "Ružica si bi"
    assert t.artist == "Đ. Novk"
    assert t.year == 1985 and t.track == 7 and t.genre == "Pop"


def test_flac_vorbis_streaminfo_picture(flac, tmp_path):
    p = tmp_path / "c.flac"
    shutil.copy(flac, p)
    f = FLAC(p)
    f["TITLE"] = "Lipe cvatu"
    f["ARTIST"] = "Bijelo Dugme"
    f["ALBUMARTIST"] = "Bijelo Dugme"
    f["ALBUM"] = "Bijelo Dugme"
    f["TRACKNUMBER"] = "5"
    f["DISCNUMBER"] = "1"
    f["DATE"] = "1984"
    pic = Picture()
    pic.type = 3
    pic.mime = "image/jpeg"
    pic.data = JPEG
    f.add_picture(pic)
    f.save()
    data = p.read_bytes()
    t = TagReader().read(BufferedRangeSource(BytesSource(data)), "flac")
    assert (t.title, t.artist, t.album, t.album_artist) == ("Lipe cvatu", "Bijelo Dugme", "Bijelo Dugme",
                                                             "Bijelo Dugme")
    assert (t.track, t.disc, t.year) == (5, 1, 1984)
    assert t.format == "FLAC" and t.sample_rate == 44100 and t.bits_per_sample == 16 and t.channels == 2
    assert t.duration_ms == 2000
    assert TagReader().read_picture(BytesSource(data), t.picture) == JPEG


def test_file_names():
    assert FileNameInfo.parse("2-07 - Riblja Čorba - Lutka sa naslovne strane.flac") == \
        FileNameInfo(2, 7, "Riblja Čorba", "Lutka sa naslovne strane")
    assert FileNameInfo.parse("03. Pjesma.mp3") == FileNameInfo(None, 3, None, "Pjesma")
    assert FileNameInfo.parse("Azra_-_Balkan.mp3").title == "Balkan"
    assert FileNameInfo.parse("1999 - 12.mp3").artist is None


def test_genres():
    assert parse_genre("(17)") == "Rock"
    assert parse_genre("(17)Rock & Roll") == "Rock & Roll"
    assert parse_genre("13") == "Pop"
    assert parse_genre("Novi val") == "Novi val"
