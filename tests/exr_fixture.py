"""Writes small but structurally valid scanline OpenEXR files for tests:
a real header, a real offset table and chunks of filler bytes."""
import os
import struct

COMPRESSION = {"none": 0, "rle": 1, "zips": 2, "zip": 3, "piz": 4, "pxr24": 5, "b44": 6,
               "b44a": 7, "dwaa": 8, "dwab": 9}
LINES = {"none": 1, "rle": 1, "zips": 1, "zip": 16, "piz": 32, "pxr24": 16, "b44": 32,
         "b44a": 32, "dwaa": 32, "dwab": 256}


def _attr(name, kind, data):
    return name.encode() + b"\x00" + kind.encode() + b"\x00" + struct.pack("<i", len(data)) + data


def write_exr(path, width=64, height=48, compression="zip", fps=None, timecode=None,
              channels=("B", "G", "R"), chunk_bytes=200, truncate_by=0, fill=b"x",
              overscan=0):
    chlist = b"".join(c.encode() + b"\x00" + struct.pack("<iB3xii", 1, 0, 1, 1) for c in channels) + b"\x00"
    disp = (0, 0, width - 1, height - 1)
    data = (-overscan, -overscan, width - 1 + overscan, height - 1 + overscan)
    head = b"\x76\x2f\x31\x01" + struct.pack("<I", 2)
    head += _attr("channels", "chlist", chlist)
    head += _attr("compression", "compression", bytes([COMPRESSION[compression]]))
    head += _attr("dataWindow", "box2i", struct.pack("<4i", *data))
    head += _attr("displayWindow", "box2i", struct.pack("<4i", *disp))
    head += _attr("lineOrder", "lineOrder", b"\x00")
    head += _attr("pixelAspectRatio", "float", struct.pack("<f", 1.0))
    head += _attr("screenWindowCenter", "v2f", struct.pack("<2f", 0, 0))
    head += _attr("screenWindowWidth", "float", struct.pack("<f", 1.0))
    if fps:
        head += _attr("framesPerSecond", "rational", struct.pack("<iI", int(round(fps * 1000)), 1000))
    if timecode is not None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "exr_header_t", os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export",
                                         "exr_header.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        head += _attr("timeCode", "timecode", struct.pack("<II", mod.encode_timecode(*timecode), 0))
    head += b"\x00"
    rows = data[3] - data[1] + 1
    chunks = (rows + LINES[compression] - 1) // LINES[compression]
    table_end = len(head) + 8 * chunks
    offsets, body, pos = [], b"", table_end
    for i in range(chunks):
        chunk = struct.pack("<ii", data[1] + i * LINES[compression], chunk_bytes) + (fill * chunk_bytes)[:chunk_bytes]
        offsets.append(pos)
        body += chunk
        pos += len(chunk)
    blob = head + struct.pack("<%dQ" % chunks, *offsets) + body
    if truncate_by:
        blob = blob[:-truncate_by]
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    with open(path, "wb") as handle:
        handle.write(blob)
    return path


def write_sequence(folder, name, first, last, **kw):
    """name.####.exr for first..last; kw per frame via callables allowed."""
    paths = []
    for frame in range(first, last + 1):
        args = dict((k, v(frame) if callable(v) else v) for k, v in kw.items())
        paths.append(write_exr(os.path.join(folder, "%s.%04d.exr" % (name, frame)), **args))
    return paths
