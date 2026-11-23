"""Scope of Work / Description reach the Shot on the Hiero export path too
(Fast ingest unticked): the same rules as the fast ingest."""
import os
import sys
import types

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))
if PKG not in sys.path:
    sys.path.insert(0, PKG)

import ingest_options as opts  # noqa: E402

FIELDS = {"code", "description", "sg_scope_of_work", "sg_status_list"}


def item(code, scope=None, description=None, status=None):
    return types.SimpleNamespace(shot_code=code, scope=scope, description=description,
                                 shot_status=status, task_template=None)


@pytest.fixture(autouse=True)
def clean():
    opts.PENDING_SHOT_TEXT.clear()
    yield
    opts.PENDING_SHOT_TEXT.clear()


def test_text_of_an_item_and_its_tag():
    assert opts.shot_text(item("A", " Remove rig ", "  ")) == {"scope": "Remove rig"}
    assert opts.shot_text(item("A")) == {}
    assert opts.SHOT_TEXT_TAG in opts.tags_for(item("A", scope="x"))
    assert opts.SHOT_TEXT_TAG not in opts.tags_for(item("A", status="ip"))


def test_scope_and_description_go_to_their_fields():
    data, warnings = opts.shot_text_fields({"scope": "Remove rig", "description": "Alley"}, "sg_scope_of_work", FIELDS)
    assert data == {"sg_scope_of_work": "Remove rig", "description": "Alley"} and warnings == []


def test_missing_scope_field_never_goes_into_description():
    data, warnings = opts.shot_text_fields({"scope": "Remove rig"}, "sg_scope_of_work", {"code", "description"})
    assert data == {} and "ensure_schema.py" in warnings[0]


def test_scope_field_description_and_blanks():
    data, _ = opts.shot_text_fields({"scope": "S", "description": "D"}, "description", FIELDS)
    assert data == {"description": "S"}                      # review_scope_field: description: scope wins
    assert opts.shot_text_fields({}, "sg_scope_of_work", FIELDS) == ({}, [])   # nothing is ever cleared


class Meta(object):
    def __init__(self):
        self.d = {}

    def setValue(self, k, v): self.d[k] = v
    def value(self, k): return self.d[k]
    def hasKey(self, k): return k in self.d


class Tag(object):
    def __init__(self, name):
        self._name, self._meta = name, Meta()

    def name(self): return self._name
    def metadata(self): return self._meta


def test_the_tag_carries_the_text_and_wins_over_the_session_list():
    tag = Tag(opts.SHOT_TEXT_TAG)
    assert opts.tag_shot_text(tag, {"scope": "From tag", "description": "D"})
    opts.remember_shot_text([item("A", scope="From list")])
    assert opts.shot_text_for("A", [Tag("SX status: ip"), tag]) == {"scope": "From tag", "description": "D"}
    assert opts.shot_text_for("A", []) == {"scope": "From list"}           # tag lost: the session list
    assert opts.shot_text_for("B", [Tag(opts.SHOT_TEXT_TAG)]) == {}
    assert opts.remember_shot_text([item("C"), item("D", description="x")]) == 1


def test_timeline_puts_the_text_on_the_track_item(monkeypatch):
    core = types.ModuleType("hiero.core")
    core.Tag = Tag
    hiero = types.ModuleType("hiero")
    hiero.core = core
    monkeypatch.setitem(sys.modules, "hiero", hiero)
    monkeypatch.setitem(sys.modules, "hiero.core", core)
    import ingest_timeline
    added = []
    track_item = types.SimpleNamespace(addTag=added.append)
    it = item("A", scope="Remove rig", status="ip")
    ingest_timeline._tag(track_item, opts.tags_for(it), opts.shot_text(it))
    text_tag = [t for t in added if t.name() == opts.SHOT_TEXT_TAG][0]
    assert opts.shot_text_for("other", [text_tag]) == {"scope": "Remove rig"}


def test_shot_updater_writes_the_text_before_updating_the_shot():
    src = open(os.path.join(PKG, "shot_updater.py")).read()
    body = src.split("def taskStep(self):", 1)[1]
    assert body.index("sg_shot.update(self._shot_text_data(shot_type))") < body.index('"update_shotgun_shot_entity"')
    assert 'self.app.get_setting("review_scope_field") or "sg_scope_of_work"' in src


def test_shot_updater_text_data_with_fakes(monkeypatch):
    """_shot_text_data run against fakes of hiero.exporters and the app."""
    for name in ("hiero", "hiero.core", "hiero.exporters"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["hiero"].core = sys.modules["hiero.core"]
    sys.modules["hiero.core"].TaskPresetBase = type("TaskPresetBase", (), {})
    sys.modules["hiero.core"].taskRegistry = types.SimpleNamespace(registerTask=lambda *a, **k: None)
    sys.modules["hiero"].exporters = sys.modules["hiero.exporters"]
    sys.modules["hiero.exporters"].FnShotExporter = types.SimpleNamespace(
        ShotTask=type("ShotTask", (), {}), ShotTaskPreset=type("ShotTaskPreset", (), {}))
    pkg = types.ModuleType("sx_pkg")
    pkg.__path__ = [PKG]
    pkg.HieroGetShot = pkg.HieroUpdateShot = pkg.HieroUpdateCuts = type("Hook", (), {})
    monkeypatch.setitem(sys.modules, "sx_pkg", pkg)
    base = types.ModuleType("sx_pkg.base")
    base.ShotgunHieroObjectBase = type("Base", (), {})
    coll = types.ModuleType("sx_pkg.collating_exporter")
    coll.CollatingExporter = type("Coll", (), {})
    monkeypatch.setitem(sys.modules, "sx_pkg.base", base)
    monkeypatch.setitem(sys.modules, "sx_pkg.collating_exporter", coll)
    monkeypatch.setitem(sys.modules, "sx_pkg.ingest_options", opts)
    import importlib.util
    spec = importlib.util.spec_from_file_location("sx_pkg.shot_updater", os.path.join(PKG, "shot_updater.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    warnings = []
    app = types.SimpleNamespace(get_setting=lambda k: None, log_warning=warnings.append,
                                shotgun=types.SimpleNamespace(schema_field_read=lambda t: dict.fromkeys(FIELDS)))
    task = mod.ShotgunShotUpdater.__new__(mod.ShotgunShotUpdater)
    task.app = app
    task._item = types.SimpleNamespace(tags=lambda: [])
    task.shotName = lambda: "STRM_E1_0010"
    assert task._shot_text_data("Shot") == {}
    opts.remember_shot_text([item("STRM_E1_0010", "Remove rig", "Alley")])
    assert task._shot_text_data("Shot") == {"sg_scope_of_work": "Remove rig", "description": "Alley"}
    app._sx_shot_fields = {"description"}
    assert task._shot_text_data("Shot") == {"description": "Alley"} and "NOT saved" in warnings[0]
    task.shotName = lambda: 1 / 0
    assert task._shot_text_data("Shot") == {}                     # never stops the export
