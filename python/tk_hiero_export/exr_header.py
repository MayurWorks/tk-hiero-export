# MIT License
#
# Copyright (c) 2026 SlateX
#
# Minimal OpenEXR header reader: just enough to learn a plate's size, pixel
# aspect, frame rate, timecode, channels and compression - and to tell whether
# a scanline file is complete - without OpenEXR, OIIO or Hiero. Reads the
# first part's header only.

import os
import struct

_MAGIC = b"\x76\x2f\x31\x01"
_MAX_HEADER = 1 << 20  # a header larger than 1 MB is not a header

COMPRESSIONS = ("none", "rle", "zips", "zip", "piz", "pxr24", "b44", "b44a", "dwaa", "dwab")
# scanlines per chunk, per compression (OpenEXR spec)
_LINES_PER_CHUNK = {"none": 1, "rle": 1, "zips": 1, "zip": 16, "piz": 32, "pxr24": 16,
                    "b44": 32, "b44a": 32, "dwaa": 32, "dwab": 256}
_TILED, _MULTIPART, _DEEP = 0x200, 0x1000, 0x800


def _bcd(value):
    return (value >> 4) * 10 + (value & 0x0F)


def decode_timecode(time_and_flags):
    """SMPTE timecode packed as in the EXR "timecode" attribute ->
    (hours, minutes, seconds, frames, drop_frame)."""
    t = time_and_flags
    frames = _bcd(t & 0x3F)
    drop = bool(t & 0x40)
    seconds = _bcd((t >> 8) & 0x7F)
    minutes = _bcd((t >> 16) & 0x7F)
    hours = _bcd((t >> 24) & 0x3F)
    return hours, minutes, seconds, frames, drop


def encode_timecode(hours, minutes, seconds, frames, drop=False):
    """The inverse of decode_timecode (tests and fixtures)."""
    def bcd(v):
        return ((v // 10) << 4) | (v % 10)
    return (bcd(frames) | (0x40 if drop else 0) | (bcd(seconds) << 8) | (bcd(minutes) << 16)
            | (bcd(hours) << 24))


def _channels(data):
    names, pos = [], 0
    while pos < len(data) and data[pos:pos + 1] != b"\x00":
        end = data.index(b"\x00", pos)
        names.append(data[pos:end].decode("ascii", "replace"))
        pos = end + 1 + 16  # pixel type, pLinear + reserved, x / y sampling
    return names


def read_exr_header(path, max_bytes=None):
    """
    Returns a dict with ``width``, ``height`` (display window), ``data_window``
    ((xmin, ymin, xmax, ymax)), ``pixel_aspect``, ``fps`` (None when the file
    has no framesPerSecond attribute), ``timecode`` ((h, m, s, f, drop) or
    None), ``channels`` (names), ``compression`` (name or None), ``tiled``,
    ``multipart``, ``deep`` and ``header_size`` (bytes up to the offset
    table) - or None if ``path`` is not a readable EXR.
    """
    size = max_bytes or _FIRST_READ
    while True:
        try:
            with open(path, "rb") as handle:
                blob = handle.read(size)
        except (IOError, OSError):
            return None
        if blob[:4] != _MAGIC:
            return None
        header = _parse(blob)
        if header is not _MORE or len(blob) < size or size >= _MAX_HEADER:
            return None if header is _MORE else header
        size = _MAX_HEADER  # a big header (lots of metadata): read it all


_MORE = object()
_FIRST_READ = 1 << 16


def _parse(blob):
    (flags,) = struct.unpack_from("<I", blob, 4)

    attrs = {}
    pos = 8  # magic + version/flags
    try:
        while pos < len(blob):
            end = blob.index(b"\x00", pos)
            name = blob[pos:end].decode("ascii", "replace")
            pos = end + 1
            if not name:  # empty name ends the header
                break
            if pos >= len(blob):
                return _MORE
            end = blob.index(b"\x00", pos)
            kind = blob[pos:end].decode("ascii", "replace")
            pos = end + 1
            (size,) = struct.unpack_from("<i", blob, pos)
            pos += 4
            data = blob[pos:pos + size]
            if len(data) != size:
                return _MORE
            pos += size
            if name in ("displayWindow", "dataWindow") and kind == "box2i" and size == 16:
                attrs[name] = struct.unpack("<4i", data)
            elif name == "pixelAspectRatio" and kind == "float" and size == 4:
                attrs[name] = struct.unpack("<f", data)[0]
            elif name == "framesPerSecond" and kind == "rational" and size == 8:
                num, den = struct.unpack("<iI", data)
                if den:
                    attrs[name] = num / float(den)
            elif name == "timeCode" and kind == "timecode" and size == 8:
                attrs[name] = decode_timecode(struct.unpack("<II", data)[0])
            elif name == "channels" and kind == "chlist":
                attrs[name] = _channels(data)
            elif name == "compression" and kind == "compression" and size == 1:
                index = data[0] if isinstance(data[0], int) else ord(data[0])
                attrs[name] = COMPRESSIONS[index] if index < len(COMPRESSIONS) else None
        else:
            return _MORE  # no end-of-header marker in what was read
    except (ValueError, struct.error, IndexError):
        return _MORE  # ran off the end of what was read

    window = attrs.get("displayWindow") or attrs.get("dataWindow")
    if window is None:
        return None
    return {
        "width": window[2] - window[0] + 1,
        "height": window[3] - window[1] + 1,
        "data_window": attrs.get("dataWindow") or window,
        "display_window": window,
        "pixel_aspect": attrs.get("pixelAspectRatio", 1.0),
        "fps": attrs.get("framesPerSecond"),
        "timecode": attrs.get("timeCode"),
        "channels": attrs.get("channels") or [],
        "compression": attrs.get("compression"),
        "tiled": bool(flags & _TILED),
        "multipart": bool(flags & _MULTIPART),
        "deep": bool(flags & _DEEP),
        "header_size": pos,
    }


def is_complete(path, header=None):
    """
    True when a single-part scanline EXR holds every chunk its offset table
    promises, False when the file is cut short (an interrupted copy or
    render), None when that cannot be told (tiled / multipart / deep / unknown
    compression / unreadable).
    """
    header = header or read_exr_header(path)
    if not header or header["tiled"] or header["multipart"] or header["deep"]:
        return None
    lines = _LINES_PER_CHUNK.get(header["compression"] or "")
    if not lines:
        return None
    ymin, ymax = header["data_window"][1], header["data_window"][3]
    chunks = (ymax - ymin + lines) // lines
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(header["header_size"])
            table = handle.read(8 * chunks)
            if len(table) != 8 * chunks:
                return False
            offsets = struct.unpack("<%dQ" % chunks, table)
            last = max(offsets)
            if last + 8 > size:
                return False
            handle.seek(last)
            chunk_head = handle.read(8)
            if len(chunk_head) != 8:
                return False
            _, data_size = struct.unpack("<ii", chunk_head)
            return last + 8 + data_size <= size and min(offsets) >= header["header_size"]
    except (IOError, OSError, struct.error):
        return None
