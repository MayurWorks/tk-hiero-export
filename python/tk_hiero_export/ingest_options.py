# MIT License
#
# Copyright (c) 2026 SlateX
#
# What the ingest panel adds on top of a plain export: a ShotGrid status and a
# task template per plate, and a few run-wide export adjustments. Statuses and
# templates travel the way the export already understands them - Hiero tags on
# the track items, mapped in the preset's sg_status_hiero_tags /
# task_template_map (read by shot_updater.py). Pure Python: no hiero, no Qt.

import contextlib
import os

try:
    from . import ingest_plan as plan
except ImportError:  # unit tests load the files directly
    import ingest_plan as plan

STATUS_TAG = "SX status: %s"
TEMPLATE_TAG = "SX template: %s"
# On a track item: the export registers the clip's own EXR files as the plate
# (no copy) and the Nuke script reads them where they are. Read by
# sg_copy_plate_export.py and sg_nuke_shot_export.py through is_in_place().
IN_PLACE_TAG = "SX plates: in place"
SG_PROPERTIES = "shotgunShotCreateProperties"

# Hiero ShotProcessor preset keys for the run-wide adjustments. Only keys the
# preset actually has are touched (see run_overrides).
HANDLES_KEYS = (("cutUseHandles", True), ("cutHandles", None))
START_FRAME_KEYS = (("startFrameSource", "Custom"), ("startFrameIndex", None))


# Scope of Work and Description travel to the Hiero export's Shot updater
# (shot_updater.py) on a tag of the track item - metadata keys below - and,
# for the same Hiero session, in PENDING_SHOT_TEXT keyed by shot code (Hiero
# builds can drop tag metadata). Same rules as the fast ingest: the scope goes
# to review_scope_field when the Shot has that field (never into Description),
# a blank value never clears what ShotGrid has.
SHOT_TEXT_TAG = "SX shot text"
SCOPE_KEY = "tag.sx_scope"
DESCRIPTION_KEY = "tag.sx_description"
DESCRIPTION_FIELD = "description"
PENDING_SHOT_TEXT = {}


def shot_text(item):
    """{"scope": ..., "description": ...} of a plan item, only what is set."""
    text = {}
    if (getattr(item, "scope", None) or "").strip():
        text["scope"] = item.scope.strip()
    if (getattr(item, "description", None) or "").strip():
        text["description"] = item.description.strip()
    return text


def remember_shot_text(items):
    """Keep the text of ``items`` for the export's Shot updater. Returns how
    many shots have some."""
    count = 0
    for item in items:
        text = shot_text(item)
        if text:
            PENDING_SHOT_TEXT[item.shot_code] = text
            count += 1
    return count


def tag_shot_text(tag, text):
    """Write ``text`` into a Hiero tag's metadata. Never raises."""
    try:
        meta = tag.metadata()
        if text.get("scope"):
            meta.setValue(SCOPE_KEY, text["scope"])
        if text.get("description"):
            meta.setValue(DESCRIPTION_KEY, text["description"])
        return True
    except Exception:
        return False


def shot_text_for(shot_code, tags=()):
    """The text for ``shot_code``: from the track item's shot-text tag, else
    from PENDING_SHOT_TEXT. {} when there is none."""
    for tag in tags or ():
        try:
            if tag.name() != SHOT_TEXT_TAG:
                continue
            meta = tag.metadata()
            text = {}
            for key, name in ((SCOPE_KEY, "scope"), (DESCRIPTION_KEY, "description")):
                value = meta.value(key) if meta.hasKey(key) else None
                if value and str(value).strip():
                    text[name] = str(value).strip()
            if text:
                return text
        except Exception:
            continue
    return dict(PENDING_SHOT_TEXT.get(shot_code) or {})


def shot_text_fields(text, scope_field, shot_fields):
    """Shot data for ``text``. ``shot_fields``: the Shot's field names.
    Returns (data, warnings). The scope goes to ``scope_field`` only when the
    Shot has it; Description is only written with a real value."""
    data, warnings = {}, []
    fields = set(shot_fields or ())
    if text.get("scope"):
        if scope_field and scope_field in fields:
            data[scope_field] = text["scope"]
        else:
            warnings.append("Scope of Work NOT saved: Shot has no field %s (run "
                            "nfa-shotgrid-project-creator/ensure_schema.py)" % (scope_field or "(none set)"))
    if text.get("description") and scope_field != DESCRIPTION_FIELD and DESCRIPTION_FIELD in fields:
        data[DESCRIPTION_FIELD] = text["description"]
    return data, warnings


class RunOptions(object):
    """Run-wide choices. ``None`` means "leave the preset as it is".

    ``fast``: the panel's own ingest (no Hiero export); ``in_place``: the
    plates are published where they are instead of being copied into the
    project; ``replace_plates``: a different plate already in the project is
    moved to _old/<stamp>/ instead of stopping that shot."""

    def __init__(self, handles=None, start_frame=None, cut_type=None, dry_run=False,
                 in_place=False, fast=None, replace_plates=False):
        self.handles = handles
        self.start_frame = start_frame
        self.cut_type = cut_type
        self.dry_run = dry_run
        self.in_place = in_place
        self.fast = in_place if fast is None else fast
        self.replace_plates = replace_plates


def tags_for(item, in_place=False):
    """Hiero tag names to put on the item's track item."""
    names = [IN_PLACE_TAG] if in_place else []
    if shot_text(item):
        names.append(SHOT_TEXT_TAG)
    if item.shot_status:
        names.append(STATUS_TAG % item.shot_status)
    if item.task_template:
        names.append(TEMPLATE_TAG % item.task_template)
    return names


def ensure_tag_maps(sg_properties, items):
    """
    Add the (tag, value) pairs the items need to the preset's status and task
    template maps. Additive on purpose: the export tasks read these maps after
    startProcessing returns, so they must not be taken away again. Returns the
    pairs that were added.
    """
    added = []
    for key, attr, fmt in (
        ("sg_status_hiero_tags", "shot_status", STATUS_TAG),
        ("task_template_map", "task_template", TEMPLATE_TAG),
    ):
        pairs = list(sg_properties.get(key) or [])
        known = set(tag for tag, _ in pairs)
        for value in sorted(set(getattr(i, attr) for i in items if getattr(i, attr))):
            tag = fmt % value
            if tag not in known:
                pairs.append((tag, value))
                known.add(tag)
                added.append((tag, value))
        sg_properties[key] = pairs
    return added


def is_in_place(track_item):
    """True when ``track_item`` carries the in-place tag."""
    try:
        return any(tag.name() == IN_PLACE_TAG for tag in track_item.tags())
    except Exception:
        return False


def renumber_conflicts(properties, items, options):
    """
    In place, the files keep their own frame numbers, so the export must number
    the shot the same way. Returns ``[(item, reason)]`` for plates whose first
    frame differs from the custom start frame the run would use. Nothing is
    reported when the preset has no start-frame keys (see START_FRAME_KEYS).
    """
    if not options.in_place:
        return []
    if options.start_frame is not None:
        start = options.start_frame
    elif properties.get("startFrameSource") == "Custom" and "startFrameIndex" in properties:
        start = int(properties["startFrameIndex"])
    else:
        return []  # "Source": shots are numbered like the files
    return [(i, "in place needs the shot to start at the file's first frame %d, "
                "the export would start it at %d" % (i.sequence.first, start))
            for i in items if i.sequence.first != start]


def orphaned_folder_conflicts(sg, project, items):
    """
    Shots deleted in ShotGrid keep their folders registered in the path cache,
    so a new Shot with the same code can never get its folders (Toolkit's
    "already associated with Shot ... (id N)"). Returns ``[(item, reason)]``
    for plates whose shot code belongs to a deleted Shot that still owns
    folders. Never raises: a failed query reports nothing.
    """
    codes = sorted(set(i.shot_code for i in items if i.shot_code))
    if not codes or sg is None or project is None:
        return []
    try:
        deleted = sg.find("Shot", [["project", "is", project], ["code", "in", codes]],
                          ["code"], retired_only=True)
        if not deleted:
            return []
        links = [{"type": "Shot", "id": s["id"]} for s in deleted]
        owned = sg.find("FilesystemLocation", [["entity", "in", links]], ["entity"])
    except Exception:
        return []
    owners = set((row.get("entity") or {}).get("id") for row in owned)
    by_code = {}
    for shot in deleted:
        if shot["id"] in owners:
            by_code.setdefault(shot["code"], []).append(shot["id"])
    return [(i, "deleted Shot %s (id %s) still owns its folders: restore it in "
                "ShotGrid, or unregister its folders (see log)"
             % (i.shot_code, ", ".join(str(n) for n in sorted(by_code[i.shot_code]))),
             sorted(by_code[i.shot_code]))
            for i in items if i.shot_code in by_code]


def outside_storage(paths, roots):
    """The ``paths`` that are under none of the project storage ``roots``
    (symlinks resolved), i.e. plates that would be registered off-project."""
    real_roots = [os.path.realpath(r).rstrip("/") + "/" for r in roots if r]
    if not real_roots:
        return []
    outside = []
    for path in paths:
        folder = os.path.realpath(os.path.dirname(path)).rstrip("/") + "/"
        if not any(folder.startswith(root) for root in real_roots):
            outside.append(path)
    return outside


def _overrides(properties, options):
    """[(dict, key, value)] for the adjustments this run asks for."""
    wanted = []
    if options.handles is not None:
        wanted += [(properties, k, options.handles if v is None else v) for k, v in HANDLES_KEYS]
    if options.start_frame is not None:
        wanted += [(properties, k, options.start_frame if v is None else v)
                   for k, v in START_FRAME_KEYS]
    if options.cut_type is not None:
        wanted.append((properties.setdefault(SG_PROPERTIES, {}), "sg_cut_type", options.cut_type))
    return wanted


# Export tasks the panel's parallel engine does instead of the Hiero export
# (ingest_hiero_renders off): the review MOV transcode and the plate copy.
HEAVY_PRESETS = ("ShotgunTranscodePreset", "ShotgunCopyPlatePreset", "CopyPreset")


def scripts_only_template(template):
    """The export template without the heavy tasks: what is left is the Shot
    updater (inside the processor), the Nuke comp script and anything a
    studio added."""
    return tuple(entry for entry in (template or ())
                 if type(entry[1]).__name__ not in HEAVY_PRESETS)


@contextlib.contextmanager
def scripts_only(properties, log=None):
    """For the block, the preset exports without the heavy tasks; the saved
    preset is unchanged afterwards."""
    template = properties.get("exportTemplate")
    if template is None:
        yield False
        return
    light = scripts_only_template(template)
    properties["exportTemplate"] = light
    if log:
        log("Hiero export: %d of %d task(s) (MOV and plate copy run in parallel in the panel)"
            % (len(light), len(template)))
    try:
        yield True
    finally:
        properties["exportTemplate"] = template


@contextlib.contextmanager
def run_overrides(properties, options, log=None):
    """
    Apply the run-wide adjustments to a processor preset's ``properties`` for
    the duration of the block, then put the old values back so the saved preset
    is unchanged. A key the preset does not have is skipped and logged rather
    than invented.
    """
    saved = []
    for target, key, value in _overrides(properties, options):
        if key not in target:
            if log:
                log("preset has no '%s'; that adjustment was skipped" % key)
            continue
        saved.append((target, key, target[key]))
        target[key] = value
    try:
        yield [key for _, key, _ in saved]
    finally:
        for target, key, value in reversed(saved):
            target[key] = value


def describe(item, options):
    """One line saying what an ingest would do for ``item`` (dry run)."""
    if not item.ok:
        return "skipped: " + item.message
    if item.status == plan.EXISTS:
        what = "match Shot %s" % item.shot_code
    else:
        what = "create Shot %s" % item.shot_code
    if item.status == plan.NEW_SHOT_AND_SEQUENCE:
        what += " + create Sequence %s" % item.sequence_code
    else:
        what += " in %s" % item.sequence_code
    extras = []
    if item.shot_status:
        extras.append("status %s" % item.shot_status)
    if item.task_template:
        extras.append("template %s" % item.task_template)
    if options.handles is not None:
        extras.append("handles %d" % options.handles)
    if options.start_frame is not None:
        extras.append("start %d" % options.start_frame)
    if options.cut_type:
        extras.append("cut type %s" % options.cut_type)
    if options.in_place:
        extras.append("plates used in place (no copy) + MOV")
    return what + ("; " + ", ".join(extras) if extras else "")
