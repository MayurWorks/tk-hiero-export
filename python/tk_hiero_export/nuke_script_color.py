"""Colour management of the Nuke script the Hiero ingest writes per shot.

Hiero's NukeShotExporter copies the *Hiero project's* colour settings into
the script's Root (colorManagement, OCIO_config and the LUT / role knobs),
and the project is usually on Nuke's ``nuke-default`` config. The first
script a comp artist opened was therefore on nuke-default instead of the
studio's ACES config. ``apply(nodes, preset)`` rewrites the Root to the
project's pipeline config (aces_1.2 for storm) and drops what only makes
sense on nuke-default, so Nuke takes the new config's own defaults.

The preset comes from ShotGrid: Shot ``sg_color_pipeline`` > Project
``sg_color_pipeline`` > ``aces_acescg``. KEEP IN SYNC with
COLOR_PIPELINE_PRESETS in tk-nuke-projectsettings (handler.py).
"""

DEFAULT_PIPELINE = "aces_acescg"

PRESETS = {
    "aces_acescg": {"ocio_config": "aces_1.2", "plate_read_colorspace": "ACES - ACEScg"},
    "aces_2065_1": {"ocio_config": "aces_1.2", "plate_read_colorspace": "ACES - ACES2065-1"},
    "rec709_sdr": {"ocio_config": "nuke-default", "plate_read_colorspace": "sRGB"},
}

# Root knobs that name colourspaces / LUTs of the config they were written
# for. Dropped when the config changes: Nuke fills them from the new config.
ROOT_COLOR_KNOBS = (
    "workingSpaceLUT", "monitorLut", "monitorOutLUT", "int8Lut", "int16Lut", "logLut",
    "floatLut", "viewerProcess", "customOCIOConfigPath", "OCIOConfigPath",
)


def preset_for(key):
    """(pipeline key, preset) for a sg_color_pipeline value; unknown or empty
    values give the studio default."""
    key = (key or "").strip()
    if key not in PRESETS:
        key = DEFAULT_PIPELINE
    return key, PRESETS[key]


def lookup_pipeline(sg, project, shot_code=None):
    """The sg_color_pipeline of the Shot (by code) or else of the Project.
    None when ShotGrid has neither (or cannot be asked)."""
    try:
        if shot_code and project:
            shot = sg.find_one("Shot", [["project", "is", project], ["code", "is", shot_code]],
                               ["sg_color_pipeline"])
            if shot and shot.get("sg_color_pipeline"):
                return shot["sg_color_pipeline"]
        if project:
            row = sg.find_one("Project", [["id", "is", project["id"]]], ["sg_color_pipeline"])
            if row and row.get("sg_color_pipeline"):
                return row["sg_color_pipeline"]
    except Exception:
        return None
    return None


def _knobs(node):
    """The knob dict of a hiero.core.nuke node (``knobs()`` returns it; older
    builds only have ``_knobValues``)."""
    try:
        knobs = node.knobs()
        if isinstance(knobs, dict):
            return knobs
    except Exception:
        pass
    knobs = getattr(node, "_knobValues", None)
    return knobs if isinstance(knobs, dict) else None


def _type(node):
    try:
        return node.type()
    except Exception:
        return getattr(node, "_nodeType", None)


def apply(nodes, preset):
    """Rewrite the Root of a Hiero script-writer node list to ``preset``.
    On an ACES config, Reads of float images lose a nuke-default colourspace
    (``linear``) so Nuke does not error on a name the config lacks;
    tk-nuke-projectsettings sets the plate colourspace when the script
    opens. Returns a list of what changed, for the log."""
    done = []
    config = preset["ocio_config"]
    for node in nodes:
        kind = _type(node)
        knobs = _knobs(node)
        if knobs is None:
            continue
        if kind == "Root":
            before = knobs.get("OCIO_config")
            node.setKnob("colorManagement", "OCIO")
            node.setKnob("OCIO_config", config)
            if before != config:
                for name in ROOT_COLOR_KNOBS:
                    knobs.pop(name, None)
            done.append("Root: OCIO %s (was %s)" % (config, before or "unset"))
        elif kind == "Read" and config != "nuke-default":
            space = str(knobs.get("colorspace") or "").strip().strip('"').lower()
            if space in ("linear", "default (linear)", "default", "srgb", "rec709", "cineon"):
                knobs.pop("colorspace", None)
                done.append("Read %s: colorspace %s dropped" % (knobs.get("name", ""), space))
    return done
