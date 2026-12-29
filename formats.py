"""Find the ready-made JPEGs inside camera files without decoding the RAW.

A Canon CR3 holds a 160x120 thumbnail, a 1620x1080 preview and a full-size JPEG
in its first few megabytes. The camera's own JPGs hold the first two as well.
A Fuji RAF starts with one JPEG: full size on some bodies, about 1920 wide on
others. A Nikon NEF holds a full-size JPEG, and newer bodies add a medium one.
Reading only those byte ranges is what makes browsing a card fast.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

HEAD_BYTES = 128 * 1024  # covers the metadata, thumbnail and preview header of a CR3

_CANON_META = bytes.fromhex("85c0b687820f11e08111f4ce462b6a48")
_CANON_PREVIEW = bytes.fromhex("eaf42b5e1c984b88b9fbb7dc406e4d16")
_CONTAINERS = {b"trak", b"mdia", b"minf", b"stbl"}


@dataclass
class Info:
    """Where things are in one file. Ranges are (offset, length)."""

    orientation: int = 1
    thumb: bytes | None = None
    preview: tuple[int, int] | None = None
    preview_orientation: int = 1
    full: tuple[int, int] | None = None
    full_orientation: int = 1
    size: tuple[int, int] | None = None  # full-size pixels, before turning
    soft: bool = False  # the JPEG inside is much smaller than the RAW
    exif: dict = field(default_factory=dict)


class _Reader:
    """Serves small reads from the file's first bytes, and seeks only past them."""

    def __init__(self, fh, size: int):
        self.fh = fh
        self.size = size
        self.head = fh.read(min(HEAD_BYTES, size))
        self.near, self.near_at = b"", 0  # the last place read past the head

    def read(self, offset: int, length: int) -> bytes:
        if offset + length <= len(self.head):
            return self.head[offset : offset + length]
        at = offset - self.near_at
        if at < 0 or at + length > len(self.near):
            self.fh.seek(offset)
            self.near, self.near_at, at = self.fh.read(max(length, 4096)), offset, 0
        return self.near[at : at + length]


def parse(fh, size: int, ext: str) -> Info:
    reader = _Reader(fh, size)
    ext = ext.lower()
    if ext == ".cr3":
        return _parse_cr3(reader)
    if ext == ".cr2":
        return _parse_cr2(reader)
    if ext == ".raf":
        return _parse_raf(reader)
    if ext == ".nef":
        return _parse_nef(reader)
    return _parse_jpg(reader)


# --- TIFF / EXIF -----------------------------------------------------------

_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}


class _Tiff:
    def __init__(self, read, base: int = 0):
        self._read = read
        self._base = base
        header = self.read(0, 8)
        self.end = "<" if header[:2] == b"II" else ">"
        self.first_ifd = struct.unpack(self.end + "I", header[4:8])[0]

    def read(self, offset: int, length: int) -> bytes:
        return self._read(self._base + offset, length)

    def ifd(self, offset: int) -> tuple[dict, int]:
        """Return ({tag: value}, offset of the next IFD)."""
        count = struct.unpack(self.end + "H", self.read(offset, 2))[0]
        raw = self.read(offset + 2, count * 12 + 4)
        tags = {}
        for i in range(count):
            entry = raw[i * 12 : i * 12 + 12]
            tag, typ, n = struct.unpack(self.end + "HHI", entry[:8])
            length = _TYPE_SIZE.get(typ, 0) * n
            if tag == 0x927C:  # the maker's own notes: only say where they are
                tags[tag] = struct.unpack(self.end + "I", entry[8:12])[0]
                continue
            if not length or length > 512:
                continue  # nothing this app needs is that long
            data = entry[8 : 8 + length]
            if length > 4:
                data = self.read(struct.unpack(self.end + "I", entry[8:12])[0], length)
            tags[tag] = self._value(typ, n, data)
        nxt = raw[count * 12 : count * 12 + 4]
        return tags, struct.unpack(self.end + "I", nxt)[0] if len(nxt) == 4 else 0

    def _value(self, typ: int, n: int, data: bytes):
        if typ == 2:
            return data.split(b"\0")[0].decode("latin-1").strip()
        if typ in (5, 10):
            a, b = struct.unpack(self.end + ("II" if typ == 5 else "ii"), data[:8])
            return a / b if b else 0.0
        fmt = {1: "B", 3: "H", 4: "I", 7: "B", 9: "i"}[typ]
        values = struct.unpack(f"{self.end}{n}{fmt}", data)
        return values[0] if n == 1 else values


def _exif_summary(tags: dict) -> dict:
    out = {}
    exposure = tags.get(0x829A)
    if exposure:
        out["shutter"] = f"1/{round(1 / exposure)}" if exposure < 0.3 else f"{exposure:g}s"
    if tags.get(0x829D):
        out["aperture"] = f"f/{tags[0x829D]:.2g}" if tags[0x829D] < 10 else f"f/{tags[0x829D]:.0f}"
    iso = tags.get(0x8827)
    if iso:
        out["iso"] = iso[0] if isinstance(iso, tuple) else iso
    if tags.get(0x920A):
        out["focal"] = f"{tags[0x920A]:.0f}mm"
    if tags.get(0x9003):
        out["taken"] = tags[0x9003]
    return out


# --- CR3 -------------------------------------------------------------------


def _boxes(read, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        header = read(pos, 16)
        if len(header) < 16:
            return
        size, kind = struct.unpack(">I4s", header[:8])
        body = pos + 8
        if size == 1:
            size = struct.unpack(">Q", header[8:16])[0]
            body = pos + 16
        elif size == 0:
            size = end - pos
        if size < 8:
            return
        yield kind, body, pos + size
        pos += size


def _parse_cr3(r: _Reader) -> Info:
    info = Info()
    for kind, body, end in _boxes(r.read, 0, r.size):
        if kind == b"moov":
            _parse_moov(r, body, end, info)
        elif kind == b"uuid" and r.read(body, 16) == _CANON_PREVIEW:
            # uuid, 8 bytes, then a PRVW box whose JPEG starts 24 bytes in
            box = r.read(body + 24, 24)
            if box[4:8] == b"PRVW":
                info.preview = (body + 48, struct.unpack(">I", box[20:24])[0])
        elif kind == b"mdat":
            break
    info.preview_orientation = info.full_orientation = info.orientation
    return info


def _parse_moov(r: _Reader, start: int, end: int, info: Info) -> None:
    tracks = []
    for kind, body, stop in _boxes(r.read, start, end):
        if kind == b"uuid" and r.read(body, 16) == _CANON_META:
            for name, b2, e2 in _boxes(r.read, body + 16, stop):
                data = r.read(b2, e2 - b2) if name in (b"CMT1", b"CMT2", b"THMB") else b""
                if name == b"THMB":
                    soi = data.find(b"\xff\xd8", 0, 64)
                    if soi >= 0:
                        info.thumb = data[soi:]
                elif data:
                    tiff = _Tiff(lambda o, n, d=data: d[o : o + n])
                    tags, _ = tiff.ifd(tiff.first_ifd)
                    if name == b"CMT1":
                        info.orientation = _orientation(tags)
                        info.size = _size(tags, 0x100, 0x101)
                    else:
                        info.exif = _exif_summary(tags)
        elif kind == b"trak":
            found = {}
            _find_sample(r, body, stop, found)
            tracks.append(found)
    # The first track is always the full-size JPEG.
    if tracks and "offset" in tracks[0] and "size" in tracks[0]:
        offset, size = tracks[0]["offset"], tracks[0]["size"]
        if r.read(offset, 2) == b"\xff\xd8":
            info.full = (offset, size)


def _find_sample(r: _Reader, start: int, end: int, found: dict) -> None:
    for kind, body, stop in _boxes(r.read, start, end):
        if kind in _CONTAINERS:
            _find_sample(r, body, stop, found)
        elif kind == b"stsz":
            fixed, count = struct.unpack(">II", r.read(body + 4, 8))
            if count:
                found["size"] = fixed or struct.unpack(">I", r.read(body + 12, 4))[0]
        elif kind == b"co64":
            found["offset"] = struct.unpack(">Q", r.read(body + 8, 8))[0]
        elif kind == b"stco":
            found["offset"] = struct.unpack(">I", r.read(body + 8, 4))[0]


def _orientation(tags: dict) -> int:
    value = tags.get(0x112, 1)
    return value if value in (1, 2, 3, 4, 5, 6, 7, 8) else 1


def _size(tags: dict, width: int, height: int) -> tuple[int, int] | None:
    w, h = tags.get(width), tags.get(height)
    return (w, h) if isinstance(w, int) and isinstance(h, int) and w and h else None


# --- CR2 (older Canon bodies) ----------------------------------------------


def _parse_cr2(r: _Reader) -> Info:
    info = Info()
    tiff = _Tiff(r.read)
    ifd0, nxt = tiff.ifd(tiff.first_ifd)
    info.orientation = info.full_orientation = info.preview_orientation = _orientation(ifd0)
    info.size = _size(ifd0, 0x100, 0x101)
    if ifd0.get(0x111) and ifd0.get(0x117):
        info.full = (ifd0[0x111], ifd0[0x117])
    if ifd0.get(0x8769):
        info.exif = _exif_summary(tiff.ifd(ifd0[0x8769])[0])
    if nxt:
        ifd1, _ = tiff.ifd(nxt)
        if ifd1.get(0x201) and ifd1.get(0x202):
            info.thumb = r.read(ifd1[0x201], ifd1[0x202])
    return info


# --- JPG -------------------------------------------------------------------


_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _parse_jpg(r: _Reader, start: int = 0, length: int | None = None) -> Info:
    # The browser turns whole JPG files the right way up from their own EXIF, so
    # full_orientation stays 1 here.
    info = Info(full=(start, r.size if length is None else length))
    pos = start + 2
    while True:
        marker = r.read(pos, 4)
        if len(marker) < 4 or marker[0] != 0xFF or marker[1] in (0xDA, 0xD9):
            break
        length = struct.unpack(">H", marker[2:4])[0]
        body = pos + 4
        if marker[1] == 0xE1 and r.read(body, 6) == b"Exif\0\0":
            _parse_jpg_exif(r, body + 6, info)
        elif marker[1] == 0xE2 and r.read(body, 4) == b"MPF\0":
            _parse_mpf(r, body + 4, info)
        elif marker[1] in _SOF:
            height, width = struct.unpack(">HH", r.read(body + 1, 4))
            info.size = (width, height)
        pos += 2 + length
    return info


def _parse_jpg_exif(r: _Reader, base: int, info: Info) -> None:
    tiff = _Tiff(r.read, base)
    ifd0, nxt = tiff.ifd(tiff.first_ifd)
    info.orientation = _orientation(ifd0)
    if ifd0.get(0x8769):
        exif, _ = tiff.ifd(ifd0[0x8769])
        info.exif = _exif_summary(exif)
    if nxt:
        ifd1, _ = tiff.ifd(nxt)
        if ifd1.get(0x201) and ifd1.get(0x202):
            info.thumb = tiff.read(ifd1[0x201], ifd1[0x202])


def _parse_mpf(r: _Reader, base: int, info: Info) -> None:
    """Many JPGs carry smaller copies after the main image, 1620x1080 for Canon."""
    tiff = _Tiff(r.read, base)
    tags, _ = tiff.ifd(tiff.first_ifd)
    entries = tags.get(0xB002)
    if not entries or len(entries) < 32:
        return
    copies = [struct.unpack(tiff.end + "II", bytes(entries[i + 4 : i + 12])) for i in range(16, len(entries) - 15, 16)]
    size, offset = max(copies)
    # A JPG saved again by another program can still list copies that it no longer holds.
    if offset and size and base + offset + size <= r.size:
        info.preview = (base + offset, size)
        info.preview_orientation = info.orientation


# --- RAF (Fuji) --------------------------------------------------------------


def _parse_raf(r: _Reader) -> Info:
    if r.read(0, 15) != b"FUJIFILMCCD-RAW":
        raise ValueError("Not a Fuji RAW")
    jpeg, jpeg_length, meta, meta_length = struct.unpack(">IIII", r.read(84, 16))
    info = _parse_jpg(r, jpeg, jpeg_length)
    inside = info.size
    raw_size = _raf_size(r.read(meta, min(meta_length, 4096)))
    if inside and max(inside) <= 2600:
        info.preview = info.full  # turned by its own EXIF, like any whole JPG
    if inside and raw_size:
        info.soft = max(inside) < 0.8 * max(raw_size)
        info.size = raw_size if info.soft else inside
    return info


def _raf_size(data: bytes) -> tuple[int, int] | None:
    """The size after cropping, from Fuji's own list of (tag, length, value)."""
    if len(data) < 4:
        return None
    found, pos = {}, 4
    for _ in range(min(struct.unpack(">I", data[:4])[0], 255)):
        if pos + 8 > len(data):
            break
        tag, length, height, width = struct.unpack(">HHHH", data[pos : pos + 8])
        found[tag] = (width, height)
        pos += 4 + length
    return found.get(0x111) or found.get(0x121) or found.get(0x100)


# --- NEF (Nikon) -------------------------------------------------------------


def _parse_nef(r: _Reader) -> Info:
    tiff = _Tiff(r.read)
    ifd0, _ = tiff.ifd(tiff.first_ifd)
    info = Info(orientation=_orientation(ifd0))
    info.full_orientation = info.preview_orientation = info.orientation

    jpegs, raw_size = [], None
    subs = ifd0.get(0x14A, ())
    for offset in subs if isinstance(subs, tuple) else (subs,):
        tags, _ = tiff.ifd(offset)
        if tags.get(0x201) and tags.get(0x202):
            size = _parse_jpg(r, tags[0x201], tags[0x202]).size
            if size:
                jpegs.append((max(size), size, (tags[0x201], tags[0x202])))
        elif size := _size(tags, 0x100, 0x101):
            raw_size = max(raw_size or size, size)
    if jpegs:
        jpegs.sort()
        longest, info.size, info.full = jpegs[-1]
        info.preview = next((span for long, _, span in jpegs if 1400 <= long <= 2600), None)
        if raw_size and longest < 0.8 * max(raw_size):
            info.soft, info.size = True, raw_size

    if ifd0.get(0x8769):
        exif, _ = tiff.ifd(ifd0[0x8769])
        info.exif = _exif_summary(exif)
        if exif.get(0x927C):
            info.thumb = _nikon_thumb(r, exif[0x927C])
    return info


def _nikon_thumb(r: _Reader, notes: int) -> bytes | None:
    """The JPEG of about 600 pixels in Nikon's notes, which are a TIFF of their own."""
    if r.read(notes, 6) != b"Nikon\0":
        return None
    tiff = _Tiff(r.read, notes + 10)
    where = tiff.ifd(tiff.first_ifd)[0].get(0x11)
    small = tiff.ifd(where)[0] if where else {}
    return tiff.read(small[0x201], small[0x202]) if small.get(0x201) and small.get(0x202) else None
