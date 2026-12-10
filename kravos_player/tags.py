"""Minimal, dependency-free tag reader for MP3 (ID3v2.2/2.3/2.4 + ID3v1, Xing/Info/VBRI) and FLAC
(STREAMINFO, VORBIS_COMMENT, PICTURE).

Port of the Android app's TagReader.kt. It reads only the bytes it needs, so it works on a Google Drive
file through HTTP Range requests without downloading the song.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Protocol


class RangeSource(Protocol):
    size: int

    def read(self, offset: int, length: int) -> bytes:
        """Up to `length` bytes from `offset`; fewer only at end of file."""
        ...


class BytesSource:
    def __init__(self, data: bytes):
        self.data = data
        self.size = len(data)

    def read(self, offset: int, length: int) -> bytes:
        if offset >= self.size or length <= 0:
            return b""
        return self.data[offset:offset + length]


class FileSource:
    """A local file (offline copy or cached stream)."""

    def __init__(self, path: str):
        import os
        self.path = path
        self.size = os.path.getsize(path)
        self._f = open(path, "rb")

    def read(self, offset: int, length: int) -> bytes:
        if offset >= self.size or length <= 0:
            return b""
        self._f.seek(offset)
        return self._f.read(length)

    def close(self):
        self._f.close()


class BufferedRangeSource:
    """Serves small reads from a read-ahead window so walking tag frames isn't one request per frame."""

    def __init__(self, inner: RangeSource, window: int = 64 * 1024):
        self.inner = inner
        self.size = inner.size
        self.window = window
        self._start = 0
        self._buf = b""
        self.requests = 0

    def read(self, offset: int, length: int) -> bytes:
        if length <= 0 or offset >= self.size:
            return b""
        wanted = min(length, self.size - offset)
        if offset >= self._start and offset + wanted <= self._start + len(self._buf):
            f = offset - self._start
            return self._buf[f:f + wanted]
        self.requests += 1
        if wanted > self.window:
            return self.inner.read(offset, wanted)
        fetch = min(max(self.window, wanted), self.size - offset)
        self._buf = self.inner.read(offset, fetch)
        self._start = offset
        return self._buf[:wanted]


@dataclass
class PictureRef:
    offset: int
    length: int
    mime: str
    type: int
    unsync: bool = False
    header_skip: int = 0


@dataclass
class AudioTags:
    title: Optional[str] = None
    artist: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    genre: Optional[str] = None
    year: Optional[int] = None
    track: Optional[int] = None
    disc: Optional[int] = None
    duration_ms: int = 0
    sample_rate: int = 0
    bits_per_sample: int = 0
    channels: int = 0
    bitrate_kbps: int = 0
    format: str = ""
    picture: Optional[PictureRef] = None


LEGACY_AUTO = "auto"
LEGACY_CP1250 = "windows-1250"
LEGACY_LATIN1 = "latin-1"

# Č č Ć ć Đ đ in cp1250 (È è Æ æ Ð ð in Latin-1).
_CP1250_HINTS = {0xC8, 0xE8, 0xC6, 0xE6, 0xD0, 0xF0}
_WANTED_TEXT = {"TIT2", "TPE1", "TALB", "TPE2", "TCON", "TRCK", "TPOS", "TYER", "TDRC", "TORY", "TDOR", "TLEN"}
_V22 = {"TT2": "TIT2", "TP1": "TPE1", "TAL": "TALB", "TP2": "TPE2", "TCO": "TCON", "TRK": "TRCK",
        "TPA": "TPOS", "TYE": "TYER", "TLE": "TLEN", "PIC": "APIC", "TOR": "TORY", "TDA": "TDAT"}

_BR_V1_L1 = [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448]
_BR_V1_L2 = [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384]
_BR_V1_L3 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
_BR_V2_L1 = [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256]
_BR_V2_L23 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
_SR_V1 = [44100, 48000, 32000]


def syncsafe(b: bytes, o: int) -> int:
    return ((b[o] & 0x7F) << 21) | ((b[o + 1] & 0x7F) << 14) | ((b[o + 2] & 0x7F) << 7) | (b[o + 3] & 0x7F)


def be32(b: bytes, o: int) -> int:
    return int.from_bytes(b[o:o + 4], "big")


def be24(b: bytes, o: int) -> int:
    return int.from_bytes(b[o:o + 3], "big")


def le32(b: bytes, o: int) -> int:
    return int.from_bytes(b[o:o + 4], "little")


def de_unsync(b: bytes) -> bytes:
    return b.replace(b"\xff\x00", b"\xff")


def parse_year(s: str) -> Optional[int]:
    m = re.search(r"(\d{4})", s)
    return int(m.group(1)) if m else None


def parse_leading_int(s: str) -> Optional[int]:
    m = re.match(r"^\s*(\d+)", s)
    return int(m.group(1)) if m else None


def parse_genre(raw: str) -> str:
    s = raw.strip()
    m = re.match(r"^\((\d+)\)(.*)$", s)
    if m:
        rest = m.group(2).strip()
        if rest:
            return rest
        n = int(m.group(1))
        return ID3_GENRES[n] if n < len(ID3_GENRES) else s
    if s.isdigit():
        n = int(s)
        return ID3_GENRES[n] if n < len(ID3_GENRES) else s
    return {"RX": "Remix", "CR": "Cover"}.get(s, s)


class TagReader:
    def __init__(self, legacy: str = LEGACY_AUTO):
        self.legacy = legacy

    def read(self, src: RangeSource, extension: str) -> AudioTags:
        tags = AudioTags()
        ext = extension.lower()
        if ext == "flac":
            self._read_flac(src, tags)
        elif ext == "mp3":
            self._read_mp3(src, tags)
        else:
            tags.format = ext.upper()
            try:
                self._parse_id3v2(src, 0, tags)
            except Exception:
                pass
        for name in ("title", "artist", "album", "album_artist", "genre"):
            v = getattr(tags, name)
            setattr(tags, name, (v.strip() or None) if v else None)
        return tags

    def read_picture(self, src: RangeSource, ref: PictureRef) -> bytes:
        raw = src.read(ref.offset, ref.length)
        if not ref.unsync:
            return raw
        dec = de_unsync(raw)
        return dec[ref.header_skip:] if 0 < ref.header_skip < len(dec) else dec

    # ------------------------------------------------------------------ text

    def _legacy_decode(self, b: bytes) -> str:
        if self.legacy == LEGACY_LATIN1:
            cs = "latin-1"
        elif self.legacy == LEGACY_CP1250:
            cs = "cp1250"
        else:
            cs = "cp1250" if any(0x80 <= v <= 0x9F or v in _CP1250_HINTS for v in b) else "latin-1"
        return b.decode(cs, errors="replace")

    def _decode_text(self, b: bytes, enc: int) -> str:
        if not b:
            return ""
        if enc == 0:
            return self._legacy_decode(b)
        if enc == 1:
            if b[:2] == b"\xff\xfe":
                return b[2:].decode("utf-16-le", errors="replace")
            if b[:2] == b"\xfe\xff":
                return b[2:].decode("utf-16-be", errors="replace")
            return b.decode("utf-16-le", errors="replace")
        if enc == 2:
            return b.decode("utf-16-be", errors="replace")
        return b.decode("utf-8", errors="replace")

    def _decode_text_frame(self, data: bytes) -> Optional[str]:
        if not data:
            return None
        s = self._decode_text(data[1:], data[0])
        for part in s.split("\x00"):
            if part.strip():
                return part.strip()
        return None

    # ------------------------------------------------------------------ MP3

    def _read_mp3(self, src: RangeSource, tags: AudioTags):
        tags.format = "MP3"
        audio_start = 0
        for guard in range(1, 4):
            end = self._parse_id3v2(src, audio_start, tags if guard == 1 else AudioTags())
            if end == audio_start:
                break
            audio_start = end
        has_v1 = False
        if src.size >= 128:
            v1 = src.read(src.size - 128, 128)
            if len(v1) == 128 and v1[:3] == b"TAG":
                has_v1 = True
                if tags.title is None and tags.artist is None:
                    self._parse_id3v1(v1, tags)
        audio_end = src.size - (128 if has_v1 else 0)
        self._read_mpeg_info(src, audio_start, audio_end, tags)

    def _parse_id3v1(self, b: bytes, tags: AudioTags):
        def fld(frm, ln):
            raw = b[frm:frm + ln].split(b"\x00", 1)[0]
            return self._legacy_decode(raw).strip() or None

        tags.title = fld(3, 30)
        tags.artist = fld(33, 30)
        tags.album = fld(63, 30)
        y = fld(93, 4)
        tags.year = parse_year(y) if y else None
        if b[125] == 0 and b[126] != 0:
            tags.track = b[126]
        if b[127] < len(ID3_GENRES):
            tags.genre = ID3_GENRES[b[127]]

    def _parse_id3v2(self, src: RangeSource, at: int, tags: AudioTags) -> int:
        h = src.read(at, 10)
        if len(h) < 10 or h[:3] != b"ID3":
            return at
        major = h[3]
        flags = h[5]
        size = syncsafe(h, 6)
        footer = 10 if major == 4 and flags & 0x10 else 0
        end = at + 10 + size + footer
        if major not in (2, 3, 4) or size <= 0:
            return end
        pos = at + 10
        body_end = at + 10 + size
        if flags & 0x80 and major < 4:
            body = de_unsync(src.read(pos, size))
            start = 0
            if major == 3 and flags & 0x40 and len(body) >= 4:
                start = 4 + be32(body, 0)
            self._parse_frames(BytesSource(body), start, len(body), major, tags, picture_allowed=False)
            return end
        if flags & 0x40 and major >= 3:
            eh = src.read(pos, 4)
            if len(eh) < 4:
                return end
            pos += syncsafe(eh, 0) if major == 4 else 4 + be32(eh, 0)
        self._parse_frames(src, pos, body_end, major, tags, picture_allowed=True)
        return end

    def _parse_frames(self, src, start, end, major, tags, picture_allowed):
        hdr_len = 6 if major == 2 else 10
        id_len = 3 if major == 2 else 4
        pos = start
        count = 0
        found: Optional[PictureRef] = None
        while pos + hdr_len <= end and count < 512:
            count += 1
            fh = src.read(pos, hdr_len)
            if len(fh) < hdr_len or fh[0] == 0:
                break
            fid = fh[:id_len].decode("latin-1")
            if not all(c.isupper() or c.isdigit() for c in fid) or not fid.isascii():
                break
            fflags = 0
            if major == 2:
                fsize = be24(fh, 3)
            else:
                if major == 4 and not any(fh[i] & 0x80 for i in range(4, 8)):
                    fsize = syncsafe(fh, 4)
                else:
                    fsize = be32(fh, 4)
                fflags = (fh[8] << 8) | fh[9]
            data_pos = pos + hdr_len
            if fsize <= 0 or data_pos + fsize > end:
                break
            nxt = data_pos + fsize
            data_len = fsize
            frame_unsync = False
            skip = False
            if major == 3:
                if fflags & 0x00C0:
                    skip = True
                if fflags & 0x0020:
                    data_pos += 1
                    data_len -= 1
            elif major == 4:
                if fflags & 0x000C:
                    skip = True
                if fflags & 0x0040:
                    data_pos += 1
                    data_len -= 1
                if fflags & 0x0001:
                    data_pos += 4
                    data_len -= 4
                frame_unsync = bool(fflags & 0x0002)
            if not skip and data_len > 0:
                key = _V22.get(fid, fid)
                if key == "APIC":
                    if picture_allowed:
                        ref = self._parse_apic(src, data_pos, data_len, major, frame_unsync)
                        if ref and (found is None or (found.type != 3 and ref.type == 3)):
                            found = ref
                elif key in _WANTED_TEXT:
                    data = src.read(data_pos, min(data_len, 8192))
                    if frame_unsync:
                        data = de_unsync(data)
                    if data:
                        self._apply_text(key, self._decode_text_frame(data), tags)
            pos = nxt
        if found is not None and found.offset >= 0:
            tags.picture = found

    @staticmethod
    def _apply_text(key: str, value: Optional[str], tags: AudioTags):
        if not value or not value.strip():
            return
        if key == "TIT2" and tags.title is None:
            tags.title = value
        elif key == "TPE1" and tags.artist is None:
            tags.artist = value
        elif key == "TALB" and tags.album is None:
            tags.album = value
        elif key == "TPE2" and tags.album_artist is None:
            tags.album_artist = value
        elif key == "TCON" and tags.genre is None:
            tags.genre = parse_genre(value)
        elif key == "TRCK" and tags.track is None:
            tags.track = parse_leading_int(value)
        elif key == "TPOS" and tags.disc is None:
            tags.disc = parse_leading_int(value)
        elif key in ("TYER", "TDRC", "TORY", "TDOR") and tags.year is None:
            tags.year = parse_year(value)
        elif key == "TLEN" and tags.duration_ms == 0:
            v = value.strip()
            tags.duration_ms = int(v) if v.isdigit() else 0

    def _parse_apic(self, src, data_pos, data_len, major, unsync) -> Optional[PictureRef]:
        head = src.read(data_pos, min(data_len, 1024))
        if unsync:
            head = de_unsync(head)
        if len(head) < 4:
            return None
        enc = head[0]
        if major == 2:
            fmt = head[1:4].decode("latin-1").upper()
            mime = "image/png" if fmt == "PNG" else "image/jpeg"
            p = 4
        else:
            m_end = head.find(b"\x00", 1)
            if m_end < 0:
                return None
            m = head[1:m_end].decode("latin-1").lower()
            if not m or m == "jpg":
                mime = "image/jpeg"
            elif m == "png":
                mime = "image/png"
            elif "/" not in m:
                mime = "image/" + m
            else:
                mime = m
            p = m_end + 1
        if p >= len(head):
            return None
        pic_type = head[p]
        p += 1
        if enc in (1, 2):
            i = p
            desc_end = -1
            while i + 1 < len(head):
                if head[i] == 0 and head[i + 1] == 0:
                    desc_end = i
                    break
                i += 2
            if desc_end < 0:
                return None
            p = desc_end + 2
        else:
            desc_end = head.find(b"\x00", p)
            if desc_end < 0:
                return None
            p = desc_end + 1
        if unsync:
            return PictureRef(data_pos, data_len, mime, pic_type, unsync=True, header_skip=p)
        ln = data_len - p
        if ln <= 0:
            return None
        return PictureRef(data_pos + p, ln, mime, pic_type)

    # MPEG audio frame header + Xing/Info/VBRI -> duration and bitrate.
    def _read_mpeg_info(self, src, audio_start, audio_end, tags):
        scan = src.read(audio_start, 16 * 1024)
        i = 0
        while i + 4 <= len(scan):
            h = self._mpeg_header(scan, i)
            if h is not None:
                nxt = i + h["frame_len"]
                if nxt + 4 > len(scan) or self._mpeg_header(scan, nxt) is not None:
                    self._apply_mpeg(src, audio_start + i, audio_end, h, tags)
                    return
            i += 1

    @staticmethod
    def _mpeg_header(b: bytes, i: int):
        if i + 4 > len(b):
            return None
        b0, b1, b2, b3 = b[i], b[i + 1], b[i + 2], b[i + 3]
        if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
            return None
        ver = {0: 25, 2: 2, 3: 1}.get((b1 >> 3) & 3)
        layer = {1: 3, 2: 2, 3: 1}.get((b1 >> 1) & 3)
        if ver is None or layer is None:
            return None
        br_idx = (b2 >> 4) & 0xF
        sr_idx = (b2 >> 2) & 3
        if br_idx in (0, 15) or sr_idx == 3:
            return None
        pad = (b2 >> 1) & 1
        mono = ((b3 >> 6) & 3) == 3
        if ver == 1:
            br = (_BR_V1_L1, _BR_V1_L2, _BR_V1_L3)[layer - 1][br_idx]
        else:
            br = _BR_V2_L1[br_idx] if layer == 1 else _BR_V2_L23[br_idx]
        sr = _SR_V1[sr_idx] // {1: 1, 2: 2, 25: 4}[ver]
        spf = 384 if layer == 1 else 1152 if layer == 2 else (1152 if ver == 1 else 576)
        if layer == 1:
            frame_len = (12 * br * 1000 // sr + pad) * 4
        else:
            frame_len = spf // 8 * br * 1000 // sr + pad
        if frame_len < 21:
            return None
        return dict(version=ver, layer=layer, br=br, sr=sr, mono=mono, frame_len=frame_len, spf=spf)

    @staticmethod
    def _apply_mpeg(src, frame_start, audio_end, h, tags):
        tags.sample_rate = h["sr"]
        tags.channels = 1 if h["mono"] else 2
        side = (17 if h["mono"] else 32) if h["version"] == 1 else (9 if h["mono"] else 17)
        fr = src.read(frame_start, 4 + 32 + 40)
        audio_bytes = max(0, audio_end - frame_start)
        frames = -1
        nbytes = -1
        xo = 4 + side
        if len(fr) >= xo + 16 and fr[xo:xo + 4] in (b"Xing", b"Info"):
            flags = be32(fr, xo + 4)
            p = xo + 8
            if flags & 1 and len(fr) >= p + 4:
                frames = be32(fr, p)
                p += 4
            if flags & 2 and len(fr) >= p + 4:
                nbytes = be32(fr, p)
        if frames < 0 and len(fr) >= 36 + 18 and fr[36:40] == b"VBRI":
            nbytes = be32(fr, 46)
            frames = be32(fr, 50)
        if frames > 0:
            ms = frames * h["spf"] * 1000 // h["sr"]
            if tags.duration_ms <= 0:
                tags.duration_ms = ms
            b = nbytes if nbytes > 0 else audio_bytes
            if ms > 0:
                tags.bitrate_kbps = b * 8 // ms
        else:
            tags.bitrate_kbps = h["br"]
            if tags.duration_ms <= 0 and h["br"] > 0:
                tags.duration_ms = audio_bytes * 8 // h["br"]

    # ------------------------------------------------------------------ FLAC

    def _read_flac(self, src, tags):
        tags.format = "FLAC"
        pos = self._parse_id3v2(src, 0, AudioTags())
        if src.read(pos, 4) != b"fLaC":
            return
        pos += 4
        picture = None
        for _ in range(128):
            bh = src.read(pos, 4)
            if len(bh) < 4:
                break
            last = bool(bh[0] & 0x80)
            btype = bh[0] & 0x7F
            ln = be24(bh, 1)
            data_pos = pos + 4
            if btype == 0:
                si = src.read(data_pos, 34)
                if len(si) >= 18:
                    b10, b11, b12, b13 = si[10], si[11], si[12], si[13]
                    sr = (b10 << 12) | (b11 << 4) | (b12 >> 4)
                    tags.sample_rate = sr
                    tags.channels = ((b12 >> 1) & 7) + 1
                    tags.bits_per_sample = (((b12 & 1) << 4) | (b13 >> 4)) + 1
                    total = ((b13 & 0xF) << 32) | be32(si, 14)
                    if sr > 0 and total > 0:
                        tags.duration_ms = total * 1000 // sr
            elif btype == 4:
                self._parse_vorbis(src.read(data_pos, min(ln, 1 << 20)), tags)
            elif btype == 6:
                ref = self._parse_flac_picture(src, data_pos, ln)
                if ref and (picture is None or (picture.type != 3 and ref.type == 3)):
                    picture = ref
            pos = data_pos + ln
            if last:
                break
        tags.picture = picture
        if tags.duration_ms > 0:
            tags.bitrate_kbps = src.size * 8 // tags.duration_ms

    @staticmethod
    def _parse_flac_picture(src, data_pos, ln) -> Optional[PictureRef]:
        head = src.read(data_pos, min(ln, 2048))
        if len(head) < 32:
            return None
        p = 0
        ptype = be32(head, p); p += 4
        mime_len = be32(head, p); p += 4
        if p + mime_len > len(head):
            return None
        mime = head[p:p + mime_len].decode("latin-1") or "image/jpeg"
        p += mime_len
        if p + 4 > len(head):
            return None
        desc_len = be32(head, p); p += 4
        if p + desc_len + 20 > len(head):
            return None
        p += desc_len + 16
        data_len = be32(head, p); p += 4
        if data_len <= 0 or p + data_len > ln:
            return None
        return PictureRef(data_pos + p, data_len, mime, ptype)

    @staticmethod
    def _parse_vorbis(b: bytes, tags: AudioTags):
        if len(b) < 8:
            return
        p = 0
        vlen = le32(b, p); p += 4
        if p + vlen + 4 > len(b):
            return
        p += vlen
        n = le32(b, p); p += 4
        for _ in range(n):
            if p + 4 > len(b):
                return
            ln = le32(b, p); p += 4
            if p + ln > len(b):
                return
            s = b[p:p + ln].decode("utf-8", errors="replace")
            p += ln
            k, eq, v = s.partition("=")
            if not eq or not k:
                continue
            k = k.upper()
            v = v.strip()
            if not v:
                continue
            if k == "TITLE" and tags.title is None:
                tags.title = v
            elif k == "ARTIST" and tags.artist is None:
                tags.artist = v
            elif k == "ALBUM" and tags.album is None:
                tags.album = v
            elif k in ("ALBUMARTIST", "ALBUM ARTIST", "ALBUM_ARTIST") and tags.album_artist is None:
                tags.album_artist = v
            elif k == "GENRE" and tags.genre is None:
                tags.genre = v
            elif k in ("DATE", "YEAR", "ORIGINALDATE", "ORIGINALYEAR") and tags.year is None:
                tags.year = parse_year(v)
            elif k == "TRACKNUMBER" and tags.track is None:
                tags.track = parse_leading_int(v)
            elif k == "DISCNUMBER" and tags.disc is None:
                tags.disc = parse_leading_int(v)


# ---------------------------------------------------------------------- file names

_DISC_TRACK = re.compile(r"^(\d{1,2})[-.](\d{1,3})\s*[-._)]?\s+(.+)$")
_TRACK = re.compile(r"^(\d{1,3})\s*[-._)]?\s+(.+)$")


@dataclass
class FileNameInfo:
    disc: Optional[int]
    track: Optional[int]
    artist: Optional[str]
    title: str

    @staticmethod
    def parse(file_name: str) -> "FileNameInfo":
        base = file_name.rsplit(".", 1)[0] if "." in file_name else file_name
        base = base.replace("_", " ").strip()
        disc = track = None
        rest = base
        m = _DISC_TRACK.match(base)
        if m:
            disc, track, rest = int(m.group(1)), int(m.group(2)), m.group(3)
        else:
            m = _TRACK.match(base)
            if m:
                track, rest = int(m.group(1)), m.group(2)
        artist = None
        dash = rest.find(" - ")
        if dash > 0:
            a = rest[:dash].strip()
            if any(c.isalpha() for c in a):
                artist = a
                rest = rest[dash + 3:].strip()
        return FileNameInfo(disc, track, artist, rest.strip() or base)


ID3_GENRES = [
    "Blues", "Classic Rock", "Country", "Dance", "Disco", "Funk", "Grunge", "Hip-Hop", "Jazz", "Metal",
    "New Age", "Oldies", "Other", "Pop", "R&B", "Rap", "Reggae", "Rock", "Techno", "Industrial",
    "Alternative", "Ska", "Death Metal", "Pranks", "Soundtrack", "Euro-Techno", "Ambient", "Trip-Hop", "Vocal", "Jazz+Funk",
    "Fusion", "Trance", "Classical", "Instrumental", "Acid", "House", "Game", "Sound Clip", "Gospel", "Noise",
    "Alternative Rock", "Bass", "Soul", "Punk", "Space", "Meditative", "Instrumental Pop", "Instrumental Rock", "Ethnic", "Gothic",
    "Darkwave", "Techno-Industrial", "Electronic", "Pop-Folk", "Eurodance", "Dream", "Southern Rock", "Comedy", "Cult", "Gangsta",
    "Top 40", "Christian Rap", "Pop/Funk", "Jungle", "Native American", "Cabaret", "New Wave", "Psychedelic", "Rave", "Showtunes",
    "Trailer", "Lo-Fi", "Tribal", "Acid Punk", "Acid Jazz", "Polka", "Retro", "Musical", "Rock & Roll", "Hard Rock",
    "Folk", "Folk-Rock", "National Folk", "Swing", "Fast Fusion", "Bebop", "Latin", "Revival", "Celtic", "Bluegrass",
    "Avantgarde", "Gothic Rock", "Progressive Rock", "Psychedelic Rock", "Symphonic Rock", "Slow Rock", "Big Band", "Chorus", "Easy Listening", "Acoustic",
    "Humour", "Speech", "Chanson", "Opera", "Chamber Music", "Sonata", "Symphony", "Booty Bass", "Primus", "Porn Groove",
    "Satire", "Slow Jam", "Club", "Tango", "Samba", "Folklore", "Ballad", "Power Ballad", "Rhythmic Soul", "Freestyle",
    "Duet", "Punk Rock", "Drum Solo", "A Cappella", "Euro-House", "Dance Hall", "Goa", "Drum & Bass", "Club-House", "Hardcore",
    "Terror", "Indie", "BritPop", "Negerpunk", "Polsk Punk", "Beat", "Christian Gangsta Rap", "Heavy Metal", "Black Metal", "Crossover",
    "Contemporary Christian", "Christian Rock", "Merengue", "Salsa", "Thrash Metal", "Anime", "JPop", "Synthpop",
]
