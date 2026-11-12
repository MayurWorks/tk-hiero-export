"""render_review.py against a fake Nuke: the graph (slate as frame 1, plate
with burn-ins, explicit inputs), knob fallbacks, the render range, the upload,
the self-test and the studio-template path."""
import importlib.util
import os
import re

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))

ENUMS = {
    ("Root", "colorManagement"): ["Nuke", "OCIO"],
    ("Root", "OCIO_config"): ["nuke-default", "aces_1.2", "custom"],
    ("Read", "before"): ["hold", "loop", "bounce", "black"],
    ("Read", "after"): ["hold", "loop", "bounce", "black"],
    ("Read", "on_error"): ["error", "black", "checkerboard", "nearest frame"],
    ("Read", "colorspace"): ["default", "ACES - ACES2065-1", "ACES - ACEScg", "Output - Rec.709"],
    ("Write", "colorspace"): ["default", "ACES - ACEScg", "Output - Rec.709", "Output - sRGB"],
    ("Write", "file_type"): ["", "exr", "jpeg", "mov"],
    ("Write", "mov64_codec"): ["appr\tApple ProRes 4444", "apcn\tApple ProRes 422",
                               "h264\tH.264", "mjpa\tMotion JPEG A"],
    ("Reformat", "resize"): ["none", "width", "height", "fit", "fill", "distort"],
    ("Text2", "xjustify"): ["left", "center", "right", "justify"],
    ("Text2", "yjustify"): ["top", "center", "bottom", "baseline"],
}
KNOBS = {
    "Root": ["colorManagement", "OCIO_config", "format", "fps", "first_frame", "last_frame"],
    "Read": ["file", "format", "first", "last", "origfirst", "origlast", "before", "after",
             "on_error", "colorspace"],
    "Reformat": ["format", "resize", "black_outside"],
    "Text2": ["message", "box", "xjustify", "yjustify", "global_font_scale", "color"],
    "Rectangle": ["area", "color"],
    "Constant": ["format", "color"],
    "FrameHold": ["firstFrame"],
    "Transform": ["translate"],
    "Merge2": [],
    "Switch": ["which"],
    "ColorBars": [],
    "Write": ["file", "file_type", "colorspace", "mov64_codec", "mov64_fps", "create_directories",
              "first", "last", "use_limit", "_jpeg_quality"],
}


class Knob(object):
    def __init__(self, node, name):
        self.node, self.name, self._value, self.expression = node, name, None, None

    def values(self):
        return ENUMS[(self.node.cls, self.name)]

    def setValue(self, value):
        allowed = ENUMS.get((self.node.cls, self.name))
        if allowed is not None:
            names = [v.split("\t")[0] for v in allowed]
            if isinstance(value, int):
                value = names[value]
            elif value in allowed:
                value = value.split("\t")[0]
            if value not in names:
                raise ValueError("Bad value for %s: %s" % (self.name, value))
        self._value = value

    def value(self):
        return self._value

    def setExpression(self, text):
        self.expression = text


class Node(object):
    def __init__(self, nuke, cls):
        if cls not in KNOBS:
            raise RuntimeError("unknown node class %s" % cls)
        self.cls, self.inputs, self._name = cls, {}, "%s%d" % (cls, len(nuke.all) + 1)
        self._knobs = dict((k, Knob(self, k)) for k in KNOBS[cls])
        nuke.all.append(self)

    def knobs(self):
        return self._knobs

    def __getitem__(self, name):
        return self._knobs[name]

    def setInput(self, index, node):
        self.inputs[index] = node

    def setName(self, name):
        self._name = name

    def name(self):
        return self._name


class FakeNuke(object):
    def __init__(self, fail_execute=False):
        self.all, self.executed, self.formats, self.saved = [], [], [], []
        self.fail_execute = fail_execute
        self._root = Node(self, "Root")
        self._root.setName("root")
        nuke = self

        class Nodes(object):
            def __getattr__(self, cls):
                return lambda: Node(nuke, cls)

        self.nodes = Nodes()

    def root(self):
        return self._root

    def addFormat(self, text):
        self.formats.append(text)

    def toNode(self, name):
        return next((n for n in self.all if n.name() == name), None)

    def scriptSaveAs(self, path, overwrite=0):
        self.saved.append(path)

    def scriptReadFile(self, path):
        text = open(path).read()
        if "name ReviewWrite" in text:
            write = Node(self, "Write")
            write.setName("ReviewWrite")
            write["file"].setValue(re.search(r'file "([^"]*)"', text).group(1))
        self.read_text = text

    def execute(self, node, first, last, incr=1):
        if self.fail_execute:
            raise RuntimeError("Write1: Can't open codec")
        self.executed.append((node.name(), first, last))
        path = node["file"].value()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"movie" if path.endswith(".mov") else b"jpg")


@pytest.fixture
def rr():
    spec = importlib.util.spec_from_file_location("render_review_t", os.path.join(PKG, "render_review.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _job(tmp_path, **extra):
    job = {"shot": "STRM_E6_1450", "version_id": 11, "shot_id": 5,
           "plate": "/plates/STRM_E6_1450.####.exr", "first": 1001, "last": 1085,
           "cut_in": 1009, "cut_out": 1077, "fps": 24, "width": 4448, "height": 3096,
           "pixel_aspect": 2.0,
           "mov": str(tmp_path / "ref" / "STRM_E6_1450_reference_p001.mov"),
           "thumbnail": str(tmp_path / "ref" / "STRM_E6_1450_reference_p001_thumb.jpg"),
           "ocio_config": "aces_1.2", "read_colorspace": "ACES - ACEScg",
           "write_colorspace": "Output - Rec.709", "burnins": True, "state": "queued",
           "slate": {"SHOW": "storm", "EPISODE": "106", "SHOT": "STRM_E6_1450",
                     "VERSION": "STR_scEP_6_STRM_E6_1450_reference_p001",
                     "SUBMITTING_FOR": "WIP", "SCOPE": "Remove [rig] & $wire",
                     "VENDOR": "OpenSlate", "LENS_INFO": "35mm"}}
    job.update(extra)
    path = tmp_path / "ref" / "STRM_E6_1450_reference_p001.job.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    import json
    path.write_text(json.dumps(job))
    return str(path), job


def test_graph_slate_first_frame_then_plate(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _job(tmp_path)
    mov, thumb, warnings = rr.render(nuke, job)
    assert os.path.isfile(mov) and thumb and os.path.isfile(thumb)
    assert nuke.executed[0] == ("ReviewWrite", 1000, 1085)  # slate frame + plate
    assert nuke.executed[1] == ("ThumbWrite", 1043, 1043)
    switch = nuke.toNode("SlateSwitch")
    assert switch["which"].expression == "frame < 1001"
    assert switch.inputs[0].name() == "BurnFrame"              # 0: plate with burn-ins
    slate_end = switch.inputs[1]
    assert slate_end.cls == "Rectangle" and slate_end.name() == "SlateGrey10"
    merge = nuke.toNode("SlateThumbOver")
    assert merge.inputs[1].name() == "SlateThumbPos"           # A: the frame of the shot
    assert nuke.toNode("SlateHold")["firstFrame"].value() == 1043
    write = nuke.toNode("ReviewWrite")
    assert write.inputs[0] is switch
    assert write["file_type"].value() == "mov" and write["mov64_codec"].value() == "h264"
    assert write["colorspace"].value() == "Output - Rec.709"
    assert nuke.toNode("PlateRead")["file"].value() == "/plates/STRM_E6_1450.%04d.exr"
    assert nuke.toNode("PlateRead")["colorspace"].value() == "ACES - ACEScg"
    assert nuke.toNode("PlateRead")["before"].value() == "black"
    assert nuke.toNode("PlateRead")["format"].value() == "SX_PLATE"
    assert "4448 3096 2.0 SX_PLATE" in nuke.formats
    assert nuke.root()["OCIO_config"].value() == "aces_1.2"
    assert nuke.root()["first_frame"].value() == 1000
    assert nuke.saved == [os.path.splitext(mov)[0] + ".nk"]
    assert not warnings, warnings


def test_slate_text_is_escaped_and_shows_sheet_columns(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _job(tmp_path)
    rr.render(nuke, job)
    texts = dict((n.name(), n["message"].value()) for n in nuke.all if n.cls == "Text2")
    assert texts["SlateScope"] == "Remove \\[rig\\] & \\$wire"
    assert texts["SlateTitle"] == "storm" and texts["SlateSubmit"] == "WIP"
    values = [texts["SlateValue%d" % i] for i in range(len(rr.SLATE_ROWS))]
    assert "106" in values and "OpenSlate" in values
    assert "Lens Info: 35mm" in texts["SlateNotes"]
    assert texts["BurnFrame"].startswith("[frame]")          # TCL left live on purpose
    assert nuke.toNode("SlateText") is None
    sizes = [n["global_font_scale"].value() for n in nuke.all if n.cls == "Text2"]
    assert all(0.1 < s < 0.7 for s in sizes)                  # no font_size knob: scaled


def test_codec_falls_back_to_prores_and_colour_to_next_candidate(rr, tmp_path, monkeypatch):
    monkeypatch.setitem(ENUMS, ("Write", "mov64_codec"), ["appr\tApple ProRes 4444", "apcn\tApple ProRes 422"])
    monkeypatch.setitem(ENUMS, ("Write", "colorspace"), ["default", "rec709", "sRGB"])
    nuke = FakeNuke()
    path, job = _job(tmp_path, write_colorspace="Output - Rec.709")
    rr.render(nuke, job)
    write = nuke.toNode("ReviewWrite")
    assert write["mov64_codec"].value() == "apcn"
    assert write["colorspace"].value() == "rec709"


def test_main_renders_uploads_and_marks_done(rr, tmp_path, monkeypatch):
    calls = []

    class SG(object):
        def upload(self, *a):
            calls.append(("upload",) + a)

        def update(self, *a):
            calls.append(("update",) + a)

        def upload_thumbnail(self, *a):
            calls.append(("thumb",) + a)

        def find_one(self, *a):
            return {"image": None}

    monkeypatch.setattr(rr, "connect", lambda job, sg_env=None: SG())
    path, job = _job(tmp_path)
    assert rr.main([path], nuke=FakeNuke()) == 0
    assert calls[0][:3] == ("upload", "Version", 11) and calls[0][4] == "sg_uploaded_movie"
    assert ("thumb", "Version", 11, job["thumbnail"]) in calls
    assert ("thumb", "Shot", 5, job["thumbnail"]) in calls
    assert rr.read_job(path)["state"] == "done"


def test_main_records_a_render_failure(rr, tmp_path):
    path, job = _job(tmp_path)
    assert rr.main([path], nuke=FakeNuke(fail_execute=True)) == 1
    state = rr.read_job(path)
    assert state["state"] == "failed" and "Can't open codec" in state["error"]


def test_upload_failure_is_reported(rr, tmp_path, monkeypatch):
    def connect(job, sg_env=None):
        raise RuntimeError("no ShotGrid login (SX_SG_USER not set and no --sg-env file)")

    monkeypatch.setattr(rr, "connect", connect)
    path, job = _job(tmp_path)
    assert rr.main([path], nuke=FakeNuke()) == 1
    assert "no ShotGrid login" in rr.read_job(path)["error"]


def test_selftest_renders_colour_bars_without_shotgrid(rr, tmp_path, capsys):
    nuke = FakeNuke()
    assert rr.main(["--selftest", str(tmp_path)], nuke=nuke) == 0
    assert "SELFTEST OK" in capsys.readouterr().out
    assert nuke.toNode("PlateRead").cls == "ColorBars"


def test_studio_template_tokens(rr, tmp_path):
    template = tmp_path / "netflix_slate.nk"
    template.write_text('Text2 {\n message "__SHOW__ | __EPISODE__ | __SCOPE__ | __NOPE__"\n}\n'
                        'Write {\n file "__MOV__"\n first __SLATE_FRAME__\n name ReviewWrite\n}\n')
    nuke = FakeNuke()
    path, job = _job(tmp_path, template_nk=str(template))
    mov, thumb, warnings = rr.render(nuke, job)
    assert 'storm | 106 | Remove \\[rig\\] & \\$wire | "' in nuke.read_text
    assert "first 1000" in nuke.read_text and nuke.executed[0] == ("ReviewWrite", 1000, 1085)
    assert os.path.isfile(mov)


def test_env_file_login(rr, tmp_path):
    env = tmp_path / "sg.env"
    env.write_text("SHOTGRID_URL=https://x\nSCRIPT_NAME=review\nSHOTGRID_API_KEY='k'\n")
    assert rr.read_env_file(str(env))["SHOTGRID_API_KEY"] == "k"
    with pytest.raises(RuntimeError):
        rr.connect({}, environ={})
