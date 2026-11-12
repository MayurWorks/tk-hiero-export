# MIT License
#
# Copyright (c) 2026 SlateX
#
# The review MOV of a fast ingest: one Nuke script per plate that renders a
# slate frame (the frame before the plate) followed by the plate, reformatted
# to HD, to an H.264 MOV. The script comes from a template .nk with __TOKEN__
# placeholders (review_template_nk), or the built-in one below. Studios
# replace the template with their own slate: build it in Nuke, put the tokens
# in, save it - every knob in it is then known to be valid for their Nuke.
#
# Pure Python: no Nuke, no Hiero, no ShotGrid.

import datetime
import json
import os
import re

TOKEN_RE = re.compile(r"__([A-Z][A-Z0-9_]*)__")

# Every token a template may use. Text tokens (shown on the slate) are escaped
# for a quoted .nk string; path/number tokens are put in as they are.
TEXT_TOKENS = ("PROJECT", "SEQUENCE", "SHOT", "VERSION", "SCOPE", "SUBMITTING_FOR",
               "DATE", "ARTIST", "FRAMES", "HANDLES", "RESOLUTION", "PLATE_NAME", "STATUS")
RAW_TOKENS = ("PLATE", "MOV", "FIRST", "LAST", "SLATE_FRAME", "FRAME_COUNT", "CUT_IN",
              "CUT_OUT", "FPS", "OCIO_CONFIG", "READ_COLORSPACE", "WRITE_COLORSPACE",
              "COLOR_MANAGEMENT", "WIDTH", "HEIGHT")
WRITE_NODE = "ReviewWrite"

DEFAULT_TEMPLATE = r"""Root {
 inputs 0
 first_frame __SLATE_FRAME__
 last_frame __LAST__
 fps __FPS__
 format "1920 1080 0 0 1920 1080 1 HD_1080"
 colorManagement __COLOR_MANAGEMENT__
 OCIO_config __OCIO_CONFIG__
}
Constant {
 inputs 0
 channels rgb
 color {0.02 0.02 0.02 1}
 format "1920 1080 0 0 1920 1080 1 HD_1080"
 name SlateBG
}
Text2 {
 message "__PROJECT__   |   __SEQUENCE__   |   __SHOT__\n\nVERSION         __VERSION__\nPLATE           __PLATE_NAME__\nFRAMES          __FRAMES__\nHANDLES         __HANDLES__\nRESOLUTION      __RESOLUTION__   @ __FPS__ fps\nSUBMITTING FOR  __SUBMITTING_FOR__\n\nSCOPE OF WORK\n__SCOPE__\n\n__DATE__   __ARTIST__"
 box {120 80 1800 1000}
 xjustify left
 yjustify top
 global_font_scale 0.42
 name SlateText
}
Read {
 inputs 0
 file "__PLATE__"
 first __FIRST__
 last __LAST__
 origfirst __FIRST__
 origlast __LAST__
 before black
 after black
 colorspace "__READ_COLORSPACE__"
 name PlateRead
}
Reformat {
 format "1920 1080 0 0 1920 1080 1 HD_1080"
 resize fit
 black_outside true
 name ToHD
}
Switch {
 inputs 2
 which {{"frame < __FIRST__"}}
 name SlateSwitch
}
Write {
 file "__MOV__"
 file_type mov
 mov64_codec h264
 mov64_fps __FPS__
 colorspace "__WRITE_COLORSPACE__"
 first __SLATE_FRAME__
 last __LAST__
 use_limit true
 create_directories true
 name ReviewWrite
}
"""


def nk_text(value):
    """``value`` made safe inside a quoted .nk string (TCL)."""
    text = "" if value is None else str(value)
    for char in ("\\", '"', "[", "]", "{", "}", "$"):
        text = text.replace(char, "\\" + char)
    return text.replace("\r", "").replace("\n", "\\n")


def fill(template, values):
    """The template with every __TOKEN__ replaced. Unknown tokens are left as
    they are (a studio template may use __TOKEN__ text of its own)."""

    def replace(match):
        name = match.group(1)
        if name not in values:
            return match.group(0)
        value = values[name]
        if name in TEXT_TOKENS:
            return nk_text(value)
        return "" if value is None else str(value)

    return TOKEN_RE.sub(replace, template)


def load_template(path):
    """The template text: the file at ``path``, or the built-in one."""
    if path:
        with open(path) as handle:
            return handle.read()
    return DEFAULT_TEMPLATE


def nuke_pattern(pattern):
    """A %04d / #### sequence path the way a Nuke Read takes it (%04d)."""
    match = re.search(r"#+", pattern)
    if match:
        return pattern[:match.start()] + "%%0%dd" % len(match.group(0)) + pattern[match.end():]
    return pattern


def slate_values(job):
    """Token values for one job dict (see make_job)."""
    first, last = job["first"], job["last"]
    handles = job.get("handles") or 0
    width, height = job.get("width"), job.get("height")
    resolution = "%sx%s" % (width, height) if width and height else "-"
    return {
        "PROJECT": job.get("project") or "",
        "SEQUENCE": job.get("sequence") or "",
        "SHOT": job["shot"],
        "VERSION": job["version_code"],
        "SCOPE": job.get("scope") or "-",
        "SUBMITTING_FOR": job.get("submitting_for") or "",
        "DATE": job.get("date") or datetime.date.today().isoformat(),
        "ARTIST": job.get("artist") or "",
        "FRAMES": "%d-%d (%d)   cut %d-%d" % (first, last, last - first + 1,
                                              job["cut_in"], job["cut_out"]),
        "HANDLES": str(handles),
        "RESOLUTION": resolution,
        "PLATE_NAME": os.path.basename(job["plate"]),
        "STATUS": job.get("status") or "",
        "PLATE": nuke_pattern(job["plate"]),
        "MOV": job["mov"],
        "FIRST": first,
        "LAST": last,
        "SLATE_FRAME": first - 1,
        "FRAME_COUNT": last - first + 1,
        "CUT_IN": job["cut_in"],
        "CUT_OUT": job["cut_out"],
        "FPS": job.get("fps") or 24,
        "OCIO_CONFIG": job.get("ocio_config") or "aces_1.2",
        "READ_COLORSPACE": job.get("read_colorspace") or "",
        "WRITE_COLORSPACE": job.get("write_colorspace") or "",
        "COLOR_MANAGEMENT": "OCIO" if job.get("ocio_config") != "nuke-default" else "Nuke",
        "WIDTH": width or "",
        "HEIGHT": height or "",
    }


def make_job(**fields):
    """
    A job dict. Required: version_id, shot_id, shot, version_code, plate,
    first, last, cut_in, cut_out, mov, nk. Optional: project, sequence, scope,
    submitting_for, artist, handles, width, height, fps, ocio_config,
    read_colorspace, write_colorspace, status.
    """
    required = ("version_id", "shot_id", "shot", "version_code", "plate", "first", "last",
                "cut_in", "cut_out", "mov", "nk")
    missing = [k for k in required if fields.get(k) is None]
    if missing:
        raise ValueError("review job is missing %s" % ", ".join(missing))
    job = dict(fields)
    job.setdefault("date", datetime.date.today().isoformat())
    job["slate_frame"] = job["first"] - 1
    job["write_node"] = WRITE_NODE
    job["state"] = "queued"
    return job


def job_path(job):
    """Where the job file lives: next to its Nuke script."""
    return os.path.splitext(job["nk"])[0] + ".job.json"


def write_job(job, template_text):
    """Write the job's Nuke script and job file. Returns the job file path."""
    folder = os.path.dirname(job["nk"])
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    with open(job["nk"], "w") as handle:
        handle.write(fill(template_text, slate_values(job)))
    path = job_path(job)
    save_job(path, job)
    return path


def save_job(path, job):
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(job, handle, indent=1, sort_keys=True)
    os.replace(tmp, path)


def read_job(path):
    with open(path) as handle:
        return json.load(handle)
