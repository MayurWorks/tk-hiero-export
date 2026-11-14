"""Plates in place, at the exporter level: the copy task copies nothing and
registers the clip's own files; the Nuke-script task reads the clip's own
media. Hiero is faked; only the hand-written parts of the exporters run."""
import importlib
import os
import sys
import types

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))
IN_PLACE = "SX plates: in place"


class Tag:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


class TrackItem:
    def __init__(self, tags=(), source_file="/OSMOR/jobs/SlateX/Plates/STRM_E1_9999.####.exr"):
        self._tags = [Tag(t) for t in tags]
        self._file = source_file

    def tags(self):
        return self._tags

    def name(self):
        return "STRM_E1_9999"

    def source(self):
        info = types.SimpleNamespace(filename=lambda: self._file)
        media = types.SimpleNamespace(fileinfos=lambda: [info])
        return types.SimpleNamespace(mediaSource=lambda: media)


@pytest.fixture
def pkg(monkeypatch):
    """A throw-away package holding the real exporter modules + fakes around them."""
    calls = types.SimpleNamespace(copied=0, registered=[], recorded=[])

    class CopyExporter:
        def __init__(self, init):
            self._item = init["item"]
            self._preset = init["preset"]

        def taskStep(self):
            calls.copied += 1
            return False

        def finishTask(self):
            pass

        def resolvedExportPath(self):
            return "/jobs/SlateX/storm/Projects/Plates/EP_1/STRM_E1_9999/p001/exr/x.####.exr"

        def versionString(self):
            return "v001"

    class CopyPreset:
        def __init__(self, name, properties):
            self._props = dict(properties)

        def properties(self):
            return self._props

    class NukeShotExporter:
        def __init__(self, init):
            self._item, self._preset, self._collate = init["item"], init["preset"], False

    class NukeShotPreset:
        def __init__(self, name, properties):
            self._name, self._props = name, dict(properties)

        def properties(self):
            return self._props

        def name(self):
            return self._name

    exporters = types.ModuleType("hiero.exporters")
    exporters.FnCopyExporter = types.SimpleNamespace(CopyExporter=CopyExporter, CopyPreset=CopyPreset)
    exporters.FnCopyExporterUI = types.SimpleNamespace(CopyExporterUI=object)
    exporters.FnNukeShotExporter = types.SimpleNamespace(
        NukeShotExporter=NukeShotExporter, NukeShotPreset=NukeShotPreset)
    exporters.FnNukeShotExporterUI = types.SimpleNamespace(NukeShotExporterUI=object)
    hiero_core = types.ModuleType("hiero.core")
    hiero_core.nuke = types.SimpleNamespace()
    hiero = types.ModuleType("hiero")
    hiero.core, hiero.exporters = hiero_core, exporters
    for name, mod in (("hiero", hiero), ("hiero.core", hiero_core), ("hiero.exporters", exporters)):
        monkeypatch.setitem(sys.modules, name, mod)

    class TankError(Exception):
        pass

    sgtk = types.ModuleType("sgtk")
    sgtk.TankError = TankError
    qt = types.ModuleType("sgtk.platform.qt")
    qt.QtGui = qt.QtCore = types.SimpleNamespace()
    sgtk.platform = types.SimpleNamespace(qt=qt)
    monkeypatch.setitem(sys.modules, "sgtk", sgtk)
    monkeypatch.setitem(sys.modules, "sgtk.platform", sgtk.platform)
    monkeypatch.setitem(sys.modules, "sgtk.platform.qt", qt)

    package = types.ModuleType("tkhe_ip")
    package.__path__ = [PKG]
    package.HieroGetShot = package.HieroGetExtraPublishData = object
    monkeypatch.setitem(sys.modules, "tkhe_ip", package)

    app = types.SimpleNamespace(
        log_info=lambda m: calls.recorded.append(("info", m)),
        log_debug=lambda m: None, log_warning=lambda m: None,
        get_setting=lambda k: "Plate", tank=object(), shotgun=object(),
        execute_hook=lambda *a, **k: {"id": 5},
    )

    class Base:
        app = None

        def _formatTkVersionString(self, s):
            return s.lstrip("v")

    Base.app = app
    base = types.ModuleType("tkhe_ip.base")
    base.ShotgunHieroObjectBase = Base
    monkeypatch.setitem(sys.modules, "tkhe_ip.base", base)

    def register_plate_publish(**kw):
        calls.registered.append(kw["path"])
        return {"id": 1}

    monkeypatch.setitem(sys.modules, "tkhe_ip.plate_publish",
                        types.SimpleNamespace(register_plate_publish=register_plate_publish))
    monkeypatch.setitem(sys.modules, "tkhe_ip.ingest", types.SimpleNamespace(
        record=lambda app, shot, status, detail: calls.recorded.append((shot, status, detail)),
        AppLogger=lambda app: None))
    monkeypatch.setitem(sys.modules, "tkhe_ip.collating_exporter",
                        types.SimpleNamespace(CollatedShotPreset=type(
                            "CSP", (), {"__init__": lambda self, props: None})))
    for name in ("script_guard",):
        monkeypatch.setitem(sys.modules, "tkhe_ip." + name, types.SimpleNamespace())

    copy_mod = importlib.import_module("tkhe_ip.sg_copy_plate_export")
    copy_mod.ShotgunCopyPlateExporter._shot_context = lambda self, path: types.SimpleNamespace(
        entity={"type": "Shot", "id": 5})
    yield types.SimpleNamespace(copy=copy_mod, calls=calls, NukeShotPreset=NukeShotPreset)
    for name in [n for n in sys.modules if n.startswith("tkhe_ip")]:
        del sys.modules[name]


def _run_copy(pkg, item):
    task = pkg.copy.ShotgunCopyPlateExporter({"item": item, "preset": None})
    while task.taskStep():
        pass
    task.finishTask()
    return task


def test_tagged_clip_is_not_copied_and_its_own_files_become_the_plate(pkg):
    _run_copy(pkg, TrackItem(tags=[IN_PLACE]))
    assert pkg.calls.copied == 0
    assert pkg.calls.registered == ["/OSMOR/jobs/SlateX/Plates/STRM_E1_9999.####.exr"]
    assert ("STRM_E1_9999", "ok", "STRM_E1_9999.####.exr in place") in pkg.calls.recorded


def test_untagged_clip_is_copied_and_the_copy_registered(pkg):
    _run_copy(pkg, TrackItem())
    assert pkg.calls.copied == 1
    assert pkg.calls.registered[0].startswith("/jobs/SlateX/storm/Projects/Plates/")
    assert ("STRM_E1_9999", "ok", "x.####.exr") in pkg.calls.recorded


def test_nuke_script_reads_the_clip_itself_in_place(pkg, monkeypatch):
    monkeypatch.setitem(sys.modules, "tkhe_ip.script_guard", types.SimpleNamespace())
    nuke_mod = importlib.import_module("tkhe_ip.sg_nuke_shot_export")
    shared = nuke_mod.ShotgunNukeShotPreset.__new__(nuke_mod.ShotgunNukeShotPreset)
    pkg.NukeShotPreset.__init__(shared, "SlateX", {"readPaths": ["{shot}/plate.####.exr"],
                                                   "toolkitWriteNodes": []})
    init = {"item": TrackItem(tags=[IN_PLACE]), "preset": shared}
    task = nuke_mod.ShotgunNukeShotExporter(init)
    assert task._preset.properties()["readPaths"] == []
    assert shared.properties()["readPaths"] == ["{shot}/plate.####.exr"]  # shared preset untouched
    plain = nuke_mod.ShotgunNukeShotExporter({"item": TrackItem(), "preset": shared})
    assert plain._preset is shared
