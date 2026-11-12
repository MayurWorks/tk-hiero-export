# MIT License
#
# Copyright (c) 2026 SlateX
"""
Render one review MOV - a Netflix-style slate as frame 1, then the plate in
HD with burn-ins - and upload it to its ShotGrid Version.

Runs inside Nuke, in terminal mode (a render licence, no GUI):

    Nuke15.2 -t render_review.py JOB.job.json [--no-upload] [--sg-env FILE]
    Nuke15.2 -t render_review.py --selftest OUT_FOLDER

The Nuke graph is built with the Python API and explicit inputs (no .nk text
to get wrong); every knob is set defensively, with fallbacks for knob names
and values that differ between Nuke versions and OCIO configs, and the
script that was rendered is saved next to the MOV for anyone to open.

A studio slate .nk can replace the built-in slate (job "template_nk"): its
__TOKEN__ placeholders are filled, the Write node named ReviewWrite is
rendered.

Standalone on purpose: no Toolkit app code is imported, only tk-core (for the
ShotGrid login) from the job's "core" path.
"""

import datetime
import json
import os
import re
import sys
import time
import traceback

HD_W, HD_H = 1920, 1080
THUMB_W, THUMB_H = 832, 468
WRITE_NODE = "ReviewWrite"
TOKEN_RE = re.compile(r"__([A-Z][A-Z0-9_]*)__")
RAW_TOKENS = ("PLATE", "MOV", "FIRST", "LAST", "SLATE_FRAME", "FRAME_COUNT", "CUT_IN",
              "CUT_OUT", "FPS", "OCIO_CONFIG", "READ_COLORSPACE", "WRITE_COLORSPACE",
              "WIDTH", "HEIGHT", "MID_FRAME")

READ_SPACES = ("ACES - ACEScg", "ACEScg", "scene_linear", "linear", "default")
WRITE_SPACES = ("Output - Rec.709", "Rec.1886 Rec.709 - Display", "Rec709", "rec709",
                "Output - sRGB", "sRGB", "Gamma2.2", "default")

# label, job["slate"] key - the left column of the slate, in order
SLATE_ROWS = (
    ("SHOW", "SHOW"), ("EPISODE", "EPISODE"), ("SEQUENCE", "SEQUENCE"), ("SHOT", "SHOT"),
    ("VERSION", "VERSION"), ("VENDOR", "VENDOR"), ("ARTIST", "ARTIST"), ("DATE", "DATE"),
    ("FRAMES", "FRAMES"), ("DURATION", "DURATION"), ("CUT IN / OUT", "CUT"),
    ("HANDLES", "HANDLES"), ("SOURCE", "RESOLUTION"), ("FPS", "FPS"), ("COLOUR", "COLOUR"),
)
# keys shown elsewhere on the slate (not repeated in the extra-details block)
SHOWN = set(k for _, k in SLATE_ROWS) | {"SUBMITTING_FOR", "SCOPE", "NOTES", "STATUS"}


def log(message):
    sys.stdout.write("[sx-review %s] %s\n" % (time.strftime("%H:%M:%S"), message))
    sys.stdout.flush()


def read_job(path):
    with open(path) as handle:
        return json.load(handle)


def save_job(path, job, **changes):
    job.update(changes)
    job["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(job, handle, indent=1, sort_keys=True)
    os.replace(tmp, path)


# -- text helpers ------------------------------------------------------------------
def tcl_safe(text):
    """Static text for a Text node message: Text2 evaluates TCL in [brackets]."""
    text = "" if text is None else str(text)
    for char in ("\\", "[", "]", "$"):
        text = text.replace(char, "\\" + char)
    return text


def clip(text, size):
    text = " ".join(str(text or "").split())
    return text if len(text) <= size else text[:size - 3].rstrip() + "..."


def nk_text(value):
    """``value`` made safe inside a quoted .nk string (TCL)."""
    text = "" if value is None else str(value)
    for char in ("\\", '"', "[", "]", "{", "}", "$"):
        text = text.replace(char, "\\" + char)
    return text.replace("\r", "").replace("\n", "\\n")


def fill(template, values):
    """Template text with every __TOKEN__ replaced (empty when unknown)."""

    def replace(match):
        name = match.group(1)
        value = values.get(name)
        if name in RAW_TOKENS:
            return "" if value is None else str(value)
        return nk_text(value)

    return TOKEN_RE.sub(replace, template)


def nuke_pattern(pattern):
    match = re.search(r"#+", pattern)
    if match:
        return pattern[:match.start()] + "%%0%dd" % len(match.group(0)) + pattern[match.end():]
    return pattern


def token_values(job):
    """Every token: the slate fields plus the structural values."""
    values = dict(job.get("slate") or {})
    values.update({
        "PLATE": nuke_pattern(job["plate"]), "MOV": job["mov"],
        "FIRST": job["first"], "LAST": job["last"], "SLATE_FRAME": job["first"] - 1,
        "FRAME_COUNT": job["last"] - job["first"] + 1, "MID_FRAME": mid_frame(job),
        "CUT_IN": job["cut_in"], "CUT_OUT": job["cut_out"], "FPS": job.get("fps") or 24,
        "OCIO_CONFIG": job.get("ocio_config") or "",
        "READ_COLORSPACE": job.get("read_colorspace") or "",
        "WRITE_COLORSPACE": job.get("write_colorspace") or "",
        "WIDTH": job.get("width") or "", "HEIGHT": job.get("height") or "",
    })
    return values


def mid_frame(job):
    return (job["cut_in"] + job["cut_out"]) // 2


# -- building the graph -------------------------------------------------------------
class Builder(object):
    """Builds the review graph in the running Nuke. ``nuke`` is the module."""

    def __init__(self, nuke, job, synthetic=False):
        self.nuke = nuke
        self.job = job
        self.synthetic = synthetic
        self.warnings = []

    # knob helpers: never raise, report what could not be set
    def set(self, node, name, value, quiet=False):
        try:
            if name not in node.knobs():
                raise KeyError("no knob")
            node[name].setValue(value)
            return True
        except Exception as exc:
            if not quiet:
                self.warnings.append("%s.%s = %r: %s" % (node.name(), name, value, exc))
            return False

    def set_first(self, node, names, value):
        for name in names:
            if self.set(node, name, value, quiet=True):
                return name
        self.warnings.append("%s: none of %s could be set" % (node.name(), ", ".join(names)))
        return None

    def choose(self, node, name, candidates):
        """Set an enumeration knob to the first candidate it accepts."""
        if name not in node.knobs():
            self.warnings.append("%s has no %s knob" % (node.name(), name))
            return None
        for value in candidates:
            if not value:
                continue
            try:
                node[name].setValue(value)
                if str(node[name].value()).split("\t")[0] == value or value in str(node[name].value()):
                    return value
            except Exception:
                continue
        self.warnings.append("%s.%s: none of %s accepted" % (node.name(), name, list(candidates)))
        return None

    def make(self, cls, name=None, inputs=()):
        node = getattr(self.nuke.nodes, cls)()
        if name:
            try:
                node.setName(name)
            except Exception:
                pass
        for index, source in enumerate(inputs):
            if source is not None:
                node.setInput(index, source)
        return node

    # the script -------------------------------------------------------------------
    def setup_root(self):
        nuke, job = self.nuke, self.job
        root = nuke.root()
        try:
            nuke.addFormat("%d %d 1 SX_HD" % (HD_W, HD_H))
            nuke.addFormat("%d %d 1 SX_THUMB" % (THUMB_W, THUMB_H))
        except Exception as exc:
            self.warnings.append("formats: %s" % exc)
        if job.get("ocio_config"):
            self.set(root, "colorManagement", "OCIO", quiet=True)
            self.choose(root, "OCIO_config", [job["ocio_config"]])
        self.set(root, "format", "SX_HD")
        self.set(root, "fps", float(job.get("fps") or 24))
        self.set(root, "first_frame", job["first"] - 1)
        self.set(root, "last_frame", job["last"])

    def plate(self):
        job = self.job
        if self.synthetic:
            return self.make("ColorBars", "PlateRead")
        read = self.make("Read", "PlateRead")
        self.set(read, "file", nuke_pattern(job["plate"]))
        if job.get("width") and job.get("height"):
            # the plate's own format, from its EXR header: a Read made from
            # Python does not always pick it up, and Reformat needs it
            try:
                self.nuke.addFormat("%d %d %s SX_PLATE" % (
                    int(job["width"]), int(job["height"]), float(job.get("pixel_aspect") or 1.0)))
                self.set(read, "format", "SX_PLATE")
            except Exception as exc:
                self.warnings.append("plate format: %s" % exc)
        for knob, value in (("first", job["first"]), ("last", job["last"]),
                            ("origfirst", job["first"]), ("origlast", job["last"])):
            self.set(read, knob, value)
        self.choose(read, "before", ["black"])
        self.choose(read, "after", ["black"])
        self.choose(read, "on_error", ["black", "nearest frame"])
        self.choose(read, "colorspace", [job.get("read_colorspace")] + list(READ_SPACES))
        return read

    def to_hd(self, source):
        reformat = self.make("Reformat", "ToHD", [source])
        self.set(reformat, "format", "SX_HD")
        self.choose(reformat, "resize", ["fit"])
        self.set(reformat, "black_outside", True)
        return reformat

    def text(self, source, message, box, size, color=(1.0, 1.0, 1.0), xjustify="left",
             yjustify="top", name=None):
        """A text overlay on ``source`` (Text2, or the legacy Text node)."""
        for cls in ("Text2", "Text"):
            try:
                node = self.make(cls, name, [source])
            except Exception:
                continue
            self.set(node, "message", message)
            self.set(node, "box", list(box))
            self.choose(node, "xjustify", [xjustify])
            self.choose(node, "yjustify", [yjustify])
            if cls == "Text2":
                if not self.set(node, "font_size", size, quiet=True):
                    self.set(node, "global_font_scale", size / 100.0)
            else:
                self.set(node, "size", size)
            self.set(node, "color", list(color) + [1.0], quiet=True) or \
                self.set(node, "color", list(color), quiet=True)
            return node
        raise RuntimeError("this Nuke has neither a Text2 nor a Text node")

    def rect(self, source, area, color, name=None):
        node = self.make("Rectangle", name, [source])
        self.set(node, "area", list(area))
        if not self.set(node, "color", list(color) + [1.0], quiet=True):
            self.set(node, "color", list(color))
        return node

    def burnins(self, source):
        """Version / shot / frame overlays on every plate frame."""
        s = self.job.get("slate") or {}
        first = self.job["first"]
        count = self.job["last"] - first + 1
        size, margin = 26, 28
        node = self.text(source, tcl_safe("%s   %s" % (s.get("SHOT", ""), s.get("VERSION", ""))),
                         (margin, HD_H - 70, HD_W // 2, HD_H - 14), size, name="BurnTopLeft")
        node = self.text(node, tcl_safe(s.get("SUBMITTING_FOR", "")),
                         (HD_W // 2, HD_H - 70, HD_W - margin, HD_H - 14), size,
                         xjustify="right", name="BurnTopRight")
        node = self.text(node, tcl_safe("%s   %s" % (s.get("SHOW", ""), s.get("DATE", ""))),
                         (margin, 14, HD_W // 2, 70), size, yjustify="bottom",
                         name="BurnBottomLeft")
        frame = "[frame]   [expr {[frame] - %d + 1}] / %d" % (first, count)
        return self.text(node, frame, (HD_W // 2, 14, HD_W - margin, 70), size,
                         xjustify="right", yjustify="bottom", name="BurnFrame")

    def slate(self, plate_hd):
        """The slate frame: details on the left, a frame of the shot on the
        right, scope of work and notes below, a grey scale at the bottom."""
        s = dict(self.job.get("slate") or {})
        node = self.make("Constant", "SlateBG")
        self.set(node, "format", "SX_HD")
        self.set(node, "color", [0.012, 0.012, 0.012, 1.0])

        # header: show and what this is submitted for
        node = self.text(node, tcl_safe(clip(s.get("SHOW") or s.get("SHOT"), 40)),
                         (80, 968, 1180, 1056), 56, name="SlateTitle")
        node = self.text(node, tcl_safe(clip(s.get("SUBMITTING_FOR"), 30)),
                         (1180, 968, 1840, 1056), 44, xjustify="right", name="SlateSubmit")
        node = self.rect(node, (80, 950, 1840, 953), (0.35, 0.35, 0.35), "SlateRule")

        # the details, two columns: labels (grey) and values (white)
        top, step = 920, 44
        for i, (label, key) in enumerate(SLATE_ROWS):
            y = top - i * step
            node = self.text(node, label, (80, y - step, 390, y), 24, (0.45, 0.45, 0.45),
                             name="SlateLabel%d" % i)
            node = self.text(node, tcl_safe(clip(s.get(key), 40)), (400, y - step, 996, y),
                             26, name="SlateValue%d" % i)

        # a frame of the shot, framed
        node = self.rect(node, (1004, 468, 1840 + 4, 940 + 4), (0.25, 0.25, 0.25), "SlateThumbFrame")
        hold = self.make("FrameHold", "SlateHold", [plate_hd])
        self.set_first(hold, ("firstFrame", "first_frame"), mid_frame(self.job))
        thumb = self.make("Reformat", "SlateThumbSize", [hold])
        self.set(thumb, "format", "SX_THUMB")
        self.choose(thumb, "resize", ["fit"])
        self.set(thumb, "black_outside", True)
        move = self.make("Transform", "SlateThumbPos", [thumb])
        self.set(move, "translate", [1008, 472])
        merge = self.make("Merge2", "SlateThumbOver", [node, move])  # B = slate, A = thumb

        # notes and any extra sheet columns, under the frame of the shot
        extras = ["%s: %s" % (k.replace("_", " ").title(), v) for k, v in sorted(s.items())
                  if k not in SHOWN and str(v or "").strip()]
        notes = "\n".join([clip(s.get("NOTES"), 120)] * bool(s.get("NOTES")) + extras[:6])
        node = self.text(merge, "NOTES", (1004, 410, 1840, 450), 24, (0.45, 0.45, 0.45),
                         name="SlateNotesLabel")
        node = self.text(node, tcl_safe(notes or "-"), (1004, 236, 1840, 410), 24,
                         name="SlateNotes")

        # scope of work across the bottom
        node = self.text(node, "SCOPE OF WORK", (80, 196, 1000, 232), 24, (0.45, 0.45, 0.45),
                         name="SlateScopeLabel")
        node = self.text(node, tcl_safe(clip(s.get("SCOPE") or "-", 400)), (80, 84, 1840, 196),
                         30, name="SlateScope")

        # grey scale: 11 steps, even on a display
        width = (1840 - 80) / 11.0
        for i in range(11):
            value = (i / 10.0) ** 2.2
            x = 80 + i * width
            node = self.rect(node, (x, 24, x + width, 64), (value, value, value), "SlateGrey%d" % i)
        return node

    def write(self, source, path, first, last, movie=True, name=WRITE_NODE):
        write = self.make("Write", name, [source])
        self.set(write, "file", path)
        self.choose(write, "file_type", ["mov" if movie else "jpeg"])
        self.set(write, "create_directories", True, quiet=True)
        self.choose(write, "colorspace", [self.job.get("write_colorspace")] + list(WRITE_SPACES))
        if movie:
            self.codec(write)
            self.set(write, "mov64_fps", float(self.job.get("fps") or 24), quiet=True)
        else:
            self.set(write, "_jpeg_quality", 0.9, quiet=True)
        self.set(write, "first", first, quiet=True)
        self.set(write, "last", last, quiet=True)
        self.set(write, "use_limit", True, quiet=True)
        return write

    def codec(self, write):
        """H.264 when this Nuke can write it, else Apple ProRes 422 (ShotGrid
        transcodes either for the web)."""
        knob = "mov64_codec" if "mov64_codec" in write.knobs() else None
        if knob is None:
            self.warnings.append("Write has no mov64_codec knob; Nuke's default codec used")
            return None
        try:
            values = list(write[knob].values())
        except Exception:
            values = []
        for wanted in ("h264", "avc1", "h.264", "apcn", "appr", "prores"):
            for index, value in enumerate(values):
                if wanted in value.lower():
                    for attempt in (value, value.split("\t")[0], index):
                        try:
                            write[knob].setValue(attempt)
                            return value
                        except Exception:
                            continue
        self.warnings.append("no H.264 / ProRes codec in %s" % values)
        return None

    def build(self):
        """(movie Write, thumbnail Write)."""
        self.setup_root()
        plate = self.plate()
        plate_hd = self.to_hd(plate)
        shown = self.burnins(plate_hd) if self.job.get("burnins", True) else plate_hd
        slate = self.slate(plate_hd)
        switch = self.make("Switch", "SlateSwitch", [shown, slate])  # 0 = plate, 1 = slate
        try:
            switch["which"].setExpression("frame < %d" % self.job["first"])
        except Exception as exc:
            self.warnings.append("SlateSwitch expression: %s" % exc)
        movie = self.write(switch, self.job["mov"], self.job["first"] - 1, self.job["last"])
        thumb = None
        if self.job.get("thumbnail"):
            thumb = self.write(plate_hd, self.job["thumbnail"], mid_frame(self.job),
                               mid_frame(self.job), movie=False, name="ThumbWrite")
        return movie, thumb

    def from_template(self, template_path):
        """A studio slate .nk: tokens filled, its ReviewWrite rendered."""
        with open(template_path) as handle:
            text = fill(handle.read(), token_values(self.job))
        filled = os.path.splitext(self.job["mov"])[0] + ".nk"
        with open(filled, "w") as handle:
            handle.write(text)
        for loader in ("scriptReadFile", "scriptSource", "scriptOpen"):
            try:
                getattr(self.nuke, loader)(filled)
                break
            except Exception as exc:
                self.warnings.append("%s(%s): %s" % (loader, filled, exc))
        write = self.nuke.toNode(WRITE_NODE)
        if write is None:
            raise RuntimeError("the slate template %s has no Write node named %s"
                               % (template_path, WRITE_NODE))
        return write, None


# -- rendering ----------------------------------------------------------------------
def render(nuke, job, synthetic=False):
    """Build and render. Returns (mov, thumbnail or None, warnings)."""
    folder = os.path.dirname(job["mov"])
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    for stale in (job["mov"], job.get("thumbnail")):
        if stale and os.path.exists(stale):
            os.remove(stale)
    builder = Builder(nuke, job, synthetic)
    if job.get("template_nk"):
        movie, thumb = builder.from_template(job["template_nk"])
    else:
        movie, thumb = builder.build()
        nk = os.path.splitext(job["mov"])[0] + ".nk"
        try:
            nuke.scriptSaveAs(nk, 1)  # the exact slate + MOV script, for anyone to open
        except Exception as exc:
            builder.warnings.append("script not saved: %s" % exc)
    for warning in builder.warnings:
        log("warning: %s" % warning)
    first, last = job["first"] - 1, job["last"]
    log("rendering %s frames %d-%d (slate %d)" % (job["mov"], first, last, first))
    nuke.execute(movie, first, last, 1)
    if not os.path.isfile(job["mov"]) or os.path.getsize(job["mov"]) == 0:
        raise RuntimeError("Nuke rendered but %s is missing or empty" % job["mov"])
    if thumb is not None:
        try:
            nuke.execute(thumb, mid_frame(job), mid_frame(job), 1)
        except Exception as exc:
            log("warning: thumbnail not rendered: %s" % exc)
    jpg = job.get("thumbnail")
    return job["mov"], (jpg if jpg and os.path.isfile(jpg) else None), builder.warnings


# -- ShotGrid -----------------------------------------------------------------------
def read_env_file(path):
    values = {}
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def connect(job, sg_env=None, environ=None):
    """ShotGrid as the artist (SX_SG_USER, from the panel) or with a script
    key file (farm)."""
    environ = os.environ if environ is None else environ
    core = job.get("core")
    if core and os.path.isdir(core) and core not in sys.path:
        sys.path.insert(0, core)
    if environ.get("SX_SG_USER"):
        import sgtk

        user = sgtk.authentication.deserialize_user(environ["SX_SG_USER"])
        return user.create_sg_connection()
    sg_env = sg_env or environ.get("SX_SG_ENV_FILE")
    if sg_env:
        values = read_env_file(sg_env)
        try:
            import shotgun_api3
        except ImportError:
            from tank_vendor import shotgun_api3
        return shotgun_api3.Shotgun(values["SHOTGRID_URL"], script_name=values["SCRIPT_NAME"],
                                    api_key=values["SHOTGRID_API_KEY"],
                                    http_proxy=values.get("SHOTGRID_HTTP_PROXY") or None)
    raise RuntimeError("no ShotGrid login (SX_SG_USER not set and no --sg-env file)")


def upload(sg, job, mov, thumbnail):
    sg.upload("Version", job["version_id"], mov, "sg_uploaded_movie")
    data = {"sg_path_to_movie": mov}
    sg.update("Version", job["version_id"], data)
    if thumbnail:
        try:
            sg.upload_thumbnail("Version", job["version_id"], thumbnail)
            shot = sg.find_one("Shot", [["id", "is", job["shot_id"]]], ["image"])
            if shot is not None and not shot.get("image"):
                sg.upload_thumbnail("Shot", job["shot_id"], thumbnail)
        except Exception as exc:  # cosmetic: never fail the MOV for it
            log("warning: thumbnail not uploaded: %s" % exc)


# -- entry points -------------------------------------------------------------------
def selftest_job(folder):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return {
        "shot": "SELFTEST", "version_id": 0, "shot_id": 0,
        "plate": "colorbars", "first": 1001, "last": 1024, "cut_in": 1001, "cut_out": 1024,
        "mov": os.path.join(folder, "sx_review_selftest_%s.mov" % stamp),
        "thumbnail": os.path.join(folder, "sx_review_selftest_%s.jpg" % stamp),
        "fps": 24, "ocio_config": "aces_1.2", "read_colorspace": "ACES - ACEScg",
        "write_colorspace": "Output - Rec.709", "burnins": True,
        "slate": {"SHOW": "Self test", "EPISODE": "101", "SEQUENCE": "EP_1",
                  "SHOT": "TEST_0010", "VERSION": "TEST_0010_plate_p001",
                  "SUBMITTING_FOR": "Tech check", "VENDOR": "SlateX", "ARTIST": "pipeline",
                  "DATE": datetime.date.today().isoformat(), "FRAMES": "1001-1024",
                  "DURATION": "24", "CUT": "1001-1024", "HANDLES": "0",
                  "RESOLUTION": "1920x1080", "FPS": "24",
                  "COLOUR": "ACES - ACEScg > Output - Rec.709",
                  "SCOPE": "Self test of the review MOV render: slate frame, burn-ins, "
                           "H.264 encode. [brackets] and {braces} must show as typed.",
                  "NOTES": "If you can read this, the slate renders.", "LENS": "35mm"},
    }


def main(argv, nuke=None):
    if nuke is None:
        import nuke
    args = list(argv)
    if args and args[0] == "--selftest":
        folder = args[1] if len(args) > 1 else os.path.expanduser("~")
        job = selftest_job(folder)
        try:
            mov, thumb, warnings = render(nuke, job, synthetic=True)
        except Exception:
            log("SELFTEST FAILED\n%s" % traceback.format_exc())
            return 1
        log("SELFTEST OK %s (%d bytes)%s" % (mov, os.path.getsize(mov),
                                             ", %d warning(s)" % len(warnings) if warnings else ""))
        return 0

    path = args[0]
    no_upload = "--no-upload" in args
    sg_env = args[args.index("--sg-env") + 1] if "--sg-env" in args else None
    job = read_job(path)
    try:
        save_job(path, job, state="rendering", error=None, started=time.strftime("%H:%M:%S"))
        started = time.time()
        mov, thumb, warnings = render(nuke, job)
        log("%s: rendered in %.0fs" % (job["shot"], time.time() - started))
        if no_upload:
            save_job(path, job, state="rendered", warnings=warnings)
            return 0
        save_job(path, job, state="uploading", warnings=warnings)
        upload(connect(job, sg_env), job, mov, thumb)
        save_job(path, job, state="done", error=None)
        log("%s: uploaded to Version %s" % (job["shot"], job["version_id"]))
        return 0
    except Exception as exc:
        log("FAILED\n%s" % traceback.format_exc())
        save_job(path, job, state="failed", error=("%s" % exc).strip().splitlines()[0][:300]
                 if str(exc).strip() else repr(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
