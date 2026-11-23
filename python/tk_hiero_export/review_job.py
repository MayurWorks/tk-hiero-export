# MIT License
#
# Copyright (c) 2026 SlateX
#
# A review MOV job: everything render_review.py needs to render one plate's
# review MOV (Netflix-style slate as frame 1, plate in HD with burn-ins) and
# upload it to its Version, as a JSON file next to the MOV. The panel and the
# worker follow its "state": queued -> starting -> rendering -> uploading ->
# done, or failed with "error".
#
# Pure Python: no Nuke, no Hiero, no ShotGrid.

import datetime
import json
import os
import re

REQUIRED = ("version_id", "shot_id", "shot", "version_code", "plate", "first", "last",
            "cut_in", "cut_out", "mov")
DONE_STATES = ("done", "failed", "rendered")


def slate_fields(job, extra=None):
    """The slate's text, keyed like render_review.SLATE_ROWS, plus every
    shot-sheet column (``extra``: TOKEN -> text). Sheet values win for the
    free-text fields (scope, submitting for, notes...), never for the facts
    taken from the files (frames, resolution)."""
    first, last = job["first"], job["last"]
    width, height = job.get("width"), job.get("height")
    fields = dict((k, v) for k, v in (extra or {}).items() if str(v or "").strip())
    facts = {
        "SHOT": job["shot"],
        "VERSION": job["version_code"],
        "FRAMES": "%d - %d" % (first, last),
        "DURATION": "%d frames" % (last - first + 1),
        "CUT": "%d - %d" % (job["cut_in"], job["cut_out"]),
        "HANDLES": str(job.get("handles") or 0),
        "RESOLUTION": "%sx%s" % (width, height) if width and height else "",
        "FPS": ("%g" % float(job["fps"])) if job.get("fps") else "",
        "COLOUR": " > ".join(x for x in (job.get("read_colorspace"),
                                         job.get("write_colorspace")) if x),
    }
    fields.update(facts)
    episode = re.search(r"(?:^|_)EP?_?0*(\d+)$", job.get("sequence") or "", re.IGNORECASE)
    defaults = {
        "SHOW": job.get("show") or job.get("project"), "SEQUENCE": job.get("sequence"),
        "EPISODE": episode.group(1) if episode else None,
        "SCOPE": job.get("scope"), "SUBMITTING_FOR": job.get("submitting_for"),
        "ARTIST": job.get("artist"), "DATE": datetime.date.today().isoformat(),
        "STATUS": job.get("status"), "VENDOR": job.get("vendor"),
        "MEDIA_COLOR": job.get("media_color"),
    }
    for key, value in defaults.items():
        if not fields.get(key) and value:
            fields[key] = value
    return dict((k, "" if v is None else str(v)) for k, v in fields.items())


NO_PROXY = ("none", "off", "no", "false", "0")


def proxy_job_fields(job):
    """The small H.264 file that is uploaded to the Version instead of the
    ProRes master (ProRes 4444 is hundreds of MB per shot, and ShotGrid
    transcodes whatever it gets for the web anyway). ``upload_proxy`` is the
    proxy's codec ("h264", the default) or "none" to upload the master. No
    proxy when the master is already that codec or the studio's own slate .nk
    writes the MOV."""
    wanted = str(job.get("upload_proxy") or "h264").strip().lower()
    master = str(job.get("codec") or "prores4444").strip().lower()
    if wanted in NO_PROXY or wanted == master or job.get("template_nk"):
        return {"upload_proxy": "none", "proxy_mov": None, "proxy_codec": None}
    return {"upload_proxy": wanted, "proxy_codec": wanted,
            "proxy_mov": os.path.splitext(job["mov"])[0] + "_h264.mov"}


def make_job(extra=None, **fields):
    """A job dict. Required: version_id, shot_id, shot, version_code, plate,
    first, last, cut_in, cut_out, mov. Optional: project, sequence, scope,
    submitting_for, artist, handles, width, height, fps, ocio_config,
    read_colorspace, write_colorspace, status, thumbnail, template_nk, core,
    burnins, mov_4k, formats, codec, upload_proxy, vendor, vendor_logo, media_color,
    slate_nk, show. ``extra``: shot-sheet columns for the slate."""
    missing = [k for k in REQUIRED if fields.get(k) is None]
    if missing:
        raise ValueError("review job is missing %s" % ", ".join(missing))
    job = dict(fields)
    job.setdefault("thumbnail", os.path.splitext(job["mov"])[0] + "_thumb.jpg")
    job.setdefault("burnins", True)
    job.update(proxy_job_fields(job))
    job["slate_frame"] = job["first"] - 1
    job["slate"] = slate_fields(job, extra)
    job["state"] = "queued"
    job["created"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return job


def job_path(job):
    """Where the job file lives: next to the MOV."""
    return os.path.splitext(job["mov"])[0] + ".job.json"


def write_job(job):
    """Write the job file (creating the MOV folder). Returns its path."""
    path = job_path(job)
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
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


def reset(path):
    """Queue a job again (retry)."""
    job = read_job(path)
    job.update(state="queued", error=None)
    save_job(path, job)
    return job
