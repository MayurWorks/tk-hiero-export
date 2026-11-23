# MIT License
#
# Copyright (c) 2026 SlateX
#
# Re-render the review MOV of shots that are ALREADY ingested.
#
# The slate of a review MOV is made when the plate is ingested: a Scope of Work
# written later (or changed later) is not on it, and re-running the sheet skips
# a plate that is already there, so it makes no new MOV job. This builds the
# MOV job again from what ShotGrid and the disk say now - the newest published
# plate, the Shot's scope / description / status, the Version - and hands it to
# the same dispatch (local worker or Deadline) as an ingest. The Version's MOV
# is replaced (uploaded again); no Version, plate or Cut is touched.
#
# Slate text the sheet put there (SHOT_TYPES, NOTES, LENS...) is kept from the
# MOV's previous job file when there is one; scope, description and status come
# from ShotGrid.
#
# Pure Python: no Hiero, no Nuke. ShotGrid is injected.

import os
from collections import namedtuple

try:
    from . import exr_header, fast_ingest, plate_publish as pp, review_job
except ImportError:  # loaded by file path (unit tests)
    import exr_header
    import fast_ingest
    import plate_publish as pp
    import review_job

Plan = namedtuple("Plan", "jobs skipped")
SLATE_FROM_SHOTGRID = (("SCOPE", "scope"), ("SHOT_DESCRIPTION", "description"), ("STATUS", "status"))


def _find_shots(sg, project, codes, sequence, scope_field):
    filters = [["project", "is", {"type": "Project", "id": project["id"]}]]
    if codes:
        filters.append(["code", "in", list(codes)])
    if sequence:
        filters.append(["sg_sequence.Sequence.code", "is", sequence])
    fields = ["code", "sg_sequence", "description", "sg_status_list", "sg_cut_in", "sg_cut_out"]
    lost = None
    if scope_field and scope_field not in fields:
        try:
            return sg.find("Shot", filters, fields + [scope_field]), None
        except Exception:
            lost = scope_field  # the field does not exist on this site
    return sg.find("Shot", filters, fields), lost


def _newest(rows, key):
    """The highest version_number per key (not left to the server's ordering)."""
    found = {}
    for row in rows:
        mine = row.get("version_number") or 0
        if key(row) not in found or mine > (found[key(row)].get("version_number") or 0):
            found[key(row)] = row
    return found


def shotgrid_slate(shot, scope_field):
    """The slate fields ShotGrid decides: SCOPE, SHOT_DESCRIPTION, STATUS."""
    scope = shot.get(scope_field) if scope_field else None
    description = shot.get("description")
    if scope_field == "description":
        description = None
    return {"SCOPE": scope, "SHOT_DESCRIPTION": description, "STATUS": shot.get("sg_status_list")}


def merged_slate(previous, fresh):
    """Old slate extras kept, ShotGrid's non-empty values on top."""
    slate = dict(previous or {})
    for key, value in fresh.items():
        if value is not None and str(value).strip():
            slate[key] = value
    return slate


def current_slate(job_slate, fresh):
    return all(str((job_slate or {}).get(k) or "") == str(v or "") for k, v in fresh.items()
               if v is not None and str(v).strip())


def plan(sg, project, config, shot_codes=None, sequence=None, changed_only=False,
         scan=pp.scan_sequence, read_header=exr_header.read_exr_header, read_old=None):
    """Review MOV jobs for the ingested shots asked for. Returns Plan(jobs,
    [(shot code, why not)]). Nothing is written. ``config``: fast_ingest's
    config dict (plate_type, scope_field, review, handles, artist,
    submitting_for, core)."""
    scope_field = config.get("scope_field")
    review = config.get("review") or {}
    read_old = read_old or _read_old_job
    shots, lost = _find_shots(sg, project, shot_codes, sequence, scope_field)
    jobs, skipped = [], []
    if shot_codes:
        for code in sorted(set(shot_codes) - set(s["code"] for s in shots)):
            skipped.append((code, "no such Shot in ShotGrid"))
    if not shots:
        return Plan(jobs, skipped)
    refs = [{"type": "Shot", "id": s["id"]} for s in shots]
    project_ref = {"type": "Project", "id": project["id"]}

    plates = _newest(sg.find(
        "PublishedFile",
        [["project", "is", project_ref], ["entity", "in", refs],
         ["published_file_type.PublishedFileType.code", "is", config["plate_type"]]],
        ["entity", "path", "version_number", "version", "code"],
        order=[{"field_name": "version_number", "direction": "desc"}]),
        lambda p: p["entity"]["id"])
    versions = {}
    for version in sg.find("Version", [["project", "is", project_ref], ["entity", "in", refs]],
                           ["code", "entity", "sg_path_to_movie", "sg_uploaded_movie"]):
        versions[(version["entity"]["id"], version["code"])] = version

    for shot in sorted(shots, key=lambda s: s["code"]):
        code = shot["code"]
        publish = plates.get(shot["id"])
        if not publish:
            skipped.append((code, "no published plate (ingest it first)"))
            continue
        path = ((publish.get("path") or {}).get("local_path") or "")
        pattern, padding = pp.to_printf_pattern(path)
        if not pattern:
            skipped.append((code, "the plate publish has no frame pattern: %s" % path))
            continue
        first, last, frames = scan(pattern, padding)
        if not frames:
            skipped.append((code, "plate frames not found on disk: %s" % pattern))
            continue
        version = versions.get((shot["id"], code))
        if version is None and publish.get("version"):
            version = next((v for v in versions.values() if v["id"] == publish["version"]["id"]), None)
        if version is None:
            skipped.append((code, "no Version %s (ingest it first)" % code))
            continue
        mov = version.get("sg_path_to_movie") or os.path.join(
            os.path.dirname(pattern), "mov", "HD", "%s.mov" % code)
        old = read_old(mov)
        fresh = shotgrid_slate(shot, scope_field)
        if changed_only and old and old.get("state") == "done" and current_slate(old.get("slate"), fresh):
            skipped.append((code, "the MOV's slate is already current"))
            continue
        header = read_header(pattern % first) or {}
        sequence_name = (shot.get("sg_sequence") or {}).get("name")
        formats = list(review.get("formats") or ["HD"])
        old = old or {}
        job = review_job.make_job(
            extra=merged_slate(old.get("slate"), fresh),
            version_id=version["id"], shot_id=shot["id"], shot=code, version_code=code,
            plate=pattern, first=first, last=last,
            cut_in=shot.get("sg_cut_in") if shot.get("sg_cut_in") is not None else first,
            cut_out=shot.get("sg_cut_out") if shot.get("sg_cut_out") is not None else last,
            mov=mov, mov_4k=fast_ingest.mov_4k_path(mov) if "4K" in formats else None, formats=formats,
            codec=review.get("codec"), upload_proxy=review.get("upload_proxy"), vendor=review.get("vendor"), vendor_logo=review.get("vendor_logo"),
            media_color=review.get("media_color"), slate_nk=review.get("slate_nk"),
            show=review.get("show") or project.get("name"), project=project.get("name"),
            sequence=sequence_name, scope=fresh["SCOPE"] or old.get("scope"),
            submitting_for=config.get("submitting_for") or old.get("submitting_for"),
            artist=config.get("artist") or old.get("artist"),
            handles=old.get("handles") if old.get("handles") is not None else (config.get("handles") or 0),
            width=header.get("width"), height=header.get("height"),
            pixel_aspect=header.get("pixel_aspect") or 1.0,
            fps=review.get("fps") or header.get("fps") or old.get("fps") or config.get("fps") or 24,
            ocio_config=review.get("ocio_config"), read_colorspace=review.get("read_colorspace"),
            write_colorspace=review.get("write_colorspace"), status=fresh["STATUS"],
            template_nk=review.get("template_nk") or None, burnins=review.get("burnins", True),
            core=config.get("core"),
        )
        jobs.append(job)
    if lost and jobs:
        skipped.append(("*", "Shot has no field %s: the slate has no Scope of Work. Run "
                        "nfa-shotgrid-project-creator/ensure_schema.py" % lost))
    return Plan(jobs, skipped)


def write_jobs(jobs):
    """Write the job files; returns their paths. A previous render's log is
    kept as it is (the worker appends)."""
    return [review_job.write_job(job) for job in jobs]


def describe(job):
    scope = (job.get("slate") or {}).get("SCOPE") or "(no scope)"
    return "%s: re-render %s frames %d-%d -> %s | %s" % (
        job["shot"], os.path.basename(job["plate"]), job["first"], job["last"], job["mov"],
        scope if len(scope) < 70 else scope[:67] + "...")


def _read_old_job(mov):
    path = review_job.job_path({"mov": mov})
    try:
        return review_job.read_job(path) if os.path.isfile(path) else None
    except Exception:
        return None
