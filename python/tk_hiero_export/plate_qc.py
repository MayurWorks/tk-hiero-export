# MIT License
#
# Copyright (c) 2026 SlateX
#
# Plate QC: what is wrong with a plate, found before anyone works on it.
# Cheap first (file sizes from one directory listing), then targeted reads:
#
#   error    unreadable first frame; a frame cut short (its EXR offset table
#            points past the end of the file: an interrupted copy or render);
#            resolution or pixel aspect changing inside the plate; no colour
#            channels
#   warning  frames far smaller than the rest (black, or cut short in a way the
#            header cannot show); identical neighbouring frames (held or
#            duplicated); channels / compression changing inside the plate;
#            frame rate or size not the project's
#   note     first frame not the studio's (1001); overscan; source timecode
#
# Missing and empty frames are the ingest gate's (ingest_checks); they are
# not repeated here. Pure Python: no Nuke, Hiero or ShotGrid.

import hashlib
import os

try:
    from . import exr_header
    from .ingest_checks import Finding
except ImportError:  # unit tests load the files directly
    import exr_header
    from ingest_checks import Finding

DEFAULTS = {
    "tiny_ratio": 0.25,      # a frame under 25% of the median size
    "suspect_ratio": 0.6,    # ... under 60%: its completeness is checked
    "expected_first": 1001,
    "deep": True,            # check every frame's completeness (header + offset
                             # table only: a few KB per frame); False: suspects only
    "max_hash_pairs": 40,    # identical-neighbour checks per plate
}


class QcResult(object):
    def __init__(self):
        self.findings = []
        self.stats = {}

    def add(self, level, message, label=None):
        self.findings.append(Finding(level, label, message))

    @property
    def errors(self):
        return [f.message for f in self.findings if f.level == "error"]

    @property
    def warnings(self):
        return [f.message for f in self.findings if f.level == "warning"]

    @property
    def notes(self):
        return [f.message for f in self.findings if f.level == "note"]

    def summary(self):
        if self.errors:
            return "FAIL: " + self.errors[0]
        if self.warnings:
            return "%d warning%s" % (len(self.warnings), "s" if len(self.warnings) > 1 else "")
        return "ok"


def format_timecode(tc):
    if not tc:
        return None
    h, m, s, f, drop = tc
    return "%02d:%02d:%02d%s%02d" % (h, m, s, ";" if drop else ":", f)


def _ranges(frames):
    """[1001, 1002, 1005] -> "1001-1002, 1005"."""
    out, start, prev = [], None, None
    for f in sorted(frames):
        if start is None:
            start = prev = f
        elif f == prev + 1:
            prev = f
        else:
            out.append((start, prev))
            start = prev = f
    if start is not None:
        out.append((start, prev))
    return ", ".join("%d" % a if a == b else "%d-%d" % (a, b) for a, b in out)


def _md5(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1 << 20)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return 0
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0


def check_plate(sequence, expect=None, settings=None, label=None,
                read_header=exr_header.read_exr_header, is_complete=exr_header.is_complete):
    """
    QC one ingest_scan.PlateSequence. ``expect``: what the project wants -
    width, height, fps (any may be missing). Returns a QcResult.
    """
    cfg = dict(DEFAULTS)
    cfg.update(settings or {})
    expect = expect or {}
    result = QcResult()
    frames = list(sequence.frames)
    if not frames:
        return result

    sizes = {}
    for frame in frames:
        try:
            sizes[frame] = os.path.getsize(sequence.path_for(frame))
        except OSError:
            sizes[frame] = None
    present = dict((f, s) for f, s in sizes.items() if s)
    median = _median(list(present.values()))
    result.stats.update(frames=len(frames), median_size=median)

    first_path = sequence.path_for(frames[0])
    if not os.access(first_path, os.R_OK):
        result.add("error", "first frame is not readable (permissions): %s" % first_path, label)
        return result

    # -- headers: first, middle, last ------------------------------------------------
    picks = sorted(set([frames[0], frames[len(frames) // 2], frames[-1]]))
    headers = dict((f, read_header(sequence.path_for(f))) for f in picks)
    first = headers[frames[0]]
    if first is None:
        result.add("error", "frame %d is not a readable EXR" % frames[0], label)
        return result
    for f in picks[1:]:
        h = headers[f]
        if h is None:
            result.add("error", "frame %d is not a readable EXR" % f, label)
            continue
        if (h["width"], h["height"]) != (first["width"], first["height"]):
            result.add("error", "resolution changes inside the plate: %dx%d at %d, %dx%d at %d" % (
                first["width"], first["height"], frames[0], h["width"], h["height"], f), label)
        elif abs((h["pixel_aspect"] or 1) - (first["pixel_aspect"] or 1)) > 1e-3:
            result.add("error", "pixel aspect changes inside the plate (%g at %d, %g at %d)" % (
                first["pixel_aspect"], frames[0], h["pixel_aspect"], f), label)
        if h["channels"] and first["channels"] and set(h["channels"]) != set(first["channels"]):
            result.add("warning", "channels change inside the plate (frame %d)" % f, label)
        if h["compression"] != first["compression"]:
            result.add("warning", "compression changes inside the plate (%s at %d, %s at %d)" % (
                first["compression"], frames[0], h["compression"], f), label)

    channels = [c.split(".")[-1].upper() for c in first["channels"]]
    if first["channels"] and not {"R", "G", "B"} <= set(channels) and "Y" not in channels:
        result.add("error", "no R, G, B channels (found %s)" % ", ".join(first["channels"][:8]), label)

    result.stats.update(width=first["width"], height=first["height"],
                        pixel_aspect=first["pixel_aspect"], fps=first["fps"],
                        compression=first["compression"],
                        timecode=format_timecode(first["timecode"]))

    # -- completeness: frames that look short, plus first / middle / last ----------------
    tiny = sorted(f for f, s in present.items() if median and s < cfg["tiny_ratio"] * median)
    suspects = set(f for f, s in present.items() if median and s < cfg["suspect_ratio"] * median)
    to_check = sorted(set(frames) if cfg["deep"] else suspects | set(picks))
    cut_short = []
    checked = 0
    for f in to_check:
        if not sizes.get(f):
            continue
        complete = is_complete(sequence.path_for(f), headers.get(f))
        if complete is not None:
            checked += 1
        if complete is False:
            cut_short.append(f)
    result.stats["checked_complete"] = checked
    if cut_short:
        result.add("error", "%d frame(s) cut short (interrupted copy or render?): %s" % (
            len(cut_short), _ranges(cut_short)), label)
    tiny = [f for f in tiny if f not in cut_short]
    if tiny:
        result.add("warning", "%d frame(s) far smaller than the rest (black or damaged?): %s" % (
            len(tiny), _ranges(tiny)), label)

    # -- identical neighbours ---------------------------------------------------------------
    pairs = [(a, b) for a, b in zip(frames, frames[1:])
             if b == a + 1 and present.get(a) and present.get(a) == present.get(b)]
    identical, hashes = [], {}
    for a, b in pairs[:cfg["max_hash_pairs"]]:
        try:
            for f in (a, b):
                if f not in hashes:
                    hashes[f] = _md5(sequence.path_for(f))
        except (IOError, OSError):
            continue
        if hashes[a] == hashes[b]:
            identical.append(b)
    if identical:
        result.add("warning", "%d frame(s) identical to the frame before (held or duplicated): %s" % (
            len(identical), _ranges(identical)), label)

    # -- against the project -------------------------------------------------------------------
    if expect.get("fps") and first["fps"] and abs(float(expect["fps"]) - first["fps"]) > 0.01:
        result.add("warning", "plate is %g fps, the project %g fps" % (first["fps"], float(expect["fps"])),
                   label)
    if expect.get("width") and expect.get("height") and (
            int(expect["width"]), int(expect["height"])) != (first["width"], first["height"]):
        result.add("note", "plate is %dx%d, the project format %dx%d" % (
            first["width"], first["height"], int(expect["width"]), int(expect["height"])), label)
    if cfg["expected_first"] and frames[0] != int(cfg["expected_first"]):
        result.add("note", "plate starts at %d, not %d" % (frames[0], int(cfg["expected_first"])), label)
    dw, disp = first["data_window"], first["display_window"]
    if dw[0] < disp[0] or dw[1] < disp[1] or dw[2] > disp[2] or dw[3] > disp[3]:
        result.add("note", "plate has overscan (data window larger than the image)", label)
    if first["timecode"]:
        result.add("note", "source timecode %s" % format_timecode(first["timecode"]), label)
    return result
