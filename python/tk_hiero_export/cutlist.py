# MIT License
#
# Copyright (c) 2026 SlateX
#
# Editorial cut lists -> cut order, durations, source timecode per shot.
#
#   .edl              CMX 3600 (Avid, Resolve, Premiere): events, dissolves,
#                     FROM CLIP NAME / LOC / SOURCE FILE comments, ASC CDL
#   .xml              Final Cut Pro 7 XML / xmeml (Premiere, Resolve)
#   .fcpxml           Final Cut Pro X (primary storyline)
#   .otio             OpenTimelineIO JSON (no opentimelineio module needed)
#
# A shot is recognised in the locator, clip name, file name or reel of an
# event, by the studio's shot-code pattern (or a Shot ShotGrid already has).
# align() then places the edit on the plate: by the plate's own EXR timecode
# when it has one, else by the handles.
#
# Pure Python: no Hiero, no Nuke, no ShotGrid.

import json
import os
import re
from xml.etree import ElementTree

try:
    from . import ingest_naming
except ImportError:  # unit tests load the files directly
    import ingest_naming

EXTENSIONS = (".edl", ".xml", ".fcpxml", ".otio")


# -- timecode ------------------------------------------------------------------------
def _nominal(fps):
    return int(round(float(fps)))


def _is_drop(fps):
    return abs(float(fps) - 29.97) < 0.01 or abs(float(fps) - 59.94) < 0.01


def tc_to_frames(tc, fps):
    """"01:00:10:12" (";" = drop frame) -> frame count at ``fps``."""
    match = re.match(r"^(\d{1,2})[:;.](\d{2})[:;.](\d{2})([:;.])(\d{2,3})$", tc.strip())
    if not match:
        raise ValueError("not a timecode: %r" % tc)
    h, m, s, sep, f = match.groups()
    h, m, s, f = int(h), int(m), int(s), int(f)
    base = _nominal(fps)
    frames = ((h * 60 + m) * 60 + s) * base + f
    if sep == ";" or (_is_drop(fps) and sep == ";"):
        drop = 2 if base == 30 else 4
        minutes = h * 60 + m
        frames -= drop * (minutes - minutes // 10)
    return frames


def frames_to_tc(frames, fps, drop=False):
    base = _nominal(fps)
    if drop and _is_drop(fps):
        d = 2 if base == 30 else 4
        per10 = base * 600 - d * 9
        tens, rem = divmod(frames, per10)
        if rem > d:
            frames += d * 9 * tens + d * ((rem - d) // (base * 60 - d))
        else:
            frames += d * 9 * tens
    f = frames % base
    s = (frames // base) % 60
    m = (frames // (base * 60)) % 60
    h = frames // (base * 3600)
    return "%02d:%02d:%02d%s%02d" % (h, m, s, ";" if drop else ":", f)


# -- data ----------------------------------------------------------------------------
class CutEvent(object):
    """One shot-length piece of the edit. rec_out / src_out are exclusive."""

    def __init__(self, index, name=None, reel=None, rec_in=0, rec_out=0, src_in=None, src_out=None,
                 fps=24.0, path=None, locators=(), comments=(), cdl=None, speed=None):
        self.index = index
        self.name = name
        self.reel = reel
        self.rec_in, self.rec_out = rec_in, rec_out
        self.src_in, self.src_out = src_in, src_out
        self.fps = fps
        self.path = path
        self.locators = list(locators)
        self.comments = list(comments)
        self.cdl = cdl
        self.speed = speed
        self.shot = None

    @property
    def duration(self):
        return self.rec_out - self.rec_in

    def tc(self, frames):
        return frames_to_tc(frames, self.fps) if frames is not None else None

    def texts(self):
        """Where a shot name may be written, most telling first."""
        out = list(self.locators)
        for value in (self.name, self.path and os.path.basename(self.path), self.reel):
            if value:
                out.append(value)
        return out

    def __repr__(self):
        return "<CutEvent %d %s rec %d-%d src %s>" % (self.index, self.shot or self.name,
                                                       self.rec_in, self.rec_out, self.src_in)


class CutList(object):
    def __init__(self, path, fmt, fps, events, title=None, start=0):
        self.path = path
        self.format = fmt
        self.fps = fps
        self.events = events
        self.title = title
        self.start = start            # record frame of the first event
        self.warnings = []

    @property
    def name(self):
        return os.path.basename(self.path) if self.path else self.title or "cut list"


class CutInfo(object):
    """What an item takes from the cut list (or the sheet's Cut columns)."""

    def __init__(self, order=None, cut_in=None, cut_out=None, duration=None, rec_in=None,
                 rec_out=None, src_in_tc=None, src_out_tc=None, rec_in_tc=None, rec_out_tc=None,
                 source=None, method=None, cdl=None):
        self.order = order
        self.cut_in, self.cut_out = cut_in, cut_out
        self.duration = duration
        self.rec_in, self.rec_out = rec_in, rec_out          # edit frames, inclusive, from 1
        self.src_in_tc, self.src_out_tc = src_in_tc, src_out_tc
        self.rec_in_tc, self.rec_out_tc = rec_in_tc, rec_out_tc
        self.source = source                                  # file name or "sheet"
        self.method = method                                  # timecode / handles / sheet
        self.cdl = cdl

    def as_dict(self):
        return dict(self.__dict__)


# -- parsing -------------------------------------------------------------------------
def load(path, fps=24.0):
    """Parse any supported cut list by its extension."""
    ext = os.path.splitext(path)[1].lower()
    with open(path, "rb") as handle:
        raw = handle.read()
    text = raw.decode("utf-8-sig", "replace")
    if ext == ".edl":
        return parse_edl(text, fps, path)
    if ext == ".otio":
        return parse_otio(text, fps, path)
    if ext == ".fcpxml":
        return parse_fcpxml(text, fps, path)
    if ext == ".xml":
        if "<fcpxml" in text[:2000]:
            return parse_fcpxml(text, fps, path)
        return parse_xmeml(text, fps, path)
    raise ValueError("not a cut list this ingest reads: %s (.edl .xml .fcpxml .otio)" % path)


_EDL_EVENT = re.compile(
    r"^(?P<num>\d{1,6})\s+(?P<reel>\S+)\s+(?P<track>\S+)\s+(?P<trans>C|D|W\d+|K[BO]?\d*)"
    r"(?:\s+(?P<dur>\d+))?\s+(?P<si>\d{2}:\d{2}:\d{2}[:;]\d{2})\s+(?P<so>\d{2}:\d{2}:\d{2}[:;]\d{2})"
    r"\s+(?P<ri>\d{2}:\d{2}:\d{2}[:;]\d{2})\s+(?P<ro>\d{2}:\d{2}:\d{2}[:;]\d{2})\s*$")
_SOP = re.compile(r"\(\s*([-\d.e]+)\s+([-\d.e]+)\s+([-\d.e]+)\s*\)")


def parse_edl(text, fps=24.0, path=None):
    title, events, current = None, [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("TITLE:"):
            title = line.split(":", 1)[1].strip()
            continue
        if upper.startswith("FCM:"):
            continue
        match = _EDL_EVENT.match(line)
        if match:
            g = match.groupdict()
            if not (g["track"].upper().startswith("V") or g["track"].upper() == "B"):
                current = None  # audio only
                continue
            num = int(g["num"])
            event = CutEvent(
                0, reel=g["reel"], fps=fps,
                src_in=tc_to_frames(g["si"], fps), src_out=tc_to_frames(g["so"], fps),
                rec_in=tc_to_frames(g["ri"], fps), rec_out=tc_to_frames(g["ro"], fps))
            event.number = num
            if events and getattr(events[-1], "number", None) == num and events[-1].duration <= 0:
                # a dissolve / wipe: the zero-length first line is the outgoing
                # side; the second line is the clip that stays
                events.pop()
            events.append(event)  # zero-length lines are dropped at the end
            current = event
            continue
        if current is None:
            continue
        if line.startswith("*"):
            body = line.lstrip("*").strip()
            key, _, value = body.partition(":")
            key = key.strip().upper()
            value = value.strip()
            if key in ("FROM CLIP NAME", "TO CLIP NAME", "CLIP NAME"):
                if key != "FROM CLIP NAME" or not current.name:
                    current.name = value
            elif key == "LOC":
                parts = value.split(None, 2)
                if len(parts) == 3:
                    current.locators.append(parts[2].strip())
                elif len(parts) == 2:
                    current.locators.append(parts[1].strip())
            elif key in ("SOURCE FILE", "FROM FILE", "FILE"):
                current.path = value
            elif body.upper().startswith("ASC_SOP"):
                nums = _SOP.findall(body)
                if len(nums) == 3:
                    current.cdl = dict(current.cdl or {}, slope=[float(x) for x in nums[0]],
                                       offset=[float(x) for x in nums[1]],
                                       power=[float(x) for x in nums[2]])
            elif body.upper().startswith("ASC_SAT"):
                try:
                    current.cdl = dict(current.cdl or {}, sat=float(body.split()[-1]))
                except ValueError:
                    pass
            else:
                current.comments.append(body)
        elif line.upper().startswith("M2"):
            parts = line.split()
            try:
                current.speed = float(parts[2]) / float(fps)
            except (IndexError, ValueError):
                pass
    events = [e for e in events if e.duration > 0]
    for i, e in enumerate(events, 1):
        e.index = i
    cut = CutList(path, "edl", fps, events, title, events[0].rec_in if events else 0)
    return cut


def _int(node, tag, default=None):
    found = node.find(tag)
    try:
        return int(found.text) if found is not None and found.text is not None else default
    except ValueError:
        return default


def _rate(node, fallback):
    rate = node.find("rate")
    if rate is None:
        return fallback
    base = _int(rate, "timebase", None)
    if not base:
        return fallback
    ntsc = (rate.findtext("ntsc") or "").strip().upper() == "TRUE"
    return base * 1000 / 1001.0 if ntsc else float(base)


def _url_to_path(url):
    if not url:
        return None
    from urllib.parse import unquote as _unquote, urlparse

    def unquote(text):  # keep printf frame tokens (%04d) as they are
        return re.sub("\x00(\\d+)d", "%\\1d", _unquote(re.sub(r"%(0\d)d", "\x00\\1d", text)))
    if url.startswith("file:"):
        parsed = urlparse(url)
        path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc not in ("localhost",):
            path = "//" + parsed.netloc + path
        return path
    return unquote(url)


def parse_xmeml(text, fps=24.0, path=None):
    root = ElementTree.fromstring(text)
    sequence = root.find(".//sequence")
    if sequence is None:
        raise ValueError("no <sequence> in %s" % (path or "the XML"))
    fps = _rate(sequence, fps)
    seq_start = 0
    tcode = sequence.find("timecode")
    if tcode is not None:
        seq_start = _int(tcode, "frame", 0) or 0
    files = {}
    for f in root.iter("file"):
        if f.get("id") and (f.find("pathurl") is not None or f.find("name") is not None):
            files[f.get("id")] = f
    events = []
    tracks = sequence.findall("./media/video/track")
    for t_index, track in enumerate(tracks):
        for clip in track.findall("clipitem"):
            if (clip.findtext("enabled") or "TRUE").strip().upper() == "FALSE":
                continue
            start, end = _int(clip, "start", -1), _int(clip, "end", -1)
            c_in, c_out = _int(clip, "in", 0), _int(clip, "out", 0)
            if start is None or end is None or start < 0 or end < 0:
                # a transition boundary: the clip's own length still holds
                if start is not None and start >= 0:
                    end = start + (c_out - c_in)
                elif end is not None and end >= 0:
                    start = end - (c_out - c_in)
                else:
                    continue
            ref = clip.find("file")
            fnode = files.get(ref.get("id")) if ref is not None else None
            if fnode is None:
                fnode = ref
            file_path, src_tc0 = None, 0
            if fnode is not None:
                file_path = _url_to_path(fnode.findtext("pathurl")) or fnode.findtext("name")
                ftc = fnode.find("timecode")
                if ftc is not None:
                    src_tc0 = _int(ftc, "frame", 0) or 0
            markers = [m.findtext("name") or m.findtext("comment") or "" for m in clip.findall("marker")]
            event = CutEvent(0, name=clip.findtext("name"), reel=None, fps=fps, path=file_path,
                             rec_in=seq_start + start, rec_out=seq_start + end,
                             src_in=src_tc0 + c_in, src_out=src_tc0 + c_out,
                             locators=[m for m in markers if m])
            event.track = t_index
            events.append(event)
    events.sort(key=lambda e: (e.rec_in, -getattr(e, "track", 0)))
    for i, e in enumerate(events, 1):
        e.index = i
    return CutList(path, "xml", fps, events, sequence.findtext("name"),
                   events[0].rec_in if events else seq_start)


def _rational(value, default=0.0):
    """FCPX time "1001/24000s", "10s", "0s" -> seconds."""
    if not value:
        return default
    value = value.strip().rstrip("s")
    if "/" in value:
        num, den = value.split("/", 1)
        return float(num) / float(den)
    return float(value)


def parse_fcpxml(text, fps=24.0, path=None):
    root = ElementTree.fromstring(text)
    formats = dict((f.get("id"), f) for f in root.iter("format"))
    assets = {}
    for a in root.iter("asset"):
        src = a.get("src")
        rep = a.find("media-rep")
        if rep is not None and rep.get("src"):
            src = rep.get("src")
        assets[a.get("id")] = (src, a.get("start"))
    sequence = root.find(".//sequence")
    if sequence is None:
        raise ValueError("no <sequence> in %s" % (path or "the FCPXML"))
    fmt = formats.get(sequence.get("format"))
    if fmt is not None and fmt.get("frameDuration"):
        fps = 1.0 / _rational(fmt.get("frameDuration"))
    seq_tc = _rational(sequence.get("tcStart"))
    spine = sequence.find("spine")
    events = []
    for node in list(spine) if spine is not None else []:
        tag = node.tag
        if tag in ("gap", "transition"):
            continue
        if tag not in ("asset-clip", "clip", "ref-clip", "mc-clip", "sync-clip", "video"):
            continue
        offset = _rational(node.get("offset"))
        duration = _rational(node.get("duration"))
        start = _rational(node.get("start"))
        src, asset_start = assets.get(node.get("ref"), (None, None))
        if src is None:
            inner = node.find("video")
            if inner is None:
                inner = node.find("asset-clip")
            if inner is not None:
                src, asset_start = assets.get(inner.get("ref"), (None, None))
        markers = [m.get("value") for m in node.iter("marker") if m.get("value")]
        rec_in = int(round((offset) * fps))
        event = CutEvent(0, name=node.get("name"), fps=fps, path=_url_to_path(src),
                         rec_in=rec_in, rec_out=rec_in + int(round(duration * fps)),
                         src_in=int(round(start * fps)),
                         src_out=int(round((start + duration) * fps)), locators=markers)
        events.append(event)
    for i, e in enumerate(events, 1):
        e.index = i
    return CutList(path, "fcpxml", round(fps, 3), events, sequence.get("name") or None,
                   int(round(seq_tc * fps)))


def _rt(value, fps):
    """OTIO RationalTime dict -> frames at ``fps``."""
    if not value:
        return 0
    rate = float(value.get("rate") or fps)
    return int(round(float(value.get("value") or 0) * fps / rate))


def parse_otio(text, fps=24.0, path=None):
    data = json.loads(text)
    schema = data.get("OTIO_SCHEMA", "")
    if not schema.startswith("Timeline"):
        raise ValueError("not an OTIO timeline: %s" % schema)
    tracks = data.get("tracks") or {}
    children = tracks.get("children") or []
    rates = []
    for track in children:
        for item in track.get("children") or []:
            rng = item.get("source_range") or {}
            if rng.get("duration", {}).get("rate"):
                rates.append(float(rng["duration"]["rate"]))
    if rates:
        fps = rates[0]
    start = _rt((data.get("global_start_time") or {}), fps) if data.get("global_start_time") else 0
    events = []
    for t_index, track in enumerate(children):
        if (track.get("kind") or "Video") != "Video" or not track.get("enabled", True):
            continue
        record = start
        for item in track.get("children") or []:
            kind = (item.get("OTIO_SCHEMA") or "").split(".")[0]
            rng = item.get("source_range") or {}
            length = _rt(rng.get("duration"), fps)
            if kind == "Transition":
                continue
            if kind == "Gap":
                record += length
                continue
            if kind not in ("Clip", "Stack"):
                record += length
                continue
            ref = item.get("media_reference") or {}
            refs = item.get("media_references") or {}
            if refs:
                ref = refs.get(item.get("active_media_reference_key") or "DEFAULT_MEDIA") or ref
            src_in = _rt(rng.get("start_time"), fps)
            markers = [m.get("name") for m in item.get("markers") or [] if m.get("name")]
            event = CutEvent(0, name=item.get("name"), fps=fps,
                             path=_url_to_path(ref.get("target_url") or ref.get("target_url_base")),
                             rec_in=record, rec_out=record + length,
                             src_in=src_in, src_out=src_in + length, locators=markers)
            event.track = t_index
            if item.get("enabled", True):
                events.append(event)
            record += length
    events.sort(key=lambda e: (e.rec_in, -getattr(e, "track", 0)))
    for i, e in enumerate(events, 1):
        e.index = i
    return CutList(path, "otio", fps, events, data.get("name"), events[0].rec_in if events else start)


# -- shots ---------------------------------------------------------------------------
class ShotMatcher(object):
    """Finds a shot code in free text: a Shot ShotGrid has first, then any
    token that fits the studio's shot pattern."""

    def __init__(self, shot_pattern=None, known_shots=(), strip_suffix=ingest_naming.DEFAULT_STRIP_SUFFIX):
        body = (shot_pattern or r"^[A-Z0-9]+_[A-Z0-9]+_\d{4}$").strip("^$")
        self.regex = re.compile(r"(?<![A-Za-z0-9])(%s)(?![A-Za-z0-9])" % body)
        self.known = dict((k.lower(), k) for k in known_shots or ())
        self.strip_suffix = strip_suffix

    def find(self, texts):
        for text in texts:
            if not text:
                continue
            stem = re.sub(r"[.#%_-]*\d*[#%]*d?\.(exr|dpx|mov|mxf|tif|tiff|jpg|png)$", "", text,
                          flags=re.IGNORECASE)
            for candidate in (stem, ingest_naming.shot_code(stem, self.strip_suffix)):
                lowered = candidate.lower()
                if lowered in self.known:
                    return self.known[lowered]
                for token in re.split(r"[\s/\\]+", candidate):
                    if token.lower() in self.known:
                        return self.known[token.lower()]
                for variant in (candidate, candidate.upper()):
                    match = self.regex.search(variant)
                    if match:
                        return match.group(1)
        return None


def name_events(cut, matcher):
    """Sets event.shot. Returns {shot: [events]} in cut order."""
    by_shot = {}
    for event in cut.events:
        event.shot = matcher.find(event.texts())
        if event.shot:
            by_shot.setdefault(event.shot, []).append(event)
    return by_shot


def align(event, plate_first, plate_last, plate_tc_frames=None, handles=0):
    """
    Where the edit sits on the plate. Returns (cut_in, cut_out, method,
    errors, notes). By timecode when the plate's first frame has one and the
    event's source timecode falls inside the plate; else ``handles`` frames
    after the plate's first frame.
    """
    errors, notes = [], []
    cut_in, method = None, None
    length = plate_last - plate_first + 1
    if plate_tc_frames is not None and event.src_in is not None:
        offset = event.src_in - plate_tc_frames
        if 0 <= offset < length:
            cut_in, method = plate_first + offset, "timecode"
        else:
            notes.append("cut list source %s is outside the plate's timecode %s - placed by handles" % (
                event.tc(event.src_in), frames_to_tc(plate_tc_frames, event.fps)))
    if cut_in is None:
        cut_in, method = plate_first + (handles or 0), "handles"
    cut_out = cut_in + event.duration - 1
    if cut_out > plate_last:
        errors.append("plate is %d frame(s) short of the cut: the cut needs %d-%d, the plate has %d-%d" % (
            cut_out - plate_last, cut_in, cut_out, plate_first, plate_last))
    if event.speed and abs(event.speed - 1.0) > 1e-3:
        notes.append("speed change in the edit (%.0f%%): check the frame range" % (event.speed * 100))
    return cut_in, cut_out, method, errors, notes


def plate_timecode_frames(header, fps):
    tc = (header or {}).get("timecode")
    if not tc:
        return None
    h, m, s, f, drop = tc
    try:
        return tc_to_frames("%02d:%02d:%02d%s%02d" % (h, m, s, ";" if drop else ":", f), fps)
    except ValueError:
        return None


def apply(items, cut, matcher, handles=0):
    """
    Give every plan item its place in ``cut``. Returns the events no item
    matched ([CutEvent]) - shots in the edit without a plate here.
    """
    by_shot = name_events(cut, matcher)
    used = set()
    for item in items:
        item.cut_errors, item.cut_notes = [], []
        events = by_shot.get(item.shot_code) if item.shot_code else None
        if not events:
            item.cut = None
            item.cut_notes.append("not in %s" % cut.name)
            continue
        used.add(item.shot_code)
        event = events[0]
        if len(events) > 1:
            item.cut_notes.append("used %d times in the edit (events %s); the first is used" % (
                len(events), ", ".join(str(e.index) for e in events)))
        seq = item.sequence
        item_handles = handles if getattr(item, "handles", None) is None else item.handles
        cut_in, cut_out, method, errors, notes = align(
            event, seq.first, seq.last, plate_timecode_frames(item.header, cut.fps), item_handles)
        item.cut_errors.extend(errors)
        item.cut_notes.extend(notes)
        rec0 = cut.start
        item.cut = CutInfo(
            order=event.index, cut_in=cut_in, cut_out=cut_out, duration=event.duration,
            rec_in=event.rec_in - rec0 + 1, rec_out=event.rec_out - rec0,
            src_in_tc=event.tc(event.src_in), src_out_tc=event.tc(event.src_out),
            rec_in_tc=event.tc(event.rec_in), rec_out_tc=event.tc(event.rec_out),
            source=cut.name, method=method, cdl=event.cdl)
    return [e for e in cut.events if not e.shot or e.shot not in used]


def find_plates(shots, roots, scan, max_depth=7, skip=("_done", "_failed", "_processing")):
    """
    {shot: PlateSequence} for shots whose plates sit somewhere under
    ``roots``: a folder named after the shot, or files starting with it.
    ``scan`` is ingest_scan.find_sequences. Newest plate wins.
    """
    wanted = dict((s.lower(), s) for s in shots)
    found = {}
    for root in roots or ():
        root = os.path.expanduser(root)
        base_depth = root.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in skip]
            if dirpath.count("/") - base_depth >= max_depth:
                dirnames[:] = []
            hits = set()
            leaf = os.path.basename(dirpath).lower()
            if leaf in wanted:
                hits.add(wanted[leaf])
            for name in filenames:
                low = name.lower()
                for key, shot in wanted.items():
                    if low.startswith(key) and low.endswith(".exr"):
                        hits.add(shot)
            for shot in hits:
                sequences, _ = scan([dirpath])
                mine = [s for s in sequences if shot.lower() in s.head.lower()] or sequences
                for s in mine:
                    try:
                        stamp = os.path.getmtime(s.first_path)
                    except OSError:
                        stamp = 0
                    if shot not in found or stamp > found[shot][0]:
                        found[shot] = (stamp, s)
    return dict((k, v[1]) for k, v in found.items())
