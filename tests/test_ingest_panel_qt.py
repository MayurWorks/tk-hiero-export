"""The ingest panel in a real Qt (PySide2 like Hiero 15, or PySide6), opened the way Toolkit
opens it (a derived __IngestPanel_TkWidgetWrapper__ class), against a fake
ShotGrid and Toolkit. Buttons are clicked through their signals, so a missing
or unwired handler fails here instead of in Hiero. Plates are real (tiny)
EXRs, so plate QC, the shot sheet, the cut list and fast ingest all run their
real code."""
import csv
import importlib
import json
import os
import sys
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _binding():
    """PySide6 (Nuke 16) or PySide2 (Nuke / Hiero 13-15), whichever is here."""
    for name in ("PySide6", "PySide2"):
        try:
            mod = __import__(name, fromlist=["QtCore", "QtGui", "QtWidgets"])
            return mod.QtCore, mod.QtGui, mod.QtWidgets
        except ImportError:
            pass
    pytest.skip("needs PySide6 or PySide2", allow_module_level=True)


QtCore, QtGui, QtWidgets = _binding()

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
sys.path.insert(0, HERE)
from exr_fixture import write_sequence  # noqa: E402
from test_fast_ingest import FakeSG, FakeTK, MovTemplate, PlateTemplate  # noqa: E402

EDL = """TITLE: EP1_v012
FCM: NON-DROP FRAME

001  A001 V     C        01:00:10:00 01:00:12:20 01:00:00:00 01:00:02:20
* FROM CLIP NAME: STRM_E1_0010_plate.exr
002  A002 V     C        02:00:00:00 02:00:01:00 01:00:02:20 01:00:03:20
* LOC: 01:00:02:21 YELLOW STRM_E1_0020
003  A003 V     C        03:00:00:00 03:00:01:00 01:00:03:20 01:00:04:20
* FROM CLIP NAME: STRM_E1_0030
004  A004 V     C        04:00:00:00 04:00:01:00 01:00:04:20 01:00:05:20
* FROM CLIP NAME: STRM_E1_0040
"""

BUTTONS = ("Add selected", "Add folder...", "Load shot sheet...", "Load cut list...",
           "Apply to selected rows", "Clear list", "Ingest", "Test MOV render",
           "Retry failed MOVs", "Re-render MOVs", "Open MOV log", "Open report")


# -- fakes ---------------------------------------------------------------------------
class PanelSG(FakeSG):
    def __init__(self, shots=()):
        FakeSG.__init__(self)
        self.db["Sequence"] = [{"type": "Sequence", "id": 1, "code": "EP_1"}]
        self.db["Project"] = [{"type": "Project", "id": 93, "sg_frame_rate": 24.0}]
        self.db["FilesystemLocation"] = []
        self.schema = {"Project": ["sg_frame_rate"]}
        for n, code in enumerate(shots):
            self.db["Shot"].append({"type": "Shot", "id": 500 + n, "code": code,
                                    "sg_sequence": {"type": "Sequence", "id": 1, "name": "EP_1"}})

    def find(self, entity_type, filters, fields=None, **kw):
        if kw.get("retired_only"):
            return []
        return FakeSG.find(self, entity_type, filters, fields)


class FakeApp(object):
    def __init__(self, tmp_path, sg=None):
        self.shotgun = sg or PanelSG()
        self.sgtk = FakeTK(self.shotgun)
        self.sgtk.shotgun, self.sgtk.roots = self.shotgun, {}
        self.sgtk.paths_from_entity = lambda entity_type, entity_id: []
        self.context = types.SimpleNamespace(project={"type": "Project", "id": 93, "name": "storm"})
        self.ingest_session = None
        self.root = str(tmp_path / "jobs" / "str")
        self.templates = {"template_plate_path": MovTemplate(self.root),
                          "template_copy_path": PlateTemplate(self.root)}
        self.logs = []
        self.settings = {
            "ingest_browse_root": str(tmp_path), "ingest_auto_start": False,
            "ingest_default_shot_status": "ip", "ingest_dry_run": False, "ingest_fast": True,
            "ingest_allow_new_shots": True, "ingest_plate_extension": "exr",
            "ingest_shot_pattern": r"^[A-Z0-9]+_[A-Z0-9]+_\d{4}$",
            "ingest_sequence_pattern": r"^[A-Za-z0-9]+(_[A-Za-z0-9]+)*$",
            "ingest_qc": True, "ingest_expected_first_frame": 1001, "ingest_default_handles": 0,
            "ingest_edit_fps": 24.0, "ingest_plate_roots": "", "ingest_create_cut": True,
            "exr_plate_published_file_type": "Plate", "default_task_filter": "[]",
            "review_scope_field": "description", "review_submitting_for": "Plate ingest",
            "review_burnins": True, "review_ocio_config": "aces_1.2",
            "review_read_colorspace": "ACES - ACEScg", "review_write_colorspace": "Output - Rec.709",
            "review_render_on": "local", "review_workers": 2, "review_nuke": "/apps/Nuke15.2",
            "review_nuke_args": "-t",
        }

    def get_setting(self, name, default=None):
        value = self.settings.get(name, default)
        return default if value is None else value

    def get_template(self, name):
        return self.templates.get(name)

    def _log(self, msg):
        self.logs.append(msg)

    log_debug = log_info = log_warning = log_error = _log

    def log_exception(self, msg):
        import traceback

        self.logs.append(msg + "\n" + traceback.format_exc())


class MemPrefs(object):
    """Stands in for QSettings so tests never touch the artist's settings."""
    store = {}

    def get(self, key, default=None, kind=str):
        return self.store.get(key, default)

    def set(self, key, value):
        self.store[key] = value


# -- fixtures ------------------------------------------------------------------------
@pytest.fixture
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def panel_mod(monkeypatch, tmp_path, qapp):
    qt = types.ModuleType("sgtk.platform.qt")  # tk-core's Qt4-style QtGui: widgets included
    gui = types.ModuleType("QtGui")
    for m in (QtGui, QtWidgets):
        for n in dir(m):
            if not n.startswith("_"):
                setattr(gui, n, getattr(m, n))
    qt.QtCore, qt.QtGui = QtCore, gui
    sgtk = types.ModuleType("sgtk")
    sgtk.__file__ = str(tmp_path / "core" / "python" / "sgtk" / "__init__.py")
    sgtk.platform = types.ModuleType("sgtk.platform")
    sgtk.platform.qt = qt
    sgtk.util = types.SimpleNamespace(
        get_current_user=lambda tk: {"type": "HumanUser", "id": 88, "name": "Open Slate"})
    sgtk.authentication = types.SimpleNamespace(serialize_user=lambda user: "SERIAL")
    sgtk.get_authenticated_user = lambda: object()
    sgtk.LogManager = lambda: types.SimpleNamespace(log_folder=str(tmp_path / "logs"))
    for name, mod in (("sgtk", sgtk), ("sgtk.platform", sgtk.platform), ("sgtk.platform.qt", qt)):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "nuke", raising=False)
    pkg = types.ModuleType("tkhe_qt")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_qt", pkg)
    mod = importlib.import_module("tkhe_qt.ingest_panel")
    MemPrefs.store = {}
    monkeypatch.setattr(mod, "Prefs", MemPrefs)
    monkeypatch.setattr(mod.ingest, "load_choices", lambda app: {
        "statuses": ["wtg", "ip", "rdy"], "templates": ["Comp"], "cut_types": ["Plate"]})

    def publish(sgtk_module, tk, sg, context, pattern, number, ptype, logger=None):
        for row in sg.db["PublishedFile"]:
            if row["code"] == pattern:
                return row
        return sg.create("PublishedFile", {"entity": context.entity, "path": {"local_path": pattern},
                                           "version_number": number, "code": pattern})

    monkeypatch.setattr(mod.fast_ingest.pp, "register_plate_publish", publish)
    mod.started = []
    monkeypatch.setattr(mod.review_dispatch.Dispatch, "start_local",
                        lambda self, cmd, log: mod.started.append(cmd))
    opened = []
    monkeypatch.setattr(QtGui.QDesktopServices, "openUrl", staticmethod(lambda url: opened.append(url)))
    mod.opened = opened
    yield mod
    for n in [n for n in sys.modules if n.startswith("tkhe_qt")]:
        del sys.modules[n]


def open_panel(mod, app):
    """As tk-core's engine._create_widget does."""
    wrapper = type("__IngestPanel_TkWidgetWrapper__", (mod.IngestPanel,), {})
    panel = wrapper(app)
    panel.show()
    return panel


def started_jobs(cmd):
    """Job files of one started worker: on its command line, or handed to its
    spool folder (the fast ingest streams them as they are written)."""
    if "--spool" in cmd:
        spool = cmd[cmd.index("--spool") + 1]
        return [open(os.path.join(spool, n)).read() for n in sorted(os.listdir(spool)) if n.endswith(".add")]
    return [a for a in cmd if a.endswith(".job.json")]


def button(panel, text):
    hits = [b for b in panel.findChildren(QtWidgets.QPushButton) if b.text().startswith(text)]
    assert len(hits) == 1, "%r: %s" % (text, [b.text() for b in hits])
    return hits[0]


def wait(qapp, condition, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        qapp.processEvents()
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting")


def wait_qc(qapp, panel):
    wait(qapp, lambda: not getattr(panel, "_qc_running", False))


def column(panel, mod, col):
    """{shot: cell text} for one column."""
    t = panel._table
    return dict((t.item(r, mod.C_SHOT).text(), t.item(r, col).text()) for r in range(t.rowCount()))


def log_text(panel):
    return panel._log.toPlainText()


def _plate(root, shot, name=None, **kw):
    folder = root / "EP_1" / shot
    kw.setdefault("fps", 24)
    kw.setdefault("fill", lambda f: bytes([f % 251]))
    write_sequence(str(folder), name or shot, kw.pop("first", 1001), kw.pop("last", 1010), **kw)
    return folder


# -- tests ---------------------------------------------------------------------------
def test_panel_opens_like_toolkit_and_every_button_is_wired(panel_mod, tmp_path):
    panel = open_panel(panel_mod, FakeApp(tmp_path))
    texts = [b.text() for b in panel.findChildren(QtWidgets.QPushButton)]
    for text in BUTTONS:
        assert [t for t in texts if t.startswith(text)], text
    unwired = [b.text() for b in panel.findChildren(QtWidgets.QPushButton)
               if b.receivers(QtCore.SIGNAL("clicked()")) == 0]
    assert not unwired
    for name in ("_add_selected", "_add_folder", "clear", "_pick_sheet", "_pick_cut_list", "start"):
        assert callable(getattr(panel, name))


def test_add_selected_add_folder_and_clear(panel_mod, tmp_path, qapp, monkeypatch):
    plates = tmp_path / "plates"
    first = _plate(plates, "STRM_E1_0010")
    second = _plate(plates, "STRM_E1_0020")
    panel = open_panel(panel_mod, FakeApp(tmp_path))

    button(panel, "Add selected").click()                     # nothing selected yet
    assert panel._table.rowCount() == 0 and "select EXR files" in log_text(panel)

    index = panel._model.index(str(first))
    flags = QtCore.QItemSelectionModel.Select | QtCore.QItemSelectionModel.Rows
    panel._tree.selectionModel().select(index, flags)
    button(panel, "Add selected").click()
    wait_qc(qapp, panel)
    assert column(panel, panel_mod, panel_mod.C_MATCH) == {"STRM_E1_0010": "new shot"}
    assert column(panel, panel_mod, panel_mod.C_SEQ) == {"STRM_E1_0010": "EP_1"}

    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: str(second)))
    button(panel, "Add folder").click()
    wait_qc(qapp, panel)
    assert sorted(column(panel, panel_mod, panel_mod.C_SHOT)) == ["STRM_E1_0010", "STRM_E1_0020"]
    assert MemPrefs.store["last_folder"] == str(second)

    button(panel, "Clear list").click()
    assert panel._table.rowCount() == 0 and panel._items == []


def test_bulk_status_dry_runs_and_sorting(panel_mod, tmp_path, qapp):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_9998")
    _plate(plates, "STRM_E1_9999")
    app = FakeApp(tmp_path, PanelSG(shots=["STRM_E1_9998"]))
    panel = open_panel(panel_mod, app)
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    assert set(column(panel, panel_mod, panel_mod.C_STATUS).values()) == {"ip"}  # app default

    panel._bulk_status.setCurrentText("rdy")
    button(panel, "Apply to selected rows").click()            # nothing highlighted: all ticked
    assert {i.shot_status for i in panel._items} == {"rdy"}

    panel._fast_box.setChecked(False)                          # full Hiero export, dry run
    panel._dry_run.setChecked(True)
    button(panel, "Ingest").click()
    notes = column(panel, panel_mod, panel_mod.C_NOTES)
    assert notes["STRM_E1_9999"].startswith("dry run: create Shot STRM_E1_9999 in EP_1")
    assert notes["STRM_E1_9998"].startswith("dry run: match Shot STRM_E1_9998")
    assert not panel._running and MemPrefs.store["status"] == "rdy"

    panel._fast_box.setChecked(True)                           # fast ingest, dry run
    button(panel, "Ingest").click()
    notes = column(panel, panel_mod, panel_mod.C_NOTES)
    assert all(n.startswith("dry run: ") for n in notes.values())
    assert not [c for c in app.shotgun.calls if c[0] in ("create", "update", "batch")]
    assert not panel_mod.started

    panel._table.sortItems(panel_mod.C_SHOT, panel_mod.QtCore.Qt.DescendingOrder)
    assert panel._item_at(0).shot_code == panel._table.item(0, panel_mod.C_SHOT).text()
    panel._select_all.setChecked(False)
    assert not any(i.enabled for i in panel._items)


def test_drop_sheet_and_cut_list_then_fast_ingest_end_to_end(panel_mod, tmp_path, qapp):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_0010", last=1080, timecode=lambda f: (1, 0, 9, 16) if f == 1001 else None)
    _plate(plates, "STRM_E1_0020", name="STRM_E1_0020_bg", last=1040)
    _plate(plates, "STRM_E1_0030", last=1040, truncate_by=lambda f: 150 if f == 1020 else 0)
    sheet = tmp_path / "shots.csv"
    with open(str(sheet), "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["Shot", "Plate", "Scope of Work", "Submitting For", "Vendor"])
        w.writerow(["STRM_E1_0010", str(plates / "EP_1" / "STRM_E1_0010"), "Remove rig", "WIP", "SlateX"])
        w.writerow(["STRM_E1_0030", str(plates / "EP_1" / "STRM_E1_0030"), "Sky", "WIP", "SlateX"])
    edl = tmp_path / "cut.edl"
    edl.write_text(EDL)
    app = FakeApp(tmp_path)
    app.settings["ingest_plate_roots"] = str(plates)
    panel = open_panel(panel_mod, app)

    mime = QtCore.QMimeData()
    mime.setUrls([QtCore.QUrl.fromLocalFile(str(sheet)), QtCore.QUrl.fromLocalFile(str(edl))])
    panel.dropEvent(types.SimpleNamespace(mimeData=lambda: mime))
    wait_qc(qapp, panel)

    shots = column(panel, panel_mod, panel_mod.C_SHOT)
    assert sorted(shots) == ["STRM_E1_0010", "STRM_E1_0020", "STRM_E1_0030"]
    qc = column(panel, panel_mod, panel_mod.C_QC)
    assert all(qc.values()) and "cut short" in qc["STRM_E1_0030"]
    cut = column(panel, panel_mod, panel_mod.C_CUT)
    assert cut["STRM_E1_0010"] == "#1 1009-1076 (timecode)"
    assert cut["STRM_E1_0020"].startswith("#2 1001-")
    assert "in the cut but no plate here: event 4 STRM_E1_0040" in log_text(panel)

    button(panel, "Ingest").click()                            # fast ingest, for real
    wait(qapp, lambda: panel._fast["done"])
    panel._poll_fast()
    assert not panel._running and panel._go.isEnabled()
    sg = app.shotgun
    made = dict((s["code"], s) for s in sg.db["Shot"])
    assert sorted(made) == ["STRM_E1_0010", "STRM_E1_0020"]   # 0030 stopped by QC
    assert made["STRM_E1_0010"]["sg_cut_order"] == 1 and made["STRM_E1_0010"]["description"] == "Remove rig"
    notes = column(panel, panel_mod, panel_mod.C_NOTES)
    assert notes["STRM_E1_0010"].startswith("ok: ") and notes["STRM_E1_0010"].endswith("| MOV queued")
    assert "plate copied to" in notes["STRM_E1_0020"]
    folder = os.path.join(app.root, "Projects", "Plates", "EP_1", "STRM_E1_0020")   # source: _bg
    assert "STRM_E1_0020.1001.exr" in os.listdir(folder)
    assert all(p["path"]["local_path"].startswith(app.root) for p in sg.db["PublishedFile"])
    assert len(panel_mod.started) == 1                         # ONE worker for the whole run
    cmd = panel_mod.started[0]
    spool = cmd[cmd.index("--spool") + 1]                       # jobs handed over as they were written
    jobs = [open(os.path.join(spool, n)).read() for n in sorted(os.listdir(spool)) if n.endswith(".add")]
    assert len(jobs) == 2 and all(os.path.isfile(j) for j in jobs)
    assert os.path.isfile(os.path.join(spool, "CLOSED"))

    report = json.load(open(os.path.join(os.path.dirname(panel._last_report), "ingest_report.json")))
    assert (report["summary"]["plates"], report["summary"]["ingested"]) == (3, 2)
    button(panel, "Open report").click()
    assert panel_mod.opened and "report: " in log_text(panel)

    job = panel_mod.review_job.read_job(jobs[0])
    job.update(state="failed", error="no licence")
    panel_mod.review_job.save_job(jobs[0], job)
    panel._poll_fast()
    assert any("FAILED: no licence" in n for n in column(panel, panel_mod, panel_mod.C_NOTES).values())
    button(panel, "Retry failed MOVs").click()
    assert len(panel_mod.started) == 2 and panel_mod.review_job.read_job(jobs[0])["state"] == "queued"
    button(panel, "Open MOV log").click()
    assert "job.render.log" in log_text(panel)


def test_full_hiero_export_path_hands_the_timeline_over(panel_mod, tmp_path, qapp, monkeypatch):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E3_0010")
    calls = {}
    monkeypatch.setattr(panel_mod.ingest_timeline, "build_sequences",
                        lambda items, log: (calls.setdefault("built", list(items)) and ["seq"], []))
    monkeypatch.setattr(panel_mod.ingest, "run_ingest", lambda app, seqs, items=None, options=None:
                        calls.setdefault("ran", seqs) and calls.setdefault("items", items) and True)
    app = FakeApp(tmp_path)
    app.settings["ingest_hiero_renders"] = True                # the old, all-Hiero export
    panel = open_panel(panel_mod, app)
    panel._fast_box.setChecked(False)
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    assert column(panel, panel_mod, panel_mod.C_MATCH) == {"STRM_E3_0010": "new shot + new sequence"}
    button(panel, "Ingest").click()
    assert calls["ran"] == ["seq"] and panel._running
    assert calls["items"][0].shot_status == "ip"
    panel._app.ingest_session = types.SimpleNamespace(
        results={"STRM_E3_0010": ("ok", "published")}, finalized=True)
    panel._poll_session()
    assert not panel._running
    assert "ok" in column(panel, panel_mod, panel_mod.C_NOTES)["STRM_E3_0010"]


def test_ingest_waits_for_every_qc_run(panel_mod, tmp_path, qapp):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_0010")
    panel = open_panel(panel_mod, FakeApp(tmp_path))
    panel._qc_pending, panel._qc_running = 1, True             # another QC still going
    panel.add_paths([str(plates)])
    wait(qapp, lambda: panel._qc_pending == 1)
    assert panel._qc_running
    button(panel, "Ingest").click()
    assert "plate QC is still running" in log_text(panel) and not panel._running


def test_replace_plates_and_keep_in_place(panel_mod, tmp_path, qapp):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_0010")
    app = FakeApp(tmp_path)
    folder = os.path.join(app.root, "Projects", "Plates", "EP_1", "STRM_E1_0010")
    os.makedirs(folder)
    for f in (1001, 1002):                                     # another plate is there already
        open(os.path.join(folder, "STRM_E1_0010.%04d.exr" % f), "wb").write(b"other")
    panel = open_panel(panel_mod, app)
    assert panel._keep.isEnabled() and not panel._replace.isChecked()
    panel._fast_box.setChecked(False)
    assert not panel._keep.isEnabled()                          # in place is a fast-ingest choice
    panel._fast_box.setChecked(True)
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    panel._dry_run.setChecked(True)
    button(panel, "Ingest").click()
    note = column(panel, panel_mod, panel_mod.C_NOTES)["STRM_E1_0010"]
    assert note.startswith("blocked: another plate is already at") and "Replace plates" in note
    panel._replace.setChecked(True)
    button(panel, "Ingest").click()
    note = column(panel, panel_mod, panel_mod.C_NOTES)["STRM_E1_0010"]
    assert note.startswith("dry run:") and "previous plate (2 frames) moved to _old/" in note
    panel._keep.setChecked(True)
    button(panel, "Ingest").click()
    assert "plate in place" in column(panel, panel_mod, panel_mod.C_NOTES)["STRM_E1_0010"]
    panel._keep.setChecked(False)
    panel._dry_run.setChecked(False)
    button(panel, "Ingest").click()
    wait(qapp, lambda: panel._fast["done"])
    panel._poll_fast()
    assert len(os.listdir(os.path.join(folder, "_old"))) == 1
    assert len([f for f in os.listdir(folder) if f.endswith(".exr")]) == 10
    assert "replace_plates" not in MemPrefs.store                # never remembered


def test_hiero_export_path_moves_or_stops_on_plates_already_there(panel_mod, tmp_path, qapp, monkeypatch):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_0010")
    app = FakeApp(tmp_path)
    app.settings["ingest_hiero_renders"] = True
    folder = os.path.join(app.root, "Projects", "Plates", "EP_1", "STRM_E1_0010")
    os.makedirs(folder)
    open(os.path.join(folder, "STRM_E1_0010.1001.exr"), "wb").write(b"other")
    calls = {}
    monkeypatch.setattr(panel_mod.ingest_timeline, "build_sequences",
                        lambda items, log: (calls.setdefault("built", list(items)) and ["seq"], []))
    monkeypatch.setattr(panel_mod.ingest, "run_ingest",
                        lambda app, seqs, items=None, options=None: calls.setdefault("ran", seqs) and True)
    panel = open_panel(panel_mod, app)
    panel._fast_box.setChecked(False)
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    button(panel, "Ingest").click()
    assert "ran" not in calls
    assert column(panel, panel_mod, panel_mod.C_NOTES)["STRM_E1_0010"].startswith(
        "blocked: another plate is already at")
    panel._replace.setChecked(True)
    button(panel, "Ingest").click()
    assert calls["ran"] == ["seq"]
    assert os.listdir(folder) == ["_old"] and "previous plate moved to" in log_text(panel)


def _row_of_shot(panel, mod, shot):
    for row in range(panel._table.rowCount()):
        cell = panel._table.item(row, mod.C_SHOT)
        if cell is not None and cell.text() == shot:
            return row
    raise AssertionError("no row for %s" % shot)


def test_typed_sequence_is_conformed_like_a_sheet(panel_mod, tmp_path, qapp):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E3_0214")
    panel = open_panel(panel_mod, FakeApp(tmp_path))
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    row = _row_of_shot(panel, panel_mod, "STRM_E3_0214")
    panel._table.item(row, panel_mod.C_SEQ).setText("ep3")      # an artist types a loose spelling
    qapp.processEvents()
    assert panel._items[0].sequence_code == "EP_3"


def test_edited_scope_reaches_the_slate_and_the_hiero_export(panel_mod, tmp_path, qapp, monkeypatch):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_0010")
    sheet = tmp_path / "shots.csv"
    with open(str(sheet), "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["Shot", "EXR Path", "Scope of Work", "Shoot Location"])
        w.writerow(["STRM_E1_0010", str(plates / "EP_1" / "STRM_E1_0010"), "Remove rig", "Rooftop"])
    app = FakeApp(tmp_path)
    app.settings["ingest_hiero_renders"] = True
    panel = open_panel(panel_mod, app)
    mime = QtCore.QMimeData()
    mime.setUrls([QtCore.QUrl.fromLocalFile(str(sheet))])
    panel.dropEvent(types.SimpleNamespace(mimeData=lambda: mime))
    wait_qc(qapp, panel)
    assert column(panel, panel_mod, panel_mod.C_SHOT) == {"STRM_E1_0010": "STRM_E1_0010"} or \
        list(column(panel, panel_mod, panel_mod.C_SHOT)) == ["STRM_E1_0010"]
    row = _row_of_shot(panel, panel_mod, "STRM_E1_0010")
    panel._table.item(row, panel_mod.C_SCOPE).setText("Remove rig and wires")   # artist corrects it
    qapp.processEvents()

    # Fast off: the Hiero export's Shot updater gets the edited scope
    monkeypatch.setattr(panel_mod.ingest_timeline, "build_sequences", lambda items, log: (["seq"], []))
    monkeypatch.setattr(panel_mod.ingest, "run_ingest", lambda *a, **k: True)
    panel_mod.ingest_options.PENDING_SHOT_TEXT.clear()
    panel._fast_box.setChecked(False)
    button(panel, "Ingest").click()
    assert "Scope of Work / Description of 1 shot(s) go to ShotGrid with the Hiero export" in log_text(panel)
    assert panel_mod.ingest_options.shot_text_for("STRM_E1_0010") == {"scope": "Remove rig and wires"}
    panel._running = False
    panel._go.setEnabled(True)

    panel._fast_box.setChecked(True)                           # fast: ShotGrid and slate agree
    button(panel, "Ingest").click()
    wait(qapp, lambda: panel._fast["done"])
    panel._poll_fast()
    shot = app.shotgun.db["Shot"][0]
    assert shot["description"] == "Remove rig and wires"       # this FakeApp keeps review_scope_field: description
    job = started_jobs(panel_mod.started[-1])[0]
    slate = panel_mod.review_job.read_job(job)["slate"]
    assert slate["SCOPE"] == "Remove rig and wires"
    assert slate["SHOOT_LOCATION"] == "Rooftop"                # a slate extra, not the plate column


def test_rerender_button_makes_the_mov_again_with_the_scope_production_wrote_later(
        panel_mod, tmp_path, qapp):
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E1_0010")
    app = FakeApp(tmp_path)
    app.settings["review_scope_field"] = "sg_scope_of_work"
    panel = open_panel(panel_mod, app)
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    button(panel, "Ingest").click()
    wait(qapp, lambda: panel._fast["done"])
    panel._poll_fast()
    assert len(panel_mod.started) == 1
    job_path = started_jobs(panel_mod.started[0])[0]
    assert not panel_mod.review_job.read_job(job_path)["slate"].get("SCOPE")

    app.shotgun.db["Shot"][0]["sg_scope_of_work"] = "Remove the rig, keep the actor"   # written in the web app
    button(panel, "Re-render MOVs").click()
    wait(qapp, lambda: "Re-render MOVs: 1 MOV(s) rendering" in log_text(panel))
    wait(qapp, lambda: panel._rerender_button.isEnabled())
    assert len(panel_mod.started) == 2 and panel_mod.started[1][-1] == job_path
    slate = panel_mod.review_job.read_job(job_path)["slate"]
    assert slate["SCOPE"] == "Remove the rig, keep the actor"
    assert app.shotgun.db["Version"] and len(app.shotgun.db["Version"]) == 1   # no new Version


def test_rerender_button_with_nothing_loaded_says_what_to_do(panel_mod, tmp_path, qapp):
    panel = open_panel(panel_mod, FakeApp(tmp_path))
    button(panel, "Re-render MOVs").click()
    assert "load or highlight the shots" in log_text(panel) and panel._rerender_button.isEnabled()


def test_hiero_path_runs_the_export_and_the_engine_at_the_same_time(panel_mod, tmp_path, qapp, monkeypatch):
    """Fast ingest unticked (ingest_hiero_renders off): the timeline is built,
    the engine makes the Shots, then the Hiero export WITHOUT its MOV / plate
    copy tasks starts while the engine makes Versions, MOVs and plate copies."""
    plates = tmp_path / "plates"
    _plate(plates, "STRM_E3_0010")
    _plate(plates, "STRM_E3_0020")
    app = FakeApp(tmp_path)
    calls = {}
    monkeypatch.setattr(panel_mod.ingest_timeline, "build_sequences",
                        lambda items, log: (calls.setdefault("built", [i.shot_code for i in items]) and ["seq"], []))

    def run_ingest(app_, seqs, items=None, options=None, scripts_only=False):
        calls["ran"] = (seqs, scripts_only, sorted(s["code"] for s in app.shotgun.db["Shot"]))
        return True

    monkeypatch.setattr(panel_mod.ingest, "run_ingest", run_ingest)
    panel = open_panel(panel_mod, app)
    panel._fast_box.setChecked(False)
    panel.add_paths([str(plates)])
    wait_qc(qapp, panel)
    button(panel, "Ingest").click()
    assert calls["built"] == ["STRM_E3_0010", "STRM_E3_0020"]
    wait(qapp, lambda: panel._fast["done"])
    panel._poll_fast()
    seqs, scripts_only, shots_then = calls["ran"]
    assert seqs == ["seq"] and scripts_only is True
    assert shots_then == ["STRM_E3_0010", "STRM_E3_0020"]        # never before the Shots exist
    sg = app.shotgun
    assert len(sg.db["Version"]) == 2 and len(sg.db["PublishedFile"]) == 2
    assert sg.db["Cut"] == []                                     # the Hiero export makes the Cut
    assert len(started_jobs(panel_mod.started[0])) == 2            # MOVs streamed to one worker
    assert "Hiero export (Shots, comp scripts, Cut) started" in log_text(panel)


def test_hiero_export_waits_until_the_shots_exist(panel_mod, tmp_path, qapp, monkeypatch):
    """Started from the poll (main thread) only once the engine says the
    Shots are made: an earlier start would let Hiero create duplicates."""
    started = []
    monkeypatch.setattr(panel_mod.ingest, "run_ingest",
                        lambda app, seqs, items=None, options=None, scripts_only=False: started.append(seqs) or True)
    panel = open_panel(panel_mod, FakeApp(tmp_path))
    panel._todo = []
    panel._fast = {"done": False, "jobs": {}, "message": None, "started": time.time(),
                   "hiero": ["seq"], "options": None, "shots_ready": False, "hiero_started": False}
    panel._poll_fast()
    assert started == []
    panel._fast["shots_ready"] = True
    panel._poll_fast()
    panel._poll_fast()
    assert started == [["seq"]]                                    # once
