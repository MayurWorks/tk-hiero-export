"""One-panel ingest: statuses/templates as Hiero tags, run-wide adjustments,
dry-run preview, and how run_ingest / build_sequences use them."""
import importlib
import os
import sys
import types

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_opt")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_opt", pkg)
    yield types.SimpleNamespace(
        opt=importlib.import_module("tkhe_opt.ingest_options"),
        plan=importlib.import_module("tkhe_opt.ingest_plan"),
    )
    for n in [n for n in sys.modules if n.startswith("tkhe_opt")]:
        del sys.modules[n]


def _item(mods, shot="STRM_E1_9999", seq="EP_1", status="new shot", shot_status=None,
          template=None, errors=()):
    it = mods.plan.PlanItem(types.SimpleNamespace(pattern="/p/%s.%%04d.exr" % shot))
    it.shot_code, it.sequence_code, it.status = shot, seq, status
    it.shot_status, it.task_template = shot_status, template
    it.own_errors = list(errors)
    return it


def test_tags_for_status_and_template(mods):
    assert mods.opt.tags_for(_item(mods)) == []
    assert mods.opt.tags_for(_item(mods, shot_status="ip", template="Comp")) == [
        "SX status: ip", "SX template: Comp"]


def test_tag_maps_are_additive_and_idempotent(mods):
    props = {"sg_status_hiero_tags": [("In Progress", "ip")]}
    items = [_item(mods, shot_status="ip"), _item(mods, shot_status="rdy", template="Comp")]
    added = mods.opt.ensure_tag_maps(props, items)
    assert ("SX status: ip", "ip") in added and ("SX template: Comp", "Comp") in added
    assert ("In Progress", "ip") in props["sg_status_hiero_tags"]
    assert mods.opt.ensure_tag_maps(props, items) == []


def test_run_overrides_apply_then_restore_and_skip_unknown_keys(mods):
    props = {"cutHandles": 12, "cutUseHandles": False,
             "shotgunShotCreateProperties": {"sg_cut_type": ""}}
    skipped = []
    options = mods.opt.RunOptions(handles=8, start_frame=1001, cut_type="Plate")
    with mods.opt.run_overrides(props, options, skipped.append) as changed:
        assert props["cutHandles"] == 8 and props["cutUseHandles"] is True
        assert props["shotgunShotCreateProperties"]["sg_cut_type"] == "Plate"
        assert set(changed) == {"cutHandles", "cutUseHandles", "sg_cut_type"}
    assert props == {"cutHandles": 12, "cutUseHandles": False,
                     "shotgunShotCreateProperties": {"sg_cut_type": ""}}
    assert any("startFrameIndex" in s for s in skipped)


def test_run_overrides_restore_even_when_the_export_fails(mods):
    props = {"cutHandles": 12, "cutUseHandles": False}
    with pytest.raises(RuntimeError):
        with mods.opt.run_overrides(props, mods.opt.RunOptions(handles=0)):
            raise RuntimeError("gate blocked")
    assert props == {"cutHandles": 12, "cutUseHandles": False}


def test_describe_dry_run(mods):
    opts = mods.opt.RunOptions(handles=8)
    new = _item(mods, status=mods.plan.NEW_SHOT_AND_SEQUENCE, shot_status="ip")
    assert mods.opt.describe(new, opts) == (
        "create Shot STRM_E1_9999 + create Sequence EP_1; status ip, handles 8")
    old = _item(mods, shot="STRM_E1_0010", status=mods.plan.EXISTS)
    assert mods.opt.describe(old, mods.opt.RunOptions()) == "match Shot STRM_E1_0010 in EP_1"
    bad = _item(mods, errors=["no shot name"])
    assert mods.opt.describe(bad, opts).startswith("skipped: no shot name")


# -- build_sequences tags the track items -----------------------------------------
class _Obj:
    def __init__(self, *a):
        self.args, self.tags, self.items = a, [], []

    def __getattr__(self, name):
        if name.startswith(("set", "add")):
            return lambda *a, **k: None
        raise AttributeError(name)


def _fake_hiero(monkeypatch, tag_fails_for=()):
    removed = []

    class TrackItem(_Obj):
        def addTag(self, tag):
            if self.name in tag_fails_for:
                raise RuntimeError("tag refused")
            self.tags.append(tag.args[0])

        def setName(self, name):
            self.name = name

    class Track(_Obj):
        def addTrackItem(self, clip, position):
            item = TrackItem()
            self.items.append(item)
            return item

        def removeItem(self, item):
            removed.append(item.name)
            self.items.remove(item)

    class Clip(_Obj):
        def duration(self):
            return 85

    class Sequence(_Obj):
        def name(self):
            return self.args[0]

    core = types.ModuleType("hiero.core")
    core.Bin, core.BinItem, core.MediaSource, core.Tag = _Obj, _Obj, _Obj, _Obj
    core.Clip, core.Sequence, core.VideoTrack = Clip, Sequence, Track
    core.Project = types.SimpleNamespace(kUserProjects=1)
    project = _Obj()
    project.clipsBin = lambda: _Obj()
    core.projects = lambda kind=None: [project]
    hiero = types.ModuleType("hiero")
    hiero.core = core
    monkeypatch.setitem(sys.modules, "hiero", hiero)
    monkeypatch.setitem(sys.modules, "hiero.core", core)
    return removed


def _seq85(hash_pattern):
    """A plate sequence of 85 frames (what the fake Clip's duration() reports)."""
    return types.SimpleNamespace(hash_pattern=hash_pattern, pattern=hash_pattern.replace("####", "%04d"),
                                 first=1001, last=1085, first_path=hash_pattern.replace("####", "1001"),
                                 media_sources=[hash_pattern])


def test_build_sequences_tags_clips_and_drops_untaggable_ones(mods, monkeypatch):
    removed = _fake_hiero(monkeypatch, tag_fails_for=("STRM_E1_9998",))
    tl = importlib.import_module("tkhe_opt.ingest_timeline")
    good = _item(mods, shot_status="ip", template="Comp")
    bad = _item(mods, shot="STRM_E1_9998", shot_status="ip")
    for it in (good, bad):
        it.sequence = _seq85("/p/%s.####.exr" % it.shot_code)
    sequences, failed = tl.build_sequences([good, bad])
    assert len(sequences) == 1
    assert [(i.shot_code, why) for i, why in failed] == [("STRM_E1_9998", "tag refused")]
    assert removed == ["STRM_E1_9998"]


# -- run_ingest maps tags and applies options only for the run ---------------------
def test_run_ingest_with_items_and_options(mods, monkeypatch):
    ing = importlib.import_module("tkhe_opt.ingest")
    seen = {}
    props = {"cutHandles": 12, "cutUseHandles": False, "shotgunShotCreateProperties": {}}
    preset = types.SimpleNamespace(properties=lambda: props, name=lambda: "SlateX Ingest")
    monkeypatch.setattr(ing, "ensure_preset", lambda app: preset)

    def execute(p, seqs):
        seen["handles"] = props["cutHandles"]
        seen["status_map"] = list(props["shotgunShotCreateProperties"]["sg_status_hiero_tags"])

    monkeypatch.setattr(ing, "execute_processor", execute)
    app = types.SimpleNamespace(log_info=lambda m: None, log_warning=lambda m: None,
                                log_error=lambda m: None)
    seq = types.SimpleNamespace(name=lambda: "EP_1")
    ok = ing.run_ingest(app, [seq], [_item(mods, shot_status="ip")],
                        mods.opt.RunOptions(handles=8))
    assert ok and seen["handles"] == 8 and ("SX status: ip", "ip") in seen["status_map"]
    assert props["cutHandles"] == 12  # preset back as it was
    assert ("SX status: ip", "ip") in props["shotgunShotCreateProperties"]["sg_status_hiero_tags"]


# -- plates in place ---------------------------------------------------------------
def test_in_place_tag_and_detection(mods):
    it = _item(mods, shot_status="ip")
    assert mods.opt.tags_for(it, in_place=True) == ["SX plates: in place", "SX status: ip"]
    tag = types.SimpleNamespace(name=lambda: "SX plates: in place")
    assert mods.opt.is_in_place(types.SimpleNamespace(tags=lambda: [tag]))
    assert not mods.opt.is_in_place(types.SimpleNamespace(tags=lambda: []))
    assert not mods.opt.is_in_place(object())  # no tags() at all


def _seq_item(mods, first):
    it = _item(mods)
    it.sequence = types.SimpleNamespace(first=first)
    return it


def test_renumber_conflicts_only_in_place(mods):
    a, b = _seq_item(mods, 1001), _seq_item(mods, 86400)
    custom = {"startFrameSource": "Custom", "startFrameIndex": 1001}
    on = mods.opt.RunOptions(in_place=True)
    assert [i for i, _ in mods.opt.renumber_conflicts(custom, [a, b], on)] == [b]
    assert mods.opt.renumber_conflicts(custom, [a, b], mods.opt.RunOptions()) == []
    assert mods.opt.renumber_conflicts({"startFrameSource": "Source"}, [a, b], on) == []
    override = mods.opt.RunOptions(in_place=True, start_frame=86400)
    assert [i for i, _ in mods.opt.renumber_conflicts(custom, [a, b], override)] == [a]
    assert mods.opt.renumber_conflicts({}, [a, b], on) == []  # keys unknown: no guess


def test_outside_storage(mods, tmp_path):
    inside = tmp_path / "jobs" / "storm" / "Plates"
    inside.mkdir(parents=True)
    link = tmp_path / "mnt"
    link.symlink_to(tmp_path / "jobs")
    paths = [str(inside / "a.%04d.exr"), str(link / "storm" / "Plates" / "b.%04d.exr"),
             str(tmp_path / "dump" / "c.%04d.exr")]
    assert mods.opt.outside_storage(paths, [str(tmp_path / "jobs" / "storm")]) == [paths[2]]
    assert mods.opt.outside_storage(paths, []) == []


def test_describe_in_place(mods):
    it = _item(mods, status=mods.plan.EXISTS)
    assert mods.opt.describe(it, mods.opt.RunOptions(in_place=True)).endswith(
        "plates used in place (no copy) + MOV")


def test_timeline_tags_in_place(mods, monkeypatch):
    _fake_hiero(monkeypatch)
    tl = importlib.import_module("tkhe_opt.ingest_timeline")
    it = _item(mods)
    it.sequence = _seq85("/p/x.####.exr")
    sequences, failed = tl.build_sequences([it], in_place=True)
    assert not failed


class _OrphanSG(object):
    """Deleted Shot 1210 owns folders, deleted Shot 1300 owns none."""

    def __init__(self, fail=False):
        self.fail = fail

    def find(self, entity_type, filters, fields, retired_only=False):
        if self.fail:
            raise RuntimeError("offline")
        if entity_type == "Shot":
            assert retired_only
            codes = filters[1][2]
            dead = [{"type": "Shot", "id": 1210, "code": "STRM_E6_1450"},
                    {"type": "Shot", "id": 1300, "code": "STRM_E6_1460"}]
            return [s for s in dead if s["code"] in codes]
        ids = [e["id"] for e in filters[0][2]]
        return [{"entity": {"type": "Shot", "id": 1210}}] if 1210 in ids else []


def test_deleted_shot_owning_folders_blocks_its_code(mods):
    a, b, c = (_item(mods, shot=s) for s in ("STRM_E6_1450", "STRM_E6_1460", "STRM_E6_1470"))
    found = mods.opt.orphaned_folder_conflicts(_OrphanSG(), {"type": "Project", "id": 93}, [a, b, c])
    assert [(f[0], f[2]) for f in found] == [(a, [1210])]
    assert "deleted Shot STRM_E6_1450 (id 1210) still owns its folders" in found[0][1]


def test_orphan_check_never_blocks_on_errors(mods):
    items = [_item(mods, shot="STRM_E6_1450")]
    assert mods.opt.orphaned_folder_conflicts(_OrphanSG(fail=True), {"id": 93}, items) == []
    assert mods.opt.orphaned_folder_conflicts(None, {"id": 93}, items) == []
