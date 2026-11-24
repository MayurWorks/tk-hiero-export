"""Headless ingest end to end: sx-ingest run / watch / qc / cut on real
(tiny) EXR plates, a shot sheet and an EDL, against a fake ShotGrid and a
fake Toolkit - everything between them is the real code."""
import csv
import importlib
import json
import os
import sys
import time
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
sys.path.insert(0, HERE)
from exr_fixture import write_sequence  # noqa: E402
from test_fast_ingest import FakeSG, FakeTK, FakeTemplate, MovTemplate, PlateTemplate  # noqa: E402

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


def jobs_of(cmd):
    """The job files of one started review worker: on its command line, or
    streamed into its spool folder (one *.add file per job)."""
    if "--spool" in cmd:
        spool = cmd[cmd.index("--spool") + 1]
        return [open(os.path.join(spool, n)).read() for n in sorted(os.listdir(spool)) if n.endswith(".add")]
    return [a for a in cmd if a.endswith(".job.json")]


@pytest.fixture
def cli(monkeypatch):
    if PKG not in sys.path:
        sys.path.insert(0, PKG)
    for name in ("sx_ingest", "ingest_service", "fast_ingest", "plate_publish", "review_dispatch"):
        sys.modules.pop(name, None)
    mod = importlib.import_module("sx_ingest")
    fi = sys.modules["fast_ingest"]

    def publish(sgtk, tk, sg, context, pattern, number, ptype, logger=None):
        for row in sg.db["PublishedFile"]:
            if row["code"] == pattern:
                return row
        return sg.create("PublishedFile", {"entity": context.entity, "path": {"local_path": pattern},
                                           "version_number": number, "code": pattern})

    monkeypatch.setattr(fi.pp, "register_plate_publish", publish)
    started = []
    monkeypatch.setattr(sys.modules["review_dispatch"].Dispatch, "start_local",
                        lambda self, cmd, log: started.append(cmd))
    mod.started = started
    return mod


class Session(object):
    def __init__(self, sg, root):
        self.sg = sg
        self.root = str(root)
        self.tk = FakeTK(sg)
        self.tk.roots = {}
        self.project = {"type": "Project", "id": 93, "name": "storm"}
        self.core = "/core/python"
        self.sgtk = types.SimpleNamespace()
        self.settings = {
            "exr_plate_published_file_type": "Plate", "default_task_filter": "[]",
            "default_task_template": "", "ingest_create_cut": True, "review_scope_field": "description",
            "review_submitting_for": "Plate ingest", "review_burnins": True,
            "review_ocio_config": "aces_1.2", "review_read_colorspace": "ACES - ACEScg",
            "review_write_colorspace": "Output - Rec.709", "review_render_on": "local",
            "review_workers": 2, "review_nuke": "/apps/Nuke15.2", "review_nuke_args": "-t",
            "ingest_qc": True, "ingest_expected_first_frame": 1001, "ingest_default_handles": 0,
            "ingest_allow_new_shots": True, "ingest_plate_extension": "exr",
            "ingest_shot_pattern": r"^[A-Z0-9]+_[A-Z0-9]+_\d{4}$",
            "ingest_sequence_pattern": r"^[A-Za-z0-9]+(_[A-Za-z0-9]+)*$",
            "ingest_sequence_rules": None, "ingest_strip_suffix": None, "ingest_edit_fps": 24.0,
        }
        self.closed = False

    def get_setting(self, name, default=None):
        value = self.settings.get(name, default)
        return default if value is None else value

    def get_template(self, name):
        return {"template_copy_path": PlateTemplate(self.root),
                "template_plate_path": MovTemplate(self.root)}.get(name, FakeTemplate())

    def human_user(self):
        return {"type": "HumanUser", "id": 88, "name": "Open Slate"}

    def serialized_user(self):
        return "SERIAL"

    def close(self):
        self.closed = True


def _plates(root):
    def tc(f):
        return (1, 0, 9, 16) if f == 1001 else None  # 8 frames before the EDL source in

    write_sequence(str(root / "EP_1" / "STRM_E1_0010"), "STRM_E1_0010", 1001, 1080, timecode=tc,
                   fps=24, fill=lambda f: bytes([f % 251]))
    write_sequence(str(root / "EP_1" / "STRM_E1_0020"), "STRM_E1_0020_bg", 1001, 1040,
                   fps=24, fill=lambda f: bytes([f % 251]))
    write_sequence(str(root / "EP_1" / "STRM_E1_0030"), "STRM_E1_0030", 1001, 1040, fps=24,
                   truncate_by=lambda f: 150 if f == 1020 else 0, fill=lambda f: bytes([f % 251]))


def _sheet(path, root):
    with open(path, "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["Shot", "Plate", "Scope of Work", "Submitting For", "Status", "Vendor"])
        w.writerow(["STRM_E1_0010", str(root / "EP_1" / "STRM_E1_0010"), "Remove rig", "WIP", "", "SlateX"])
        w.writerow(["STRM_E1_0030", str(root / "EP_1" / "STRM_E1_0030"), "Sky", "WIP", "", "SlateX"])
    return str(path)


def test_run_sheet_plus_edl_with_qc_cut_and_report(cli, tmp_path):
    plates = tmp_path / "plates"
    _plates(plates)
    sheet = _sheet(tmp_path / "shots.csv", plates)
    edl = tmp_path / "cut.edl"
    edl.write_text(EDL)
    sg = FakeSG()
    sg.db["Sequence"] = []
    session = Session(sg, tmp_path / "jobs")
    report = tmp_path / "report"
    code = cli.main(["run", "--project", "storm", "--sheet", sheet, "--cut", str(edl),
                     "--plate-root", str(plates), "--report", str(report), "--handles", "4"],
                    connect=lambda: session)
    assert code == 2 and session.closed                       # 0030 failed QC
    data = json.load(open(report / "ingest_report.json"))
    s = data["summary"]
    assert (s["plates"], s["ingested"], s["failed"], s["qc_errors"]) == (3, 2, 1, 1)
    rows = dict((r["shot"], r) for r in data["rows"])
    assert rows["STRM_E1_0030"]["ok"] is False and "cut short" in rows["STRM_E1_0030"]["result"]
    assert rows["STRM_E1_0010"]["cut"]["method"] == "timecode"
    assert (rows["STRM_E1_0010"]["cut"]["cut_in"], rows["STRM_E1_0010"]["cut"]["cut_out"]) == (1009, 1076)
    assert rows["STRM_E1_0020"]["source"] == "found for cut.edl"
    assert rows["STRM_E1_0020"]["cut"]["method"] == "handles" and rows["STRM_E1_0020"]["cut"]["cut_in"] == 1005
    assert [e["shot"] for e in data["unmatched_events"]] == ["STRM_E1_0040"]
    shots = dict((x["code"], x) for x in sg.db["Shot"])
    assert sorted(shots) == ["STRM_E1_0010", "STRM_E1_0020"]
    assert shots["STRM_E1_0010"]["sg_cut_order"] == 1 and shots["STRM_E1_0010"]["description"] == "Remove rig"
    assert [s["code"] for s in sg.db["Sequence"]] == ["EP_1"]
    cut = sg.db["Cut"][0]
    assert "cut.edl" in cut["code"]
    assert [c["code"] for c in sg.db["CutItem"]] == ["STRM_E1_0010", "STRM_E1_0020"]
    cmd = cli.started[0]                                         # one worker, jobs streamed to its spool
    spool = cmd[cmd.index("--spool") + 1]
    assert len(cli.started) == 1 and len([n for n in os.listdir(spool) if n.endswith(".add")]) == 2
    assert os.path.isfile(os.path.join(spool, "CLOSED"))
    html = open(report / "ingest_report.html").read()
    assert "In the cut, but no plate here" in html and "cut short" in html
    # plates copied into the project under the shot's own name (the source was STRM_E1_0020_bg)
    folder = tmp_path / "jobs" / "Projects" / "Plates" / "EP_1" / "STRM_E1_0020"
    assert sorted(p.name for p in folder.glob("*.exr"))[:2] == ["STRM_E1_0020.1001.exr",
                                                               "STRM_E1_0020.1002.exr"]
    assert sorted(p["path"]["local_path"] for p in sg.db["PublishedFile"]) == [
        str(tmp_path / "jobs" / "Projects" / "Plates" / "EP_1" / s / (s + ".%04d.exr"))
        for s in ("STRM_E1_0010", "STRM_E1_0020")]


def test_in_place_publishes_the_plates_where_they_are(cli, tmp_path):
    plates = tmp_path / "plates"
    _plates(plates)
    sg = FakeSG()
    session = Session(sg, tmp_path / "jobs")
    code = cli.main(["run", "--project", "storm", "--plates", str(plates / "EP_1" / "STRM_E1_0020"),
                     "--in-place", "--report", str(tmp_path / "r")], connect=lambda: session)
    assert code == 0
    assert sg.db["PublishedFile"][0]["path"]["local_path"] == \
        str(plates / "EP_1" / "STRM_E1_0020" / "STRM_E1_0020_bg.%04d.exr")
    assert not list((tmp_path / "jobs").rglob("*.exr"))                      # nothing copied


def test_dry_run_changes_nothing(cli, tmp_path):
    plates = tmp_path / "plates"
    _plates(plates)
    sg = FakeSG()
    session = Session(sg, tmp_path / "jobs")
    code = cli.main(["run", "--project", "storm", "--plates", str(plates / "EP_1" / "STRM_E1_0010"),
                     "--dry-run", "--report", str(tmp_path / "r")], connect=lambda: session)
    assert code == 0 and sg.db["Shot"] == [] and cli.started == []
    data = json.load(open(tmp_path / "r" / "ingest_report.json"))
    assert data["dry_run"] and data["rows"][0]["result"].startswith("dry run: create Shot STRM_E1_0010")


def test_watch_once_files_jobs_with_reports(cli, tmp_path):
    plates = tmp_path / "plates"
    _plates(plates)
    drop = tmp_path / "drop"
    drop.mkdir()
    _sheet(drop / "batch.csv", plates)
    (drop / "batch.edl").write_text(EDL)
    good = drop / "good.csv"
    with open(good, "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["Shot", "Plate"])
        w.writerow(["STRM_E1_0020", str(plates / "EP_1" / "STRM_E1_0020")])
    (drop / "notes.txt").write_text("ignored")
    old = time.time() - 120
    for p in drop.iterdir():
        os.utime(p, (old, old))
    sg = FakeSG()
    sessions = []

    def connect():
        sessions.append(Session(sg, tmp_path / "jobs"))
        return sessions[-1]

    code = cli.main(["watch", str(drop), "--project", "storm", "--once", "--settle", "5"],
                    connect=connect)
    assert code == 0 and len(sessions) == 1                       # one login for both jobs
    failed = os.listdir(drop / "_failed")
    done = os.listdir(drop / "_done")
    assert len(failed) == 1 and failed[0].endswith("_batch")     # QC failure inside
    assert len(done) == 1 and done[0].endswith("_good")
    job = drop / "_failed" / failed[0]
    assert sorted(os.listdir(job)) == ["batch.csv", "batch.edl", "ingest_report.html", "ingest_report.json"]
    assert os.listdir(drop / "_processing") == [] and (drop / "notes.txt").exists()
    assert not (drop / ".sx_ingest.lock").exists()


def test_watch_skips_files_still_being_written(cli, tmp_path):
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "fresh.csv").write_text("Shot,Plate\n")
    code = cli.main(["watch", str(drop), "--project", "storm", "--once", "--settle", "60"],
                    connect=lambda: pytest.fail("nothing should run"))
    assert code == 0 and (drop / "fresh.csv").exists()


def test_qc_and_cut_commands_need_no_shotgrid(cli, tmp_path, capsys):
    plates = tmp_path / "plates"
    _plates(plates)
    assert cli.main(["qc", str(plates / "EP_1" / "STRM_E1_0010")]) == 0
    assert cli.main(["qc", str(plates / "EP_1" / "STRM_E1_0030"), "--json"]) == 1
    out = capsys.readouterr().out
    assert '"summary": "FAIL: 1 frame(s) cut short' in out
    edl = tmp_path / "cut.edl"
    edl.write_text(EDL)
    assert cli.main(["cut", str(edl)]) == 0
    out = capsys.readouterr().out
    assert "STRM_E1_0020" in out and "4 events" in out


def test_headless_bootstrap_with_fake_toolkit(tmp_path, monkeypatch):
    """headless.bootstrap: core discovery, script-key login, project lookup,
    engine bootstrap, settings from the environment over info.yml defaults."""
    core = tmp_path / "core" / "python"
    (core / "sgtk").mkdir(parents=True)
    (core / "sgtk" / "__init__.py").write_text('''
calls = []
class _SG(object):
    def find(self, et, filters, fields=None):
        if filters[0][0] == "name" and filters[0][2] == "storm":
            return [{"type": "Project", "id": 93, "name": "storm"}]
        return []
    def find_one(self, *a, **k):
        return None
    def schema_field_read(self, et):
        return {"name": {}, "tank_name": {}}
class _User(object):
    def create_sg_connection(self):
        return _SG()
class _Auth(object):
    def create_script_user(self, api_script, api_key, host, http_proxy=None):
        calls.append(("script", api_script, host))
        return _User()
    def get_user(self):
        return _User()
class authentication(object):
    ShotgunAuthenticator = _Auth
    @staticmethod
    def serialize_user(u):
        return "SER"
def set_authenticated_user(u):
    calls.append("set")
class _Env(object):
    def get_app_settings(self, engine, app):
        assert (engine, app) == ("tk-nuke", "tk-hiero-export")
        return {"review_workers": 7, "template_plate_path": "hiero_plate_path", "location": {}}
class _PC(object):
    def get_environment(self, name, ctx):
        assert name == "project"
        return _Env()
class _TK(object):
    pipeline_configuration = _PC()
    templates = {"hiero_plate_path": "TEMPLATE"}
    shotgun = _SG()
    def context_from_entity(self, et, eid):
        return "ctx"
class _Engine(object):
    sgtk = _TK()
    def destroy(self):
        calls.append("destroyed")
class _Manager(object):
    def __init__(self, user):
        self.plugin_id = None
    def bootstrap_engine(self, name, entity):
        calls.append(("engine", name, entity["id"], self.plugin_id))
        return _Engine()
class bootstrap(object):
    ToolkitManager = _Manager
''')
    env = tmp_path / "sg.env"
    env.write_text("SHOTGRID_URL=https://osvfx.shotgrid.autodesk.com\nSCRIPT_NAME=ingest\nSHOTGRID_API_KEY=k\n")
    if PKG not in sys.path:
        sys.path.insert(0, PKG)
    sys.modules.pop("headless", None)
    sys.modules.pop("sgtk", None)
    headless = importlib.import_module("headless")
    try:
        session = headless.bootstrap("storm", sg_env=str(env), core=str(core), log=lambda m: None)
        sgtk = sys.modules["sgtk"]
        assert ("script", "ingest", "https://osvfx.shotgrid.autodesk.com") in sgtk.calls
        assert ("engine", "tk-shell", 93, "basic.shell") in sgtk.calls
        assert session.project == {"type": "Project", "id": 93, "name": "storm"}
        assert session.get_setting("review_workers") == 7               # from the environment
        assert session.get_setting("review_render_on") == "auto"        # info.yml default
        assert session.get_template("template_plate_path") == "TEMPLATE"
        assert session.serialized_user() == "SER" and session.core == str(core)
        session.close()
        assert "destroyed" in sgtk.calls
        with pytest.raises(headless.HeadlessError):
            headless.find_core(str(tmp_path / "nope"))
    finally:
        sys.modules.pop("sgtk", None)
        sys.path.remove(str(core))


def test_info_defaults_without_pyyaml_match_pyyaml():
    if PKG not in sys.path:
        sys.path.insert(0, PKG)
    sys.modules.pop("headless", None)
    headless = importlib.import_module("headless")
    full = headless.info_defaults()
    mini = headless._scalar_defaults(open(headless.INFO_YML).read())
    assert set(full) == set(mini)
    for key, value in full.items():
        if not isinstance(value, (list, dict)):
            assert mini[key] == value, key


def test_old_configuration_still_gets_shot_named_plates(cli, tmp_path):
    """tk-hiero-export deployed before the configuration: template_copy_path
    and template_plate_path still name the p<version> templates. Plates go to
    shot_plate anyway, the MOV to mov/HD/<Shot>.mov under the project."""
    class Old(object):
        keys = {"Sequence": None, "Shot": None, "version": None, "SEQ": None}

        def apply_fields(self, fields):
            raise KeyError("version")

    plates = tmp_path / "plates"
    _plates(plates)
    sg = FakeSG()
    session = Session(sg, tmp_path / "jobs")
    session.get_template = lambda name: Old()
    session.tk.templates = {"shot_plate": PlateTemplate(str(tmp_path / "jobs"))}
    session.tk.project_path = str(tmp_path / "jobs")
    code = cli.main(["run", "--project", "storm", "--plates", str(plates / "EP_1" / "STRM_E1_0020"),
                     "--report", str(tmp_path / "r")], connect=lambda: session)
    assert code == 0
    folder = tmp_path / "jobs" / "Projects" / "Plates" / "EP_1" / "STRM_E1_0020"
    assert (folder / "STRM_E1_0020.1001.exr").is_file()
    assert sg.db["Version"][0]["code"] == "STRM_E1_0020"
    assert sg.db["Version"][0]["sg_path_to_movie"] == str(folder / "mov" / "HD" / "STRM_E1_0020.mov")
