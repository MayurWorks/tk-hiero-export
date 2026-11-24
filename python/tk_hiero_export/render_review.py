# MIT License
#
# Copyright (c) 2026 SlateX
"""
Render one review MOV - the studio's Netflix slate on the frame before the
plate, then the plate with the studio burn-ins - and upload it to its
ShotGrid Version.

Runs inside Nuke, in terminal mode (a render licence, no GUI):

    Nuke15.2 -t render_review.py JOB.job.json [--no-upload] [--sg-env FILE]
    Nuke15.2 -t render_review.py --selftest OUT_FOLDER

The graph follows the studio's own slate script (script_struct.nk):

    Read (ACEScg) -> Reformat (HD, or UHD when a 4K MOV is wanted)
      -> burn-ins: [logo] vendor | version | date on top,
                   submission note | timecode | frame at the bottom
      -> SX_NETFLIX_SLATE: the Netflix VFX Template Slate group from that
         script (resources/review/netflix_slate.nk), its fields filled
      -> Write: mov, Apple ProRes 4444 12-bit, Output - Rec.709
         (4K MOV, and the HD one through a Reformat, like the studio script)

Every knob is set defensively, with fallbacks for knob names and values that
differ between Nuke versions and OCIO configs, and the script that was
rendered is saved next to the MOV for anyone to open. If the slate group
cannot be loaded, the built-in slate is used and the job says why.

A studio slate .nk can replace the whole graph (job "template_nk"): its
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
UHD_W, UHD_H = 3840, 2160
THUMB_W, THUMB_H = 832, 468
WRITE_NODE = "ReviewWrite"
WRITE_4K_NODE = "ReviewWrite4K"
WRITE_PROXY_NODE = "ReviewWriteProxy"
SLATE_NODE = "SX_NETFLIX_SLATE"
HERE = os.path.dirname(os.path.abspath(__file__))
SLATE_NK = os.path.normpath(os.path.join(HERE, "..", "..", "resources", "review", "netflix_slate.nk"))
DEFAULT_VENDOR = "Open Slate"
DEFAULT_LOGO = "/jobs/SlateX/Library/OS_LOGO/OS_3d_00000.png"
DEFAULT_MEDIA_COLOR = "Rec709"
# the slate's fonts (the Netflix template's Linux choice, where Rocky keeps it)
FONTS = ("/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf")
FONTS_BOLD = tuple(f.replace("-Regular", "-Bold") for f in FONTS)
# codec family -> (mov64_codec candidates, ProRes profile candidates)
CODECS = {
    "prores4444": (("appr", "ap4h", "prores 4444", "prores"),
                   ("ProRes 4:4:4:4 12-bit", "ProRes 4:4:4:4 XQ 12-bit")),
    "prores422hq": (("appr", "apch", "prores 422 hq", "prores"), ("ProRes 4:2:2 HQ 10-bit",)),
    "h264": (("h264", "avc1", "h.264"), ()),
}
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


def slate_text(text):
    """A value for a Netflix slate field. The template evaluates its fields
    as TCL more than once, so [ ] { } \\ $ would be read as commands:
    brackets and braces become ( ), the rest is dropped."""
    text = "" if text is None else str(text)
    for char, repl in (("[", "("), ("]", ")"), ("{", "("), ("}", ")"), ("\\", "/"), ("$", "")):
        text = text.replace(char, repl)
    return text.strip()


def first_of(values, *keys):
    for key in keys:
        value = values.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def first_file(paths):
    return next((p for p in paths if p and os.path.isfile(p)), None)


def netflix_fields(job):
    """The SX_NETFLIX_SLATE knob values for a job: the Netflix template's
    fields from the job and its shot-sheet columns."""
    s = dict(job.get("slate") or {})
    first, last = job["first"], job["last"]
    slate_frame = first - 1
    shown = {"SHOT", "VERSION", "DATE", "SHOW", "SUBMITTING_FOR", "SCOPE", "VENDOR", "EPISODE",
             "SCENE", "SEQUENCE", "MEDIA_COLOR", "FRAMES", "DURATION", "CUT", "HANDLES",
             "RESOLUTION", "FPS", "COLOUR", "STATUS", "ARTIST", "NOTES", "NOTE",
             "SUBMISSION_NOTE", "SUBMISSION_NOTES", "SHOT_TYPES", "SHOT_TYPE", "TYPE",
             "SHOT_DESCRIPTION", "DESCRIPTION", "PLATE", "STATUS"}
    plate = s.get("RESOLUTION") or ""
    if plate and s.get("FPS"):
        plate += " @ %s fps" % s["FPS"]
    optional = [("Cut In/Out", s.get("CUT")), ("Handles", s.get("HANDLES")), ("Plate", plate)]
    optional += [(k.replace("_", " ").title(), v) for k, v in sorted(s.items())
                 if k not in shown and str(v or "").strip()]
    optional = [(k, v) for k, v in optional if str(v or "").strip()][:6]
    fields = {
        "f_show": first_of(s, "SHOW") or job.get("show") or job.get("project") or "",
        "f_submitting_for": first_of(s, "SUBMITTING_FOR"),
        "f_version_name": first_of(s, "VERSION") or job.get("version_code") or "",
        "f_date": first_of(s, "DATE") or datetime.date.today().isoformat(),
        "f_shot_name": first_of(s, "SHOT") or job.get("shot") or "",
        "f_shot_types": first_of(s, "SHOT_TYPES", "SHOT_TYPE", "TYPE"),
        "f_shot_description": first_of(s, "SHOT_DESCRIPTION", "DESCRIPTION"),
        "f_vfx_scope_of_work": first_of(s, "SCOPE"),
        "f_submission_note": submission_note(job),
        "f_vendor": first_of(s, "VENDOR") or job.get("vendor") or DEFAULT_VENDOR,
        "f_episode": first_of(s, "EPISODE"),
        "f_scene": first_of(s, "SCENE"),
        "f_sequence_name": first_of(s, "SEQUENCE") or job.get("sequence") or "",
        "f_media_color": first_of(s, "MEDIA_COLOR") or job.get("media_color") or DEFAULT_MEDIA_COLOR,
    }
    fields = dict((k, slate_text(v)) for k, v in fields.items())
    for n in range(1, 7):
        key, value = optional[n - 1] if n <= len(optional) else ("", "")
        fields["f_opt%d_key" % n] = slate_text(key)
        fields["f_opt%d_value" % n] = slate_text(value)
    fields.update({
        "f_frames_first": slate_frame, "f_frames_last": last, "f_frames_duration": last - slate_frame,
        "active_frame": slate_frame, "thumbnail_frame": mid_frame(job),
        "active_all_frames": False, "use_input_format": True, "use_input_for_crop": True,
        "copy_metadata": True, "enable_auto_font_scale": True, "autofont": False,
    })
    return fields


def submission_note(job):
    return first_of(job.get("slate") or {}, "SUBMISSION_NOTE", "SUBMISSION_NOTES", "NOTES", "NOTE")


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


def readable_plate(job, exists=os.path.exists):
    """The plate to read: ``plate`` (the ingest hands over the source frames
    so the MOV renders while the copy runs), else ``plate_project`` (the
    project copy) when the source's first frame is gone - a delivery drive
    unplugged, or a retry days later."""
    def there(pattern):
        try:
            return exists(nuke_pattern(pattern) % job["first"])
        except (TypeError, ValueError):
            return exists(pattern)

    plate, project = job.get("plate"), job.get("plate_project")
    if project and plate and not there(plate) and there(project):
        return project
    return plate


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
        self.formats = [f.upper() for f in (job.get("formats") or ["HD"])]
        if "4K" in self.formats and not job.get("mov_4k"):
            self.formats.remove("4K")
        # work in UHD when a 4K MOV is wanted (the HD one is a Reformat of
        # it, as in the studio script), else straight in HD
        self.width, self.height = (UHD_W, UHD_H) if "4K" in self.formats else (HD_W, HD_H)
        self.scale = self.width / float(UHD_W)  # the burn-in layout is drawn for UHD
        self.slate_used = None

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

    def set_value(self, node, name, value):
        """Like set(), for knobs that may hold an expression (clears it)."""
        knob = node.knobs().get(name) if hasattr(node.knobs(), "get") else None
        if knob is not None:
            try:
                knob.clearAnimated()
            except Exception:
                pass
        return self.set(node, name, value)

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
            nuke.addFormat("%d %d 1 SX_UHD" % (UHD_W, UHD_H))
            nuke.addFormat("%d %d 1 SX_THUMB" % (THUMB_W, THUMB_H))
        except Exception as exc:
            self.warnings.append("formats: %s" % exc)
        if job.get("ocio_config"):
            self.set(root, "colorManagement", "OCIO", quiet=True)
            self.choose(root, "OCIO_config", [job["ocio_config"]])
        self.set(root, "format", self.work_format)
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

    @property
    def work_format(self):
        return "SX_UHD" if self.width == UHD_W else "SX_HD"

    def to_hd(self, source):
        return self.to_format(source, "SX_HD", "ToHD")

    def to_work(self, source):
        return self.to_format(source, self.work_format, "ToWork")

    def to_format(self, source, fmt, name):
        """The whole plate in ``fmt``: fitted, black outside (a 4448x3096 plate
        is pillarboxed, never cropped)."""
        reformat = self.make("Reformat", name, [source])
        self.set(reformat, "format", fmt)
        self.choose(reformat, "resize", ["fit"])
        self.set(reformat, "black_outside", True)
        return reformat

    def text_font(self, node, font):
        """Text2's font knob takes (family, style), e.g. ("Open Sans", "Regular")."""
        knob = node.knobs().get("font") if hasattr(node.knobs(), "get") else None
        if knob is None:
            return
        for args in (font, font[:1]):
            try:
                knob.setValue(*args)
                return
            except Exception:
                continue
        self.warnings.append("%s: font %s not available, Nuke's default used" % (node.name(), font))

    def text(self, source, message, box, size, color=(1.0, 1.0, 1.0), xjustify="left",
             yjustify="top", name=None, font=None):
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
                if font:
                    self.text_font(node, font)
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
        """The studio burn-ins (the Slate1 group of the studio script), on
        every plate frame: [logo] vendor | version name | date along the top,
        submission note | timecode | frame along the bottom. Drawn for UHD
        (Open Sans 38 px) and scaled to the working format."""
        s = self.job.get("slate") or {}
        k, w, h = self.scale, self.width, self.height
        size = 38 * k
        font = ("Open Sans", "Regular")
        vendor = first_of(s, "VENDOR") or self.job.get("vendor") or DEFAULT_VENDOR
        version = first_of(s, "VERSION") or self.job.get("version_code") or ""
        top, bottom = (h - 58 * k, h - 14 * k), (6 * k, 50 * k)
        left, right = 90 * k, w - 24 * k
        third = w / 3.0
        node = self.logo(source)
        node = self.text(node, tcl_safe(vendor), (left, top[0], third, top[1]), size,
                         yjustify="center", name="BurnVendor", font=font)
        node = self.text(node, tcl_safe(version), (third, top[0], 2 * third, top[1]), size,
                         xjustify="center", yjustify="center", name="BurnVersion", font=font)
        node = self.text(node, time.strftime("%Y/%m/%d"), (2 * third, top[0], right, top[1]), size,
                         xjustify="right", yjustify="center", name="BurnDate", font=font)
        node = self.text(node, tcl_safe(clip(submission_note(self.job), 90)),
                         (14 * k, bottom[0], third, bottom[1]), size, yjustify="center",
                         name="BurnNote", font=font)
        node = self.text(node, "[timecode]", (third, bottom[0], 2 * third, bottom[1]), size,
                         xjustify="center", yjustify="center", name="BurnTimecode", font=font)
        return self.text(node, "[frame]", (2 * third, bottom[0], right, bottom[1]), size,
                         xjustify="right", yjustify="center", name="BurnFrame", font=font)

    def logo(self, source):
        """The studio logo, small, in the top left corner (when the file is there)."""
        path = self.logo_path()
        if not path:
            return source
        read = self.make("Read", "BurnLogoRead")
        self.set(read, "file", path)
        self.choose(read, "on_error", ["black"])
        k = self.scale
        size = self.make("Reformat", "BurnLogoSize", [read])
        self.choose(size, "type", ["to box"])
        self.set(size, "box_width", int(round(76 * k)), quiet=True)
        self.set(size, "box_height", int(round(53 * k)), quiet=True)
        self.set(size, "box_fixed", True, quiet=True)
        self.choose(size, "resize", ["fit"])
        place = self.make("Transform", "BurnLogoPos", [size])
        self.set(place, "translate", [12 * k, self.height - 56 * k])
        return self.make("Merge2", "BurnLogoOver", [source, place])  # B = plate, A = logo

    def logo_path(self):
        path = self.job.get("vendor_logo")
        if path is None:
            path = DEFAULT_LOGO
        return path if path and os.path.isfile(path) else None

    def netflix_slate(self, source):
        """The studio's Netflix slate group, pasted from the .nk and filled.
        None when it cannot be loaded (the built-in slate is used then)."""
        nuke = self.nuke
        path = self.job.get("slate_nk") or SLATE_NK
        if not os.path.isfile(path):
            self.warnings.append("Netflix slate %s not found; built-in slate used" % path)
            return None
        try:
            for node in nuke.selectedNodes():
                node.setSelected(False)
        except Exception:
            pass
        group = None
        for loader in ("nodePaste", "scriptSource"):
            try:
                getattr(nuke, loader)(path)
            except Exception as exc:
                self.warnings.append("%s(%s): %s" % (loader, path, exc))
                continue
            group = nuke.toNode(SLATE_NODE)
            if group is not None:
                break
        if group is None:
            self.warnings.append("Netflix slate group %s not loaded from %s; built-in slate used"
                                 % (SLATE_NODE, path))
            return None
        group.setInput(0, source)
        for name, value in sorted(netflix_fields(self.job).items()):
            self.set_value(group, name, value)
        self.choose(group, "slate_type", ["Shot"])
        regular = self.job.get("slate_font") or first_file(FONTS)
        bold = self.job.get("slate_font_bold") or first_file(FONTS_BOLD)
        if regular:
            self.set(group, "font", regular)
        if bold:
            self.set(group, "font_bold", bold)
        if not (regular and bold):
            self.warnings.append("Liberation Sans not found in %s; the slate keeps its own font paths"
                                 % ", ".join(os.path.dirname(f) for f in FONTS))
        logo = self.logo_path()
        self.set(group, "enable_logo", bool(logo))
        if logo and not self.set(group, "file", logo, quiet=True):
            try:  # "file" links to the group's Vendor_Logo Read
                group.node("Vendor_Logo")["file"].setValue(logo)
            except Exception as exc:
                self.warnings.append("slate logo not set: %s" % exc)
        return group

    def slate(self, plate_hd):
        """The built-in slate frame (used only when the Netflix slate group
        cannot be loaded): details on the left, a frame of the shot on the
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

    def write(self, source, path, first, last, movie=True, name=WRITE_NODE, codec=None):
        write = self.make("Write", name, [source])
        self.set(write, "file", path)
        self.choose(write, "file_type", ["mov" if movie else "jpeg"])
        self.set(write, "create_directories", True, quiet=True)
        self.choose(write, "colorspace", [self.job.get("write_colorspace")] + list(WRITE_SPACES))
        if movie:
            self.set(write, "mov64_format", "mov (QuickTime / MOV)", quiet=True)
            self.codec(write, codec)
            self.set(write, "mov64_fps", float(self.job.get("fps") or 24), quiet=True)
        else:
            self.set(write, "_jpeg_quality", 0.9, quiet=True)
        self.set(write, "first", first, quiet=True)
        self.set(write, "last", last, quiet=True)
        self.set(write, "use_limit", True, quiet=True)
        return write

    def codec(self, write, family=None):
        """The job's codec (default Apple ProRes 4444 12-bit, as the studio
        slate script writes); then any ProRes, then H.264 when this Nuke
        lacks it. ShotGrid transcodes any of them for the web."""
        knob = "mov64_codec" if "mov64_codec" in write.knobs() else None
        if knob is None:
            self.warnings.append("Write has no mov64_codec knob; Nuke's default codec used")
            return None
        try:
            values = list(write[knob].values())
        except Exception:
            values = []
        family = (family or self.job.get("codec") or "prores4444").lower()
        order = [family] + [f for f in ("prores4444", "prores422hq", "h264") if f != family]
        for name in order:
            if name not in CODECS:
                continue
            wanted, profiles = CODECS[name]
            chosen = self._pick(write, knob, values, wanted)
            if chosen is None:
                continue
            if profiles:
                self.choose(write, "mov_prores_codec_profile", list(profiles))
            elif name == "h264":
                self.set(write, "mov_h264_codec_profile", "High 4:2:0 8-bit", quiet=True)
                self.set(write, "mov64_quality", "High", quiet=True)
            if name != family:
                self.warnings.append("codec %s not available, %s used" % (family, name))
            return chosen
        self.warnings.append("no ProRes / H.264 codec in %s" % values)
        return None

    @staticmethod
    def _pick(write, knob, values, wanted):
        for want in wanted:
            for index, value in enumerate(values):
                if value.lower().split("\t")[0] == want or want in value.lower():
                    for attempt in (value, value.split("\t")[0], index):
                        try:
                            write[knob].setValue(attempt)
                            return value
                        except Exception:
                            continue
        return None

    def build(self):
        """([movie Writes, HD first], thumbnail Write or None)."""
        job = self.job
        self.setup_root()
        plate = self.plate()
        work = self.to_work(plate)
        shown = self.burnins(work) if job.get("burnins", True) else work
        slated = self.netflix_slate(shown)
        if slated is not None:
            self.slate_used = "netflix"
        else:  # the built-in slate, switched in on the slate frame
            self.slate_used = "built-in"
            plate_hd = work if self.width == HD_W else self.to_hd(work)
            slate = self.slate(plate_hd)
            if self.width != HD_W:
                slate = self.to_format(slate, self.work_format, "SlateToWork")
            slated = self.make("Switch", "SlateSwitch", [shown, slate])  # 0 = plate, 1 = slate
            try:
                slated["which"].setExpression("frame < %d" % job["first"])
            except Exception as exc:
                self.warnings.append("SlateSwitch expression: %s" % exc)
        first, last = job["first"] - 1, job["last"]
        writes = []
        if self.width == UHD_W:  # 4K MOV, and the HD one through a Reformat
            writes.append(self.write(slated, job["mov_4k"], first, last, name=WRITE_4K_NODE))
            hd = self.make("Reformat", "ToHDMov", [slated])
            self.set(hd, "format", "SX_HD")
            self.set(hd, "black_outside", True)
            self.set(hd, "pbb", True, quiet=True)
            writes.insert(0, self.write(hd, job["mov"], first, last))
        else:
            writes.append(self.write(slated, job["mov"], first, last))
        if job.get("proxy_mov"):  # the small file that is uploaded, from the same pass
            writes.append(self.write(hd if self.width == UHD_W else slated, job["proxy_mov"], first, last, name=WRITE_PROXY_NODE,
                                     codec=job.get("proxy_codec")))
        thumb = None
        if job.get("thumbnail"):
            thumb = self.write(self.to_hd(plate), job["thumbnail"], mid_frame(job),
                               mid_frame(job), movie=False, name="ThumbWrite")
        return writes, thumb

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
        self.slate_used = "template"
        return [write], None


# -- rendering ----------------------------------------------------------------------
def render(nuke, job, synthetic=False):
    """Build and render. Returns (mov, thumbnail or None, warnings)."""
    folder = os.path.dirname(job["mov"])
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    for stale in (job["mov"], job.get("mov_4k"), job.get("proxy_mov"), job.get("thumbnail")):
        if stale and os.path.exists(stale):
            os.remove(stale)
    builder = Builder(nuke, job, synthetic)
    if job.get("template_nk"):
        movies, thumb = builder.from_template(job["template_nk"])
    else:
        movies, thumb = builder.build()
        nk = os.path.splitext(job["mov"])[0] + ".nk"
        try:
            nuke.scriptSaveAs(nk, 1)  # the exact slate + MOV script, for anyone to open
        except Exception as exc:
            builder.warnings.append("script not saved: %s" % exc)
    for warning in builder.warnings:
        log("warning: %s" % warning)
    job["slate_used"] = builder.slate_used
    first, last = job["first"] - 1, job["last"]
    files = [w["file"].value() for w in movies]
    log("rendering %s frames %d-%d (slate %d, %s slate)" % (
        ", ".join(files), first, last, first, builder.slate_used))
    if len(movies) > 1 and hasattr(nuke, "executeMultiple"):
        nuke.executeMultiple(movies, ((first, last, 1),))  # one pass for 4K and HD
    else:
        for movie in movies:
            nuke.execute(movie, first, last, 1)
    for path in files:
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            raise RuntimeError("Nuke rendered but %s is missing or empty" % path)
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


UPLOAD_TRIES = 3


def upload_file(sg, job, path, tries=UPLOAD_TRIES, sleep=time.sleep):
    """Upload ``path`` to the Version's movie field, retrying a dropped
    connection (big uploads over a proxy fail half-way). Returns
    (seconds, megabytes) of the successful try."""
    megabytes = os.path.getsize(path) / 1048576.0
    for attempt in range(1, tries + 1):
        started = time.time()
        try:
            sg.upload("Version", job["version_id"], path, "sg_uploaded_movie")
            return time.time() - started, megabytes
        except Exception as exc:
            if attempt == tries:
                raise
            log("%s: upload failed (%s), try %d of %d" % (job["shot"], exc, attempt + 1, tries))
            sleep(5 * attempt)


def upload(sg, job, mov, thumbnail):
    """The proxy (small H.264) when the job has one, else the master, goes to
    the Version's uploaded movie; sg_path_to_movie is always the master."""
    send = job.get("proxy_mov")
    if not send or not os.path.isfile(send):
        send = mov
    seconds, megabytes = upload_file(sg, job, send)
    job["timing"] = dict(job.get("timing") or {}, upload_seconds=round(seconds, 1),
                         upload_mb=round(megabytes, 1), uploaded=os.path.basename(send))
    log("%s: uploaded %s, %.0f MB in %.0fs (%.1f MB/s)" % (
        job["shot"], os.path.basename(send), megabytes, seconds, megabytes / max(seconds, 0.001)))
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
        "codec": "prores4444", "formats": ["HD"], "vendor": DEFAULT_VENDOR,
        "media_color": DEFAULT_MEDIA_COLOR,
        "slate": {"SHOW": "Self test", "EPISODE": "101", "SEQUENCE": "EP_1",
                  "SHOT": "TEST_0010", "VERSION": "TEST_0010",
                  "SUBMITTING_FOR": "Tech check", "VENDOR": "SlateX", "ARTIST": "pipeline",
                  "DATE": datetime.date.today().isoformat(), "FRAMES": "1001-1024",
                  "DURATION": "24", "CUT": "1001-1024", "HANDLES": "0",
                  "RESOLUTION": "1920x1080", "FPS": "24",
                  "COLOUR": "ACES - ACEScg > Output - Rec.709",
                  "SCOPE": "Self test of the review MOV render: Netflix slate frame, "
                           "burn-ins, ProRes encode.",
                  "SHOT_TYPES": "2D comp", "SHOT_DESCRIPTION": "Colour bars",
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
        log("SELFTEST OK %s (%d bytes, %s slate)%s" % (
            mov, os.path.getsize(mov), job.get("slate_used"),
            ", %d warning(s)" % len(warnings) if warnings else ""))
        for warning in warnings:
            log("SELFTEST warning: %s" % warning)
        return 0

    path = args[0]
    no_upload = "--no-upload" in args
    sg_env = args[args.index("--sg-env") + 1] if "--sg-env" in args else None
    job = read_job(path)
    job["plate"] = readable_plate(job)
    try:
        save_job(path, job, state="rendering", error=None, started=time.strftime("%H:%M:%S"))
        started = time.time()
        mov, thumb, warnings = render(nuke, job)
        job["timing"] = {"render_seconds": round(time.time() - started, 1)}
        log("%s: rendered in %.0fs" % (job["shot"], time.time() - started))
        if no_upload:
            save_job(path, job, state="rendered", warnings=warnings)
            return 0
        save_job(path, job, state="uploading", warnings=warnings)
        upload(connect(job, sg_env), job, mov, thumb)
        save_job(path, job, state="done", error=None)
        log("%s: Version %s done (render %ss, upload %ss)" % (
            job["shot"], job["version_id"], job["timing"].get("render_seconds"), job["timing"].get("upload_seconds")))
        return 0
    except Exception as exc:
        log("FAILED\n%s" % traceback.format_exc())
        save_job(path, job, state="failed", error=("%s" % exc).strip().splitlines()[0][:300]
                 if str(exc).strip() else repr(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
