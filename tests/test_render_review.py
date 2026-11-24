"""render_review.py against a fake Nuke: the graph (the studio's Netflix slate
group pasted from resources/review/netflix_slate.nk on the frame before the
plate, the studio burn-ins, ProRes 4444 writes in HD and 4K), knob fallbacks,
the render range, the upload, the self-test and the studio-template path."""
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
    ("Write", "mov64_codec"): ["appr\tApple ProRes", "h264\tH.264", "mjpa\tMotion JPEG A"],
    ("Write", "mov_prores_codec_profile"): ["ProRes 4:4:4:4 XQ 12-bit", "ProRes 4:4:4:4 12-bit",
                                            "ProRes 4:2:2 HQ 10-bit", "ProRes 4:2:2 10-bit"],
    ("Reformat", "resize"): ["none", "width", "height", "fit", "fill", "distort"],
    ("Reformat", "type"): ["to format", "to box", "scale"],
    ("Group", "slate_type"): ["Shot", "Asset"],
    ("Text2", "xjustify"): ["left", "center", "right", "justify"],
    ("Text2", "yjustify"): ["top", "center", "bottom", "baseline"],
}
KNOBS = {
    "Root": ["colorManagement", "OCIO_config", "format", "fps", "first_frame", "last_frame"],
    "Read": ["file", "format", "first", "last", "origfirst", "origlast", "before", "after",
             "on_error", "colorspace"],
    "Reformat": ["format", "resize", "black_outside", "type", "box_width", "box_height",
                 "box_fixed", "pbb"],
    "Text2": ["message", "box", "xjustify", "yjustify", "global_font_scale", "color", "font"],
    "Rectangle": ["area", "color"],
    "Constant": ["format", "color"],
    "FrameHold": ["firstFrame"],
    "Transform": ["translate"],
    "Merge2": [],
    "Switch": ["which"],
    "ColorBars": [],
    "Write": ["file", "file_type", "colorspace", "mov64_codec", "mov64_fps", "create_directories",
              "first", "last", "use_limit", "_jpeg_quality", "mov64_format",
              "mov_prores_codec_profile", "mov_h264_codec_profile", "mov64_quality"],
    "Group": [],  # knobs come from the pasted .nk
}


class Knob(object):
    def __init__(self, node, name):
        self.node, self.name, self._value, self.expression = node, name, None, None

    def values(self):
        return ENUMS[(self.node.cls, self.name)]

    def setValue(self, value, *more):
        if self.name == "font" and self.node.cls == "Text2":  # FreeType knob: (family, style)
            self._value = (value,) + more
            return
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

    def clearAnimated(self):
        self.expression = None


class Node(object):
    def __init__(self, nuke, cls, knobs=None):
        if cls not in KNOBS:
            raise RuntimeError("unknown node class %s" % cls)
        self.cls, self.inputs, self._name = cls, {}, "%s%d" % (cls, len(nuke.all) + 1)
        self._knobs = dict((k, Knob(self, k)) for k in list(KNOBS[cls]) + list(knobs or ()))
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
    def __init__(self, fail_execute=False, fail_paste=False):
        self.all, self.executed, self.formats, self.saved = [], [], [], []
        self.pasted, self.multiple = [], []
        self.fail_execute, self.fail_paste = fail_execute, fail_paste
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

    def selectedNodes(self):
        return []

    def nodePaste(self, path):
        """Like Nuke: the group from the .nk, with the knobs its header adds
        (and the values it sets, expressions as expressions)."""
        if self.fail_paste:
            raise RuntimeError("paste failed")
        text = open(path).read()
        header = text[text.index("Group {"):]
        header = header[:header.index("\n}\n")]
        names = re.findall(r"addUserKnob \{\d+ (\w+)", header)
        group = Node(self, "Group", names)
        group.setName(re.search(r"^ name (\S+)$", header, re.M).group(1))
        for name, value in re.findall(r"^ (f_\w+|active_frame|thumbnail_frame) (.+)$", header, re.M):
            if value.startswith("{{"):
                group[name].expression = value
            else:
                group[name]._value = value.strip('"')
        self.pasted.append(path)

    def executeMultiple(self, nodes, ranges):
        self.multiple.append([n.name() for n in nodes])
        for node in nodes:
            for first, last, incr in ranges:
                self.execute(node, first, last, incr)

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
def rr(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("render_review_t", os.path.join(PKG, "render_review.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    for name in ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"):
        (fonts / name).write_bytes(b"ttf")
    monkeypatch.setattr(module, "FONTS", (str(fonts / "LiberationSans-Regular.ttf"),))
    monkeypatch.setattr(module, "FONTS_BOLD", (str(fonts / "LiberationSans-Bold.ttf"),))
    monkeypatch.setattr(module, "DEFAULT_LOGO", str(tmp_path / "no_logo_here.png"))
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


def test_graph_netflix_slate_after_burnins_prores_hd(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _job(tmp_path)
    mov, thumb, warnings = rr.render(nuke, job)
    assert not warnings, warnings
    assert os.path.isfile(mov) and thumb and os.path.isfile(thumb)
    assert nuke.pasted == [rr.SLATE_NK]
    assert nuke.executed[0] == ("ReviewWrite", 1000, 1085)  # slate frame + plate
    assert nuke.executed[1] == ("ThumbWrite", 1043, 1043)
    slate = nuke.toNode("SX_NETFLIX_SLATE")
    assert slate.inputs[0].name() == "BurnFrame"              # the burnt-in plate goes in
    write = nuke.toNode("ReviewWrite")
    assert write.inputs[0] is slate and len(nuke.multiple) == 0
    assert write["file_type"].value() == "mov" and write["mov64_codec"].value() == "appr"
    assert write["mov_prores_codec_profile"].value() == "ProRes 4:4:4:4 12-bit"
    assert write["mov64_format"].value() == "mov (QuickTime / MOV)"
    assert write["colorspace"].value() == "Output - Rec.709"
    work = nuke.toNode("ToWork")
    assert work["format"].value() == "SX_HD" and work["resize"].value() == "fit"
    assert work["black_outside"].value() is True
    assert nuke.toNode("PlateRead")["file"].value() == "/plates/STRM_E6_1450.%04d.exr"
    assert nuke.toNode("PlateRead")["colorspace"].value() == "ACES - ACEScg"
    assert nuke.toNode("PlateRead")["before"].value() == "black"
    assert nuke.root()["format"].value() == "SX_HD"
    assert nuke.root()["first_frame"].value() == 1000
    assert nuke.saved == [os.path.splitext(mov)[0] + ".nk"]
    assert nuke.toNode("SlateSwitch") is None                 # the group switches itself


def test_slate_fields_are_filled_and_expressions_replaced(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _job(tmp_path)
    rr.render(nuke, job)
    g = nuke.toNode("SX_NETFLIX_SLATE")
    value = lambda k: g[k].value()
    assert value("f_version_name") == "STR_scEP_6_STRM_E6_1450_reference_p001"
    assert value("f_shot_name") == "STRM_E6_1450" and value("f_show") == "storm"
    assert value("f_submitting_for") == "WIP" and value("f_episode") == "106"
    assert value("f_vendor") == "OpenSlate" and value("f_media_color") == "Rec709"
    assert value("f_vfx_scope_of_work") == "Remove (rig) & wire"   # TCL-safe
    assert (value("f_frames_first"), value("f_frames_last"), value("f_frames_duration")) == (1000, 1085, 85)
    assert g["f_frames_first"].expression is None                 # the template's expression cleared
    assert (value("active_frame"), value("thumbnail_frame")) == (1000, 1043)
    assert (value("f_opt1_key"), value("f_opt1_value")) == ("Lens Info", "35mm")
    assert value("slate_type") == "Shot" and value("enable_logo") is False
    assert value("font").endswith("LiberationSans-Regular.ttf")
    assert value("font_bold").endswith("LiberationSans-Bold.ttf")


def test_burnins_follow_the_studio_layout(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _job(tmp_path, slate=dict(_job(tmp_path)[1]["slate"], NOTES="first pass [wip]"))
    rr.render(nuke, job)
    texts = dict((n.name(), n) for n in nuke.all if n.cls == "Text2")
    assert texts["BurnVendor"]["message"].value() == "OpenSlate"
    assert texts["BurnVersion"]["message"].value() == "STR_scEP_6_STRM_E6_1450_reference_p001"
    assert re.match(r"\d{4}/\d\d/\d\d$", texts["BurnDate"]["message"].value())
    assert texts["BurnNote"]["message"].value() == "first pass \\[wip\\]"
    assert texts["BurnTimecode"]["message"].value() == "[timecode]"   # TCL left live
    assert texts["BurnFrame"]["message"].value() == "[frame]"
    assert texts["BurnVersion"]["xjustify"].value() == "center"
    assert texts["BurnFrame"]["xjustify"].value() == "right"
    assert texts["BurnVendor"]["font"].value() == ("Open Sans", "Regular")
    top = texts["BurnVendor"]["box"].value()
    assert top[1] > 1000 and top[3] <= 1080                        # along the top of HD
    assert texts["BurnFrame"]["box"].value()[3] <= 30               # along the bottom
    assert abs(texts["BurnVendor"]["global_font_scale"].value() - 0.19) < 1e-6  # 38 px at UHD


def test_4k_and_hd_movs_in_one_pass(rr, tmp_path):
    nuke = FakeNuke()
    mov4k = str(tmp_path / "mov" / "4K" / "STRM_E6_1450.mov")
    path, job = _job(tmp_path, formats=["HD", "4K"], mov_4k=mov4k)
    rr.render(nuke, job)
    assert nuke.multiple == [["ReviewWrite", "ReviewWrite4K"]]
    assert os.path.isfile(mov4k) and os.path.isfile(job["mov"])
    assert nuke.root()["format"].value() == "SX_UHD"
    hd = nuke.toNode("ReviewWrite").inputs[0]
    assert hd.name() == "ToHDMov" and hd["format"].value() == "SX_HD"
    assert hd.inputs[0] is nuke.toNode("SX_NETFLIX_SLATE")
    assert nuke.toNode("ReviewWrite4K").inputs[0] is nuke.toNode("SX_NETFLIX_SLATE")
    burn = nuke.toNode("BurnVendor")
    assert abs(burn["global_font_scale"].value() - 0.38) < 1e-6    # the studio script's size


def test_logo_on_the_burnins_and_the_slate(rr, tmp_path):
    logo = tmp_path / "OS_3d_00000.png"
    logo.write_bytes(b"png")
    nuke = FakeNuke()
    path, job = _job(tmp_path, vendor_logo=str(logo))
    rr.render(nuke, job)
    assert nuke.toNode("BurnLogoRead")["file"].value() == str(logo)
    over = nuke.toNode("BurnLogoOver")
    assert over.inputs[1].name() == "BurnLogoPos" and nuke.toNode("BurnVendor").inputs[0] is over
    g = nuke.toNode("SX_NETFLIX_SLATE")
    assert g["enable_logo"].value() is True and g["file"].value() == str(logo)


def test_builtin_slate_when_the_group_cannot_be_loaded(rr, tmp_path):
    nuke = FakeNuke(fail_paste=True)
    path, job = _job(tmp_path)
    mov, thumb, warnings = rr.render(nuke, job)
    assert os.path.isfile(mov)
    switch = nuke.toNode("SlateSwitch")
    assert switch["which"].expression == "frame < 1001"
    assert switch.inputs[0].name() == "BurnFrame" and switch.inputs[1].name() == "SlateGrey10"
    assert any("built-in slate used" in w for w in warnings)
    nuke = FakeNuke()
    path, job = _job(tmp_path, slate_nk=str(tmp_path / "missing.nk"))
    warnings = rr.render(nuke, job)[2]
    assert nuke.toNode("SlateSwitch") is not None and any("not found" in w for w in warnings)


def test_codec_choice_and_fallbacks(rr, tmp_path, monkeypatch):
    nuke = FakeNuke()
    path, job = _job(tmp_path, codec="h264")
    rr.render(nuke, job)
    assert nuke.toNode("ReviewWrite")["mov64_codec"].value() == "h264"
    monkeypatch.setitem(ENUMS, ("Write", "mov64_codec"), ["h264\tH.264", "mjpa\tMotion JPEG A"])
    monkeypatch.setitem(ENUMS, ("Write", "colorspace"), ["default", "rec709", "sRGB"])
    nuke = FakeNuke()
    path, job = _job(tmp_path, write_colorspace="Output - Rec.709")
    warnings = rr.render(nuke, job)[2]
    write = nuke.toNode("ReviewWrite")
    assert write["mov64_codec"].value() == "h264" and write["colorspace"].value() == "rec709"
    assert any("prores4444 not available, h264 used" in w for w in warnings)


def test_netflix_fields_from_the_sheet(rr):
    job = {"first": 1001, "last": 1110, "cut_in": 1009, "cut_out": 1102, "shot": "STRM_E3_0214",
           "version_code": "STRM_E3_0214", "project": "storm", "sequence": "EP_3",
           "slate": {"SHOT": "STRM_E3_0214", "VERSION": "STRM_E3_0214", "SHOT_TYPES": "2d comp",
                     "SHOT_DESCRIPTION": "Hero walks in", "NOTES": "plate as shot", "SCENE": "12",
                     "CUT": "1009 - 1102", "HANDLES": "8", "RESOLUTION": "4448x3096", "FPS": "24",
                     "LENS": "35mm", "CAMERA": "A", "ROLL": "A003", "TAKE": "4",
                     "SCOPE": "{remove} [rig]\\ $", "EPISODE": "3"}}
    f = rr.netflix_fields(job)
    assert f["f_shot_types"] == "2d comp" and f["f_shot_description"] == "Hero walks in"
    assert f["f_submission_note"] == "plate as shot" and f["f_scene"] == "12"
    assert f["f_show"] == "storm" and f["f_vendor"] == "Open Slate" and f["f_episode"] == "3"
    assert f["f_sequence_name"] == "EP_3" and f["f_vfx_scope_of_work"] == "(remove) (rig)/"
    assert (f["f_frames_first"], f["f_frames_last"], f["f_frames_duration"]) == (1000, 1110, 110)
    opts = [(f["f_opt%d_key" % n], f["f_opt%d_value" % n]) for n in range(1, 7)]
    assert opts[:3] == [("Cut In/Out", "1009 - 1102"), ("Handles", "8"), ("Plate", "4448x3096 @ 24 fps")]
    assert opts[3:] == [("Camera", "A"), ("Lens", "35mm"), ("Roll", "A003")]   # six at most


def test_the_slate_resource_is_the_studio_group(rr):
    text = open(rr.SLATE_NK).read()
    header = text[text.index("Group {"):text.index("\n}\n")]
    knobs = set(re.findall(r"addUserKnob \{\d+ (\w+)", header))
    wanted = set(rr.netflix_fields({"first": 1001, "last": 1002, "cut_in": 1001, "cut_out": 1002}))
    assert wanted | {"slate_type", "font", "font_bold", "enable_logo", "file"} <= knobs
    assert " name SX_NETFLIX_SLATE\n" in header and "\n onCreate " not in header
    assert text.count("{") == text.count("}")
    assert text.count("end_group") == len(re.findall(r"^\s*Group \{\s*$", text, re.M)) == 22
    assert set(re.findall(r"push \$(N[0-9a-f]+)", text)) <= set(re.findall(r"set (N[0-9a-f]+) \[stack", text))
    assert "Netflix VFX Template Slate" in header and "v0.0.6" in header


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
    out = capsys.readouterr().out
    assert "SELFTEST OK" in out and "bytes, netflix slate)" in out
    assert nuke.toNode("PlateRead").cls == "ColorBars"
    assert nuke.toNode("SX_NETFLIX_SLATE")["f_shot_types"].value() == "2D comp"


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


# ---- upload a small H.264 proxy, keep the ProRes master ------------------------------------
def _proxy_job(tmp_path, **extra):
    proxy = str(tmp_path / "ref" / "STRM_E6_1450_reference_p001_h264.mov")
    return _job(tmp_path, proxy_mov=proxy, proxy_codec="h264", upload_proxy="h264", **extra)


def test_proxy_is_written_in_the_same_pass_with_its_own_codec(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _proxy_job(tmp_path)
    rr.render(nuke, job)
    master, proxy = nuke.toNode("ReviewWrite"), nuke.toNode("ReviewWriteProxy")
    assert master["mov64_codec"].value() == "appr" and proxy["mov64_codec"].value() == "h264"
    assert proxy.inputs[0] is nuke.toNode("SX_NETFLIX_SLATE")      # same slate and burn-ins
    assert proxy["file"].value() == job["proxy_mov"] and os.path.isfile(job["proxy_mov"])
    assert nuke.multiple == [["ReviewWrite", "ReviewWriteProxy"]]
    nuke = FakeNuke()                                               # 4K: the proxy is HD
    path, job = _proxy_job(tmp_path, formats=["HD", "4K"], mov_4k=str(tmp_path / "4K" / "x.mov"))
    rr.render(nuke, job)
    assert nuke.toNode("ReviewWriteProxy").inputs[0].name() == "ToHDMov"
    assert nuke.multiple == [["ReviewWrite", "ReviewWrite4K", "ReviewWriteProxy"]]


def test_no_proxy_write_without_a_proxy_and_stale_proxy_is_removed(rr, tmp_path):
    nuke = FakeNuke()
    path, job = _job(tmp_path)
    rr.render(nuke, job)
    assert nuke.toNode("ReviewWriteProxy") is None
    path, job = _proxy_job(tmp_path)
    os.makedirs(os.path.dirname(job["proxy_mov"]), exist_ok=True)
    open(job["proxy_mov"], "wb").write(b"old")
    nuke = FakeNuke(fail_execute=True)
    with pytest.raises(Exception):
        rr.render(nuke, job)
    assert not os.path.exists(job["proxy_mov"])                    # an old proxy is never uploaded for a new render


class _SG(object):
    def __init__(self, fail=0):
        self.calls, self.fail = [], fail

    def upload(self, *a):
        if self.fail:
            self.fail -= 1
            raise IOError("connection reset")
        self.calls.append(("upload",) + a)

    def update(self, *a):
        self.calls.append(("update",) + a)

    def upload_thumbnail(self, *a):
        pass

    def find_one(self, *a):
        return {"image": True}


def test_the_proxy_is_uploaded_and_the_master_is_the_path_to_movie(rr, tmp_path, monkeypatch):
    sg = _SG()
    monkeypatch.setattr(rr, "connect", lambda job, sg_env=None: sg)
    path, job = _proxy_job(tmp_path)
    assert rr.main([path], nuke=FakeNuke()) == 0
    assert sg.calls[0] == ("upload", "Version", 11, job["proxy_mov"], "sg_uploaded_movie")
    assert ("update", "Version", 11, {"sg_path_to_movie": job["mov"]}) in sg.calls
    done = rr.read_job(path)
    assert done["state"] == "done" and done["timing"]["uploaded"] == os.path.basename(job["proxy_mov"])
    assert set(done["timing"]) >= {"render_seconds", "upload_seconds", "upload_mb"}


def test_without_a_proxy_or_when_it_is_missing_the_master_is_uploaded(rr, tmp_path, monkeypatch):
    sg = _SG()
    monkeypatch.setattr(rr, "connect", lambda job, sg_env=None: sg)
    path, job = _job(tmp_path)
    assert rr.main([path], nuke=FakeNuke()) == 0
    assert sg.calls[0][3] == job["mov"]
    sg.calls[:] = []
    path, job = _proxy_job(tmp_path)
    monkeypatch.setattr(rr.os.path, "isfile", lambda p: not p.endswith("_h264.mov") and os.path.exists(p))
    mov = job["mov"]
    os.makedirs(os.path.dirname(mov), exist_ok=True)
    open(mov, "wb").write(b"x")
    rr.upload(sg, job, mov, None)
    assert sg.calls[0][3] == mov


def test_a_dropped_upload_is_retried_then_reported(rr, tmp_path, monkeypatch):
    waits = []
    f = tmp_path / "a.mov"
    f.write_bytes(b"x" * 2048)
    job = {"shot": "S", "version_id": 1}
    sg = _SG(fail=2)
    seconds, mb = rr.upload_file(sg, job, str(f), sleep=waits.append)
    assert len(sg.calls) == 1 and waits == [5, 10] and mb > 0
    sg = _SG(fail=3)
    with pytest.raises(IOError):
        rr.upload_file(sg, job, str(f), sleep=waits.append)
    assert sg.calls == []


def test_make_job_decides_the_proxy(tmp_path):
    import sys
    sys.path.insert(0, PKG)
    import review_job
    base = dict(version_id=1, shot_id=2, shot="S", version_code="S", plate="/p/S.####.exr", first=1001,
                last=1010, cut_in=1001, cut_out=1010, mov=str(tmp_path / "mov" / "HD" / "S.mov"))
    job = review_job.make_job(**base)                                         # default: H.264 proxy
    assert job["proxy_mov"] == str(tmp_path / "mov" / "HD" / "S_h264.mov") and job["proxy_codec"] == "h264"
    for off in ("none", "OFF", "false"):
        assert review_job.make_job(upload_proxy=off, **base)["proxy_mov"] is None
    assert review_job.make_job(codec="h264", **base)["proxy_mov"] is None     # master is already small
    assert review_job.make_job(template_nk="/x.nk", **base)["proxy_mov"] is None


def test_upload_proxy_setting_reaches_the_job_settings():
    import sys
    sys.path.insert(0, PKG)
    import ingest_service
    assert ingest_service.review_settings({"review_upload_proxy": "none"}.get)["upload_proxy"] == "none"
    assert ingest_service.review_settings({}.get)["upload_proxy"] == "h264"      # the default


def test_main_renders_from_the_project_copy_when_the_source_is_gone(rr, tmp_path, monkeypatch):
    """The ingest hands the MOV over with the source frames; a retry after the
    delivery drive is gone reads the project copy instead."""
    copy = tmp_path / "Plates"
    copy.mkdir()
    (copy / "STRM_E6_1450.1001.exr").write_bytes(b"x")
    monkeypatch.setattr(rr, "connect", lambda job, sg_env=None: _SG())
    path, job = _job(tmp_path, plate="/gone/drive/A003.####.exr",
                     plate_project=str(copy / "STRM_E6_1450.%04d.exr"))
    nuke = FakeNuke()
    assert rr.main([path], nuke=nuke) == 0
    assert nuke.toNode("PlateRead")["file"].value() == str(copy / "STRM_E6_1450.%04d.exr")
