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

try:
    from . import ingest_plan as plan
except ImportError:  # unit tests load the files directly
    import ingest_plan as plan

STATUS_TAG = "SX status: %s"
TEMPLATE_TAG = "SX template: %s"
SG_PROPERTIES = "shotgunShotCreateProperties"

# Hiero ShotProcessor preset keys for the run-wide adjustments. Only keys the
# preset actually has are touched (see run_overrides).
HANDLES_KEYS = (("cutUseHandles", True), ("cutHandles", None))
START_FRAME_KEYS = (("startFrameSource", "Custom"), ("startFrameIndex", None))


class RunOptions(object):
    """Run-wide choices. ``None`` means "leave the preset as it is"."""

    def __init__(self, handles=None, start_frame=None, cut_type=None, dry_run=False):
        self.handles = handles
        self.start_frame = start_frame
        self.cut_type = cut_type
        self.dry_run = dry_run


def tags_for(item):
    """Hiero tag names to put on the item's track item."""
    names = []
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
    return what + ("; " + ", ".join(extras) if extras else "")
