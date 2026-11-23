"""The first Nuke script of an ingested shot is on the project's OCIO config
(aces_1.2), not on the Hiero project's nuke-default."""
import os
import sys

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))
if PKG not in sys.path:
    sys.path.insert(0, PKG)

import nuke_script_color as colour  # noqa: E402


class Node(object):
    """hiero.core.nuke.Node's surface: type(), setKnob(), knobs()."""

    def __init__(self, kind, **knobs):
        self._nodeType, self._knobValues = kind, dict(knobs)

    def type(self):
        return self._nodeType

    def setKnob(self, name, value):
        self._knobValues[name] = value

    def knobs(self):
        return self._knobValues


def hiero_root():
    return Node("Root", first_frame=1001, last_frame=1085, fps=24, colorManagement="OCIO",
                OCIO_config="nuke-default", workingSpaceLUT="linear", monitorLut="sRGB",
                int8Lut="sRGB", int16Lut="sRGB", logLut="Cineon", floatLut="linear")


def test_root_goes_to_aces_and_nuke_default_luts_are_dropped():
    root, read = hiero_root(), Node("Read", file="/p/STRM_E3_0214.####.exr", colorspace="linear")
    other = Node("Read", file="/p/x.exr", colorspace="ACES - ACEScg")
    changes = colour.apply([root, read, other], colour.preset_for("aces_acescg")[1])
    knobs = root.knobs()
    assert knobs["colorManagement"] == "OCIO" and knobs["OCIO_config"] == "aces_1.2"
    assert not set(colour.ROOT_COLOR_KNOBS) & set(knobs)
    assert (knobs["first_frame"], knobs["last_frame"], knobs["fps"]) == (1001, 1085, 24)   # untouched
    assert "colorspace" not in read.knobs() and other.knobs()["colorspace"] == "ACES - ACEScg"
    assert changes[0] == "Root: OCIO aces_1.2 (was nuke-default)"


def test_root_already_on_the_config_keeps_its_luts():
    root = Node("Root", colorManagement="OCIO", OCIO_config="aces_1.2", monitorLut="ACES/Rec.709")
    colour.apply([root], colour.preset_for("aces_acescg")[1])
    assert root.knobs()["monitorLut"] == "ACES/Rec.709"


def test_a_rec709_project_stays_on_nuke_default():
    root, read = hiero_root(), Node("Read", file="/p/a.exr", colorspace="linear")
    colour.apply([root, read], colour.preset_for("rec709_sdr")[1])
    assert root.knobs()["OCIO_config"] == "nuke-default" and root.knobs()["floatLut"] == "linear"
    assert read.knobs()["colorspace"] == "linear"


def test_unknown_or_empty_pipeline_is_aces_1_2():
    for value in (None, "", "something_new"):
        key, preset = colour.preset_for(value)
        assert key == "aces_acescg" and preset["ocio_config"] == "aces_1.2"


def test_presets_match_tk_nuke_projectsettings():
    handler = os.path.join(os.path.dirname(__file__), "..", "..", "tk-nuke-projectsettings", "python",
                           "tk_nuke_projectsettings", "handler.py")
    if not os.path.isfile(handler):
        return
    text = open(handler).read()
    for key, preset in colour.PRESETS.items():
        block = text.split('"%s": {' % key, 1)[1].split("}", 1)[0]
        assert '"ocio_config": "%s"' % preset["ocio_config"] in block, key
        assert '"plate_read_colorspace": "%s"' % preset["plate_read_colorspace"] in block, key


class SG(object):
    def __init__(self, shot=None, project=None, fail=False):
        self.shot, self.project, self.fail = shot, project, fail

    def find_one(self, entity, filters, fields):
        if self.fail:
            raise IOError("proxy")
        return {"sg_color_pipeline": self.shot if entity == "Shot" else self.project}


def test_shot_value_wins_then_project_then_none():
    project = {"type": "Project", "id": 93}
    assert colour.lookup_pipeline(SG("aces_2065_1", "aces_acescg"), project, "S") == "aces_2065_1"
    assert colour.lookup_pipeline(SG(None, "rec709_sdr"), project, "S") == "rec709_sdr"
    assert colour.lookup_pipeline(SG(None, None), project, "S") is None
    assert colour.lookup_pipeline(SG(fail=True), project, "S") is None


def test_hiero_nodes_without_knobs_method():
    class Old(object):
        def __init__(self):
            self._nodeType, self._knobValues = "Root", {"OCIO_config": "nuke-default", "floatLut": "linear"}

        def setKnob(self, k, v):
            self._knobValues[k] = v

    node = Old()
    colour.apply([node], colour.PRESETS["aces_acescg"])
    assert node._knobValues == {"OCIO_config": "aces_1.2", "colorManagement": "OCIO"}


def test_the_shot_exporter_sets_the_colour_before_writing():
    src = open(os.path.join(PKG, "sg_nuke_shot_export.py")).read()
    body = src.split("def _beforeNukeScriptWrite(self, script):", 1)[1]
    assert body.index("_beforeNukeScriptWrite(self, script)") < body.index("self._set_script_colour(script)")
