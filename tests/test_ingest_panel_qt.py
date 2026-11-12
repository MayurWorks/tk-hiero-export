import importlib
import os
import sys
import types

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))


class FakeApp:
    def __init__(self):
        self.ingest_session = None
        self.settings = {"ingest_auto_start": False, "ingest_browse_root": "",
                         "ingest_sequence_rules": [], "ingest_strip_suffix": "",
                         "ingest_default_shot_status": "ip", "ingest_dry_run": False}

    def get_setting(self, k):
        return self.settings.get(k)

    def log_warning(self, msg):
        pass


class MemPrefs:
    """Stands in for QSettings so tests never touch the artist's settings."""
    store = {}

    def get(self, key, default=None, kind=str):
        return self.store.get(key, default)

    def set(self, key, value):
        self.store[key] = value


@pytest.fixture
def panel_mod(monkeypatch):
    from PySide6 import QtCore, QtGui, QtWidgets
    qt = types.ModuleType("sgtk.platform.qt")
    ns = types.SimpleNamespace()
    for m in (QtGui, QtWidgets):
        for n in dir(m):
            setattr(ns, n, getattr(m, n))
    qt.QtCore, qt.QtGui = QtCore, ns
    for name in ("sgtk", "sgtk.platform"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "sgtk.platform.qt", qt)
    pkg = types.ModuleType("tkhe_qt")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_qt", pkg)
    mod = importlib.import_module("tkhe_qt.ingest_panel")
    MemPrefs.store = {}
    monkeypatch.setattr(mod, "Prefs", MemPrefs)
    monkeypatch.setattr(mod.ingest, "load_choices", lambda app: {
        "statuses": ["wtg", "ip", "rdy"], "templates": ["Comp"], "cut_types": ["Plate"]})
    yield mod
    for n in [n for n in sys.modules if n.startswith("tkhe_qt")]:
        del sys.modules[n]


def test_panel_adds_plans_and_starts(panel_mod, tmp_path, monkeypatch):
    from PySide6 import QtWidgets
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    d = tmp_path / "STRM_E3_0010"
    d.mkdir()
    for f in (1001, 1002):
        (d / ("STRM_E3_0010.%04d.exr" % f)).write_bytes(b"x")
    calls = {}
    ing = panel_mod.ingest
    monkeypatch.setattr(ing, "load_shots", lambda app: {})
    monkeypatch.setattr(ing, "load_sequences", lambda app: set())
    monkeypatch.setattr(ing, "settings_from_app", lambda app: {})
    monkeypatch.setattr(panel_mod.ingest_timeline, "build_sequences",
                        lambda items, log: (calls.setdefault("built", list(items)) and ["seq"], []))
    monkeypatch.setattr(ing, "run_ingest", lambda app, seqs, items=None, options=None:
                        calls.setdefault("ran", seqs) and calls.setdefault("items", items) and True)

    panel = panel_mod.IngestPanel(FakeApp())
    panel._auto.setChecked(False)
    panel.add_paths([str(d)])
    assert panel._table.rowCount() == 1
    assert panel._table.item(0, panel_mod.C_SEQ).text() == "EP_3"
    assert panel._table.item(0, panel_mod.C_MATCH).text() == "new shot + new sequence"
    panel.start()
    qapp.processEvents()
    assert calls["ran"] == ["seq"] and panel._running
    assert calls["items"][0].shot_status == "ip"  # app default status pre-selected
    panel._app.ingest_session = types.SimpleNamespace(
        results={"STRM_E3_0010": ("ok", "published")}, finalized=True)
    panel._poll_session()
    assert not panel._running
    assert "ok" in panel._table.item(0, panel_mod.C_NOTES).text()


def _panel_with_two_plates(panel_mod, tmp_path, monkeypatch):
    from PySide6 import QtWidgets
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    for shot in ("STRM_E1_9998", "STRM_E1_9999"):
        d = tmp_path / shot
        d.mkdir()
        (d / ("%s.1001.exr" % shot)).write_bytes(b"x")
    ing = panel_mod.ingest
    monkeypatch.setattr(ing, "load_shots", lambda app: {"STRM_E1_9998": {"sequence": "EP_1"}})
    monkeypatch.setattr(ing, "load_sequences", lambda app: {"EP_1"})
    monkeypatch.setattr(ing, "settings_from_app", lambda app: {})
    panel = panel_mod.IngestPanel(FakeApp())
    panel.add_paths([str(tmp_path)])
    return panel


def test_bulk_status_and_dry_run_change_nothing(panel_mod, tmp_path, monkeypatch):
    panel = _panel_with_two_plates(panel_mod, tmp_path, monkeypatch)
    monkeypatch.setattr(panel_mod.ingest_timeline, "build_sequences",
                        lambda *a: pytest.fail("dry run built a timeline"))
    panel._bulk_status.setCurrentText("rdy")
    panel._apply_bulk()  # nothing highlighted -> every ticked row
    assert {i.shot_status for i in panel._items} == {"rdy"}
    panel._dry_run.setChecked(True)
    panel.start()
    notes = sorted(panel._table.item(r, panel_mod.C_NOTES).text()
                   for r in range(panel._table.rowCount()))
    assert notes[0].startswith("dry run: create Shot STRM_E1_9999")
    assert notes[1].startswith("dry run: match Shot STRM_E1_9998")
    assert not panel._running and MemPrefs.store["status"] == "rdy"


def test_select_all_and_sorting_keep_rows_attached(panel_mod, tmp_path, monkeypatch):
    panel = _panel_with_two_plates(panel_mod, tmp_path, monkeypatch)
    panel._table.sortItems(panel_mod.C_SHOT, panel_mod.QtCore.Qt.DescendingOrder)
    assert panel._item_at(0).shot_code == panel._table.item(0, panel_mod.C_SHOT).text()
    panel._select_all.setChecked(False)
    assert not any(i.enabled for i in panel._items)
