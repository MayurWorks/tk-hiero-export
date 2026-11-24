# MIT License
#
# Copyright (c) 2026 SlateX
#
# Everything a fast ingest does, without a user interface: the ingest panel
# (in Hiero) and the headless ingest (sx_ingest, the watch folder) both call
# these, so they behave the same.
#
#   sources       plate folders, a shot sheet (.csv / .xlsx), an editorial cut
#                 list (.edl / .xml / .fcpxml / .otio) - any mix
#   checks        naming and ShotGrid match (the gate's rules), plate QC,
#                 statuses / templates ShotGrid knows, deleted Shots that still
#                 own folders, frame numbers that would change
#   run           fast_ingest + review MOV dispatch
#
# Settings come through two callables, get_setting(name) and
# get_template(name), so the app (panel) and a bootstrapped configuration
# (headless) plug in the same way. No Qt and no Hiero in here.

import ast
import datetime
import os
from concurrent.futures import ThreadPoolExecutor

try:
    from . import cutlist, fast_ingest, ingest_naming, ingest_options, ingest_plan, ingest_scan
    from . import ingest_sheet, plate_qc, review_dispatch, review_job
except ImportError:  # unit tests and the headless tool load the files directly
    import cutlist
    import fast_ingest
    import ingest_naming
    import ingest_options
    import ingest_plan
    import ingest_scan
    import ingest_sheet
    import plate_qc
    import review_dispatch
    import review_job


# -- ShotGrid facts ----------------------------------------------------------------
def load_shots(sg, project):
    rows = sg.find("Shot", [["project", "is", project]], ["code", "sg_sequence"])
    return dict((r["code"], {"sequence": (r.get("sg_sequence") or {}).get("name")}) for r in rows)


def load_sequences(sg, project):
    return set(r["code"] for r in sg.find("Sequence", [["project", "is", project]], ["code"]))


def _valid_values(sg, entity_type, field):
    try:
        schema = sg.schema_field_read(entity_type, field)
        return list(schema[field]["properties"]["valid_values"]["value"])
    except Exception:
        return []


def load_choices(sg):
    templates = sg.find("TaskTemplate", [["entity_type", "is", "Shot"]], ["code"])
    return {
        "statuses": _valid_values(sg, "Shot", "sg_status_list"),
        "templates": sorted(t["code"] for t in templates if t.get("code")),
        "cut_types": _valid_values(sg, "Cut", "sg_cut_type"),
    }


def project_expect(sg, project):
    """The project's format and rate, for plate QC (whatever fields exist)."""
    try:
        known = set(sg.schema_field_read("Project"))
    except Exception:
        known = set()
    fields = [f for f in ("sg_format_width", "sg_format_height", "sg_frame_rate") if f in known]
    if not fields:
        return {}
    row = sg.find_one("Project", [["id", "is", project["id"]]], fields) or {}
    return {"width": row.get("sg_format_width"), "height": row.get("sg_format_height"),
            "fps": row.get("sg_frame_rate")}


# -- planning ------------------------------------------------------------------------
def planner_settings(get_setting):
    return {
        "shot_pattern": get_setting("ingest_shot_pattern"),
        "sequence_pattern": get_setting("ingest_sequence_pattern"),
        "allow_new_shots": get_setting("ingest_allow_new_shots"),
        "plate_extension": get_setting("ingest_plate_extension"),
    }


def make_planner(sg, project, get_setting):
    rules = get_setting("ingest_sequence_rules") or None
    if rules:  # custom rules first, the built-in E<n> -> EP_<n> after them
        rules = [dict(r) for r in rules] + list(ingest_naming.DEFAULT_RULES)
    strip = get_setting("ingest_strip_suffix")
    kwargs = {}
    if rules:
        kwargs["rules"] = rules
    if strip is not None and strip != "":
        kwargs["strip_suffix"] = strip
    return ingest_plan.Planner(load_shots(sg, project), load_sequences(sg, project),
                               planner_settings(get_setting), **kwargs)


def items_from_folders(paths, planner, known=()):
    """Plan items for plates found under files / folders (as Add folder)."""
    sequences, skipped = ingest_scan.find_sequences(paths)
    known = set(known)
    sequences = [s for s in sequences if s.pattern not in known]
    return planner.build(sequences), skipped


def _int(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def items_from_sheet(path, planner, known=(), bulk_status=None, bulk_template=None):
    """
    Plan items for a shot sheet's rows. Returns (items, problems): rows that
    cannot be used are problems (text with the spreadsheet row number).
    """
    rows, problems = ingest_sheet.load(path, ingest_scan.find_sequences)
    known = set(known)
    rows = [r for r in rows if r.sequence.pattern not in known]
    if not rows:
        return [], problems
    items = planner.build([r.sequence for r in rows])
    for item, row in zip(items, rows):
        f = row.fields
        shot = f["shot"].strip()
        # the Sequence the sheet's Shot belongs to: ShotGrid's, else the shot
        # name's (STRM_E3_0214 -> EP_3), else the plate file's - never only the
        # plate file's, whose name is often the camera's (A001C003_...)
        own = (planner.shots.get(shot) or {}).get("sequence")
        guessed = own or planner.sequence_for_shot(shot) or item.sequence_code
        sequence, note = planner.conform_sequence(f.get("sequence"), shot, guessed)
        if note:
            item.own_notes.append(note)
        planner.evaluate(item, shot_code=f["shot"], sequence_code=sequence or guessed or "")
        item.shot_status = f.get("status") or bulk_status
        item.task_template = f.get("task_template") or bulk_template
        item.handles = ingest_sheet.parse_handles(f.get("handles"))
        item.scope = f.get("scope") or None
        item.description = f.get("description") or None
        item.slate = dict(row.slate)
        item.source = "sheet row %d" % row.number
        if f.get("handles") and item.handles is None:
            item.own_notes.append("handles '%s' is not a number, run-wide handles used" % f["handles"])
        cut_in, cut_out = _int(f.get("cut_in")), _int(f.get("cut_out"))
        if cut_in is not None and cut_out is not None:
            if cut_out < cut_in:
                item.sheet_errors.append("Cut Out %d is before Cut In %d" % (cut_out, cut_in))
            else:
                item.cut = cutlist.CutInfo(order=_int(f.get("cut_order")), cut_in=cut_in, cut_out=cut_out,
                                           duration=cut_out - cut_in + 1, source="sheet", method="sheet")
                if cut_in < item.sequence.first or cut_out > item.sequence.last:
                    item.cut_errors.append("sheet cut %d-%d is outside the plate %d-%d" % (
                        cut_in, cut_out, item.sequence.first, item.sequence.last))
    return items, problems


def check_choices(items, choices):
    """Statuses / task templates ShotGrid does not have stop their row (one
    bad value would fail the whole batch of new Shots)."""
    statuses, templates = choices.get("statuses") or [], choices.get("templates") or []
    for it in items:
        it.sheet_errors = [e for e in it.sheet_errors
                           if not e.startswith(("status '", "task template '"))]
        if it.shot_status and statuses and it.shot_status not in statuses:
            it.sheet_errors.append("status '%s' is not a ShotGrid Shot status" % it.shot_status)
        if it.task_template and templates and it.task_template not in templates:
            it.sheet_errors.append("task template '%s' not found" % it.task_template)


def run_qc(items, expect=None, settings=None, workers=8, progress=None):
    """Plate QC for every item, several plates at a time (it is disk-bound)."""
    def one(item):
        try:
            item.qc = plate_qc.check_plate(item.sequence, expect, settings, label=item.shot_code)
        except Exception as exc:  # QC must never stop an ingest by crashing
            item.qc = plate_qc.QcResult()
            item.qc.add("warning", "QC could not run: %s" % exc, item.shot_code)
        if progress:
            progress(item)
        return item

    if not items:
        return items
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as pool:
        list(pool.map(one, items))
    return items


def apply_cut_list(path, items, planner, handles=0, plate_roots=(), fps=24.0):
    """
    Put ``items`` on the edit in ``path``. Shots in the edit without an item
    are looked for under ``plate_roots`` and get items of their own. Returns
    (cut, new_items, unmatched_events).
    """
    cut = cutlist.load(path, fps)
    matcher = cutlist.ShotMatcher(planner.settings.get("shot_pattern"), planner.shots.keys())
    unmatched = cutlist.apply(items, cut, matcher, handles)
    new_items = []
    wanted = [e.shot for e in unmatched if e.shot]
    if wanted and plate_roots:
        found = cutlist.find_plates(wanted, plate_roots, ingest_scan.find_sequences)
        known = set(i.sequence.pattern for i in items)
        sequences = [found[s] for s in wanted if s in found and found[s].pattern not in known]
        if sequences:
            new_items = planner.build(sequences)
            by_pattern = dict((found[s].pattern, s) for s in found)
            for item in new_items:
                planner.evaluate(item, shot_code=by_pattern.get(item.sequence.pattern, item.shot_code))
                item.source = "found for %s" % cut.name
            cutlist.apply(items + new_items, cut, matcher, handles)
            unmatched = [e for e in cut.events
                         if not e.shot or e.shot not in set(i.shot_code for i in items + new_items)]
    return cut, new_items, unmatched


def blocking_checks(items, sg, project, options, roots=(), plate_template=None):
    """
    What must not run: (runnable, {id(item): reason}, warnings). Deleted
    Shots that still own folders; in place, frame numbers a custom start
    frame would change; copying, a different plate already in the project
    (unless Replace plates).
    """
    blocked = {}
    for item, why, _ids in ingest_options.orphaned_folder_conflicts(sg, project, items):
        blocked[id(item)] = why
    for item, why in ingest_options.renumber_conflicts({}, items, options):
        blocked.setdefault(id(item), why)
    if plate_template is not None and not options.in_place:
        for item in items:
            text, stop = fast_ingest.plate_plan(item, plate_template, options)
            if stop:
                blocked.setdefault(id(item), text)
    runnable = [i for i in items if id(i) not in blocked]
    warnings = []
    if options.in_place:
        warnings = ["%s is outside project storage; it becomes the plate's final path, so it must "
                    "never move" % p for p in ingest_options.outside_storage(
                        [i.sequence.pattern for i in runnable], roots)]
    return runnable, blocked, warnings


def _versioned(template):
    """True for the pre-November-2026 layouts (p<version> folders)."""
    return "version" in (getattr(template, "keys", None) or {})


def copy_template(get_template, templates=None, warn=None):
    """The configured plate template, with the old p<version> one swapped for
    shot_plate (<Shot>.####.exr) from ``templates`` (tk.templates), so plate
    names never depend on which configuration commit a project runs. ``warn``
    is told when the swap happens."""
    template = get_template("template_copy_path")
    if (template is None or _versioned(template)) and templates is not None:
        current = templates.get("shot_plate")
        if current is not None:
            if template is not None and warn:
                warn("template_copy_path is the old versioned plate template (%s); using shot_plate (%s). "
                     "Point the Pipeline Configuration at the current config commit."
                     % (getattr(template, "definition", template), getattr(current, "definition", current)))
            return current
    return template


def plate_template(get_template, options, templates=None):
    """The tk template plates are copied to, None when they stay in place.
    Raises when copying but template_copy_path gives no template. A
    configuration that still names the old p<version> plate template gets
    shot_plate (<Shot>.####.exr) from ``templates`` (tk.templates) instead."""
    if options.in_place:
        return None
    try:
        template = copy_template(get_template, templates)
    except Exception as exc:
        raise ValueError("the plate template (template_copy_path) is not usable: %s" % exc)
    if template is None:
        raise ValueError("template_copy_path names no template, so plates cannot be copied "
                         "into the project (or tick Keep plates where they are)")
    return template


def mov_template(get_template):
    """The review MOV template; None (the mov/HD/<Shot>.mov layout under the
    project) when the configuration still names the old p<version> one."""
    try:
        template = get_template("template_plate_path")
    except Exception:
        return None
    return None if template is None or _versioned(template) else template


def review_formats(text):
    formats = [f.strip().upper() for f in str(text or "HD").replace(";", ",").split(",") if f.strip()]
    formats = [f for f in formats if f in ("HD", "4K")]
    return formats or ["HD"]


# -- running -------------------------------------------------------------------------
def fast_config(get_setting, get_template, options, core=None, user=None, templates=None):
    try:
        task_filter = ast.literal_eval(get_setting("default_task_filter") or "[]")
    except (ValueError, SyntaxError):
        task_filter = []
    copying = not options.in_place
    return {
        "plate_type": get_setting("exr_plate_published_file_type"),
        "plate_template": plate_template(get_template, options, templates),
        "replace_plates": bool(getattr(options, "replace_plates", False)),
        "start_frame": options.start_frame if copying else None,
        "copy_workers": get_setting("ingest_copy_workers") or 8,
        "parallel_shots": get_setting("ingest_parallel_shots") or 3,
        "mov_template": mov_template(get_template),
        "default_template": get_setting("default_task_template") or None,
        "task_filter": task_filter,
        "handles": options.handles or 0,
        "create_cut": bool(get_setting("ingest_create_cut")),
        "cut_type": options.cut_type,
        "scope_field": get_setting("review_scope_field") or None,
        "submitting_for": get_setting("review_submitting_for"),
        "artist": (user or {}).get("name"),
        "core": core,
        "review": review_settings(get_setting),
    }


def review_settings(get_setting):
    """The review MOV settings a job carries (see render_review.py)."""
    return {
        "template_nk": get_setting("review_template_nk") or None,
        "burnins": bool(get_setting("review_burnins")),
        "ocio_config": get_setting("review_ocio_config"),
        "read_colorspace": get_setting("review_read_colorspace"),
        "write_colorspace": get_setting("review_write_colorspace"),
        "slate_nk": get_setting("review_slate_nk") or None,
        "codec": get_setting("review_codec") or "prores4444",
        "upload_proxy": get_setting("review_upload_proxy") or "h264",
        "formats": review_formats(get_setting("review_formats")),
        "vendor": get_setting("review_vendor") or None,
        "vendor_logo": get_setting("review_vendor_logo") or "",
        "media_color": get_setting("review_media_color") or None,
        "show": get_setting("review_show") or None,
    }


def dispatch_settings(get_setting, session=None, nuke_exe=None, nuke_version=None,
                      log_folder=None, project_name=None):
    nuke_exe = get_setting("review_nuke") or nuke_exe or find_nuke()
    return {
        "mode": get_setting("review_render_on"),
        "workers": get_setting("review_workers") or 4,
        "nuke": nuke_exe,
        "nuke_args": get_setting("review_nuke_args") or "-t",
        "python": review_dispatch.find_python(get_setting("review_python") or ""),
        "session": session,
        "log_folder": log_folder or os.path.join(os.path.expanduser("~"), ".shotgun", "logs"),
        "deadlinecommand": review_dispatch.find_deadlinecommand(),
        "sg_env": get_setting("review_deadline_sg_env") or None,
        "farm_nuke": get_setting("review_deadline_nuke") or nuke_exe,
        "nuke_version": nuke_version,
        "pool": get_setting("review_deadline_pool"),
        "group": get_setting("review_deadline_group"),
        "project": project_name,
    }


NUKE_GLOBS = ("/apps/linux/2d/foundary/Nuke*/Nuke[0-9]*", "/apps/linux/2d/foundry/Nuke*/Nuke[0-9]*",
              "/usr/local/Nuke*/Nuke[0-9]*", "/opt/Nuke*/Nuke[0-9]*", "/opt/Foundry/Nuke*/Nuke[0-9]*")


def find_nuke(globs=NUKE_GLOBS):
    """The newest Nuke executable installed in the usual places, or None."""
    import glob
    import re

    found = []
    for pattern in globs:
        for path in glob.glob(pattern):
            name = os.path.basename(path)
            match = re.match(r"^Nuke(\d+)\.(\d+)$", name)
            if match and os.access(path, os.X_OK) and os.path.isfile(path):
                found.append(((int(match.group(1)), int(match.group(2))), path))
    return sorted(found)[-1][1] if found else None


def run_fast(items, sg, tk, sgtk_module, project, config, user=None, logger=None, progress=None,
             mov_sink=None):
    """The fast ingest; ``mov_sink(job_path)`` gets each MOV job the moment it
    is written (a review_dispatch Stream's ``add``)."""
    engine = fast_ingest.FastIngest(sg, tk, sgtk_module, project, config, user=user, logger=logger)
    return engine.run(items, progress, mov_sink=mov_sink)


def dispatch_movs(results, dispatch, log=None):
    jobs = [r.job for r in results if r.job]
    if not jobs:
        return None, "no MOV to render"
    return dispatch.run(jobs, review_job.read_job)


def stamp():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
