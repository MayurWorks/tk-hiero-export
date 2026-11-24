"""Fast ingest: ShotGrid records in batches, plates in place, review MOV jobs
(Nuke script with a slate frame), the background worker and the dispatch."""
import importlib
import os
import subprocess
import sys
import types

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_fast")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_fast", pkg)
    yield types.SimpleNamespace(
        fast=importlib.import_module("tkhe_fast.fast_ingest"),
        plan=importlib.import_module("tkhe_fast.ingest_plan"),
        job=importlib.import_module("tkhe_fast.review_job"),
        worker=importlib.import_module("tkhe_fast.review_worker"),
        dispatch=importlib.import_module("tkhe_fast.review_dispatch"),
        render=importlib.import_module("tkhe_fast.render_review"),
    )
    for n in [n for n in sys.modules if n.startswith("tkhe_fast")]:
        del sys.modules[n]


# -- fakes ---------------------------------------------------------------------------
class FakeSG(object):
    def __init__(self):
        self.db = {"Sequence": [{"type": "Sequence", "id": 1, "code": "EP_6"}],
                   "Shot": [], "Version": [], "PublishedFile": [], "Task": [],
                   "TaskTemplate": [{"type": "TaskTemplate", "id": 7, "code": "Comp"}],
                   "Cut": [], "CutItem": []}
        self.calls = []
        self._next = 1000
        self.schema = {}

    def schema_field_read(self, entity_type):
        if entity_type not in self.schema:
            raise RuntimeError("schema not faked")
        return dict((f, {}) for f in self.schema[entity_type])

    def _match(self, row, flt):
        field, op, value = flt
        if "." in field:
            return True
        have = row.get(field)
        if op == "is":
            if isinstance(value, dict):
                return isinstance(have, dict) and have.get("id") == value.get("id")
            return have == value
        if op == "in":
            if value and isinstance(value[0], dict):
                return isinstance(have, dict) and have.get("id") in [v["id"] for v in value]
            return have in value
        raise AssertionError(op)

    def find(self, entity_type, filters, fields=None, **kw):
        self.calls.append(("find", entity_type))
        return [dict(r) for r in self.db[entity_type]
                if all(self._match(r, f) for f in filters if f[0] != "project")]

    def find_one(self, entity_type, filters, fields=None, **kw):
        rows = self.find(entity_type, filters, fields)
        return rows[0] if rows else None

    def create(self, entity_type, data, return_fields=None):
        self.calls.append(("create", entity_type))
        self._next += 1
        row = dict(data, type=entity_type, id=self._next)
        if entity_type == "Shot" and isinstance(row.get("sg_sequence"), dict):
            seq = [s for s in self.db["Sequence"] if s["id"] == row["sg_sequence"]["id"]][0]
            row["sg_sequence"] = dict(row["sg_sequence"], name=seq["code"])
        self.db[entity_type].append(row)
        return dict(row)

    def update(self, entity_type, entity_id, data):
        self.calls.append(("update", entity_type))
        for row in self.db[entity_type]:
            if row["id"] == entity_id:
                row.update(data)
                return dict(row)

    def batch(self, requests):
        self.calls.append(("batch", len(requests)))
        out = []
        for r in requests:
            if r["request_type"] == "create":
                out.append(self.create(r["entity_type"], r["data"]))
            else:
                out.append(self.update(r["entity_type"], r["entity_id"], r["data"]))
        return out


class FakeTemplate(object):
    def apply_fields(self, fields):
        return "/jobs/str/Projects/Plates/%(Sequence)s/%(Shot)s/p%(version)03d/ref/" \
               "STR_sc%(Sequence)s_%(Shot)s_reference_p%(version)03d.mov" % fields


class PlateTemplate(object):
    """Like shot_plate: Projects/Plates/{Sequence}/{Shot}/{Shot}.{SEQ}.exr"""
    keys = {"Sequence": None, "Shot": None, "SEQ": None}

    def __init__(self, root):
        self.root = root

    def apply_fields(self, fields):
        frame = "%04d" if fields["SEQ"] == "FORMAT: %d" else "%04d" % fields["SEQ"]
        return os.path.join(self.root, "Projects", "Plates", fields["Sequence"], fields["Shot"],
                            "%s.%s.exr" % (fields["Shot"], frame))


class MovTemplate(object):
    """Like hiero_plate_path: Projects/Plates/{Sequence}/{Shot}/mov/HD/{Shot}.mov"""

    def __init__(self, root):
        self.root = root

    def apply_fields(self, fields):
        return os.path.join(self.root, "Projects", "Plates", fields["Sequence"], fields["Shot"],
                            "mov", "HD", "%s.mov" % fields["Shot"])


class FakeTK(object):
    def __init__(self, sg, fail_batch=False, bad=()):
        self.sg, self.folder_calls, self.fail_batch, self.bad = sg, [], fail_batch, set(bad)

    def create_filesystem_structure(self, entity_type, ids):
        self.folder_calls.append(ids)
        if isinstance(ids, list) and self.fail_batch:
            raise RuntimeError("one shot is bad")
        if not isinstance(ids, list) and ids in self.bad:
            raise RuntimeError("already associated with Shot X (id 1)")

    def context_from_entity(self, entity_type, entity_id):
        shot = [s for s in self.sg.db["Shot"] if s["id"] == entity_id][0]

        class Ctx(object):
            entity = {"type": "Shot", "id": entity_id}

            def as_template_fields(self, template):
                return {"Sequence": shot["sg_sequence"]["name"], "Shot": shot["code"]}

        return Ctx()


def _item(mods, tmp_path, shot, seq="EP_6", first=1001, last=1085, status=None, template=None):
    folder = tmp_path / "plates" / shot
    seq_obj = types.SimpleNamespace(pattern=str(folder / (shot + ".%04d.exr")),
                                    first=first, last=last, count=last - first + 1)
    it = mods.plan.PlanItem(seq_obj)
    it.shot_code, it.sequence_code = shot, seq
    it.status = mods.plan.NEW_SHOT
    it.shot_status, it.task_template = status, template
    it.header = {"width": 4096, "height": 2160, "fps": 24.0}
    return it


@pytest.fixture
def run(mods, tmp_path, monkeypatch):
    def publish(sgtk, tk, sg, context, pattern, number, ptype, logger=None):
        if "BROKEN" in pattern:
            return None
        for row in sg.db["PublishedFile"]:  # like the real one: no duplicates
            if row["code"] == pattern and row["version_number"] == number:
                return row
        return sg.create("PublishedFile", {"entity": context.entity, "path": {
            "local_path": pattern}, "version_number": number, "code": pattern})

    monkeypatch.setattr(mods.fast.pp, "register_plate_publish", publish)

    def go(items, sg=None, tk=None, run_kwargs=None, **config):
        sg = sg or FakeSG()
        tk = tk or FakeTK(sg)
        cfg = {"plate_type": "Plate", "mov_template": FakeTemplate(),
               "submitting_for": "Plate ingest", "artist": "Open Slate",
               "scope_field": "description",
               "review": {"ocio_config": "aces_1.2", "read_colorspace": "ACES - ACEScg",
                          "write_colorspace": "Output - Rec.709"}}
        cfg.update(config)
        engine = mods.fast.FastIngest(sg, tk, None, {"type": "Project", "id": 93, "name": "storm"},
                                      cfg, user={"type": "HumanUser", "id": 88, "name": "Open Slate"})
        return engine.run(items, **(run_kwargs or {})), sg, tk

    return go


# -- fast_ingest ----------------------------------------------------------------------
def test_cut_fields_handles_inside_the_plate(mods):
    f = mods.fast.cut_fields(1001, 1085, 8)
    assert (f["sg_head_in"], f["sg_cut_in"], f["sg_cut_out"], f["sg_tail_out"]) == (1001, 1009, 1077, 1085)
    assert f["sg_cut_duration"] == 69 and f["sg_working_duration"] == 85
    assert mods.fast.cut_fields(1001, 1010, 8)["sg_cut_in"] == 1001  # too short for handles


def test_new_shots_are_made_in_batches_with_folders_in_one_call(mods, tmp_path, run):
    items = [_item(mods, tmp_path, "STRM_E6_1450", status="rdy", template="Comp"),
             _item(mods, tmp_path, "STRM_E6_1460"),
             _item(mods, tmp_path, "STRM_E6_1470", seq="EP_7")]
    results, sg, tk = run(items, handles=8, cut_type="Ingest")
    assert all(r.ok for r in results), [r.message for r in results]
    shots = dict((s["code"], s) for s in sg.db["Shot"])
    assert shots["STRM_E6_1450"]["sg_status_list"] == "rdy"
    assert shots["STRM_E6_1450"]["task_template"]["id"] == 7
    assert shots["STRM_E6_1450"]["sg_cut_in"] == 1009
    assert [s["code"] for s in sg.db["Sequence"]] == ["EP_6", "EP_7"]
    assert len(tk.folder_calls) == 1 and len(tk.folder_calls[0]) == 3
    assert ("batch", 3) in sg.calls  # the three Shots in one request
    version = [v for v in sg.db["Version"] if v["entity"]["id"] == shots["STRM_E6_1450"]["id"]][0]
    assert version["sg_path_to_frames"].endswith("STRM_E6_1450.%04d.exr")
    assert version["sg_movie_has_slate"] and version["user"]["id"] == 88
    assert version["code"] == "STR_scEP_6_STRM_E6_1450_reference_p001"
    plate = [p for p in sg.db["PublishedFile"] if p["entity"]["id"] == shots["STRM_E6_1450"]["id"]][0]
    assert plate["version"]["id"] == version["id"]
    assert version["published_files"] == [{"type": "PublishedFile", "id": plate["id"]}]
    assert len(sg.db["Cut"]) == 2 and sg.db["Cut"][0]["sg_cut_type"] == "Ingest"
    items_ep6 = [c for c in sg.db["CutItem"] if c["cut"]["id"] == sg.db["Cut"][0]["id"]]
    assert [(c["edit_in"], c["edit_out"]) for c in items_ep6] == [(1, 69), (70, 138)]


def test_job_carries_the_slate_and_render_settings(mods, tmp_path, run):
    item = _item(mods, tmp_path, "STRM_E6_1450")
    item.slate = {"EPISODE": "106", "VENDOR": "OpenSlate", "SUBMITTING_FOR": "WIP",
                  "FRAMES": "bogus"}
    results, sg, tk = run([item], handles=8, core="/core/python")
    job = mods.job.read_job(results[0].job)
    assert job["state"] == "queued" and job["slate_frame"] == 1000
    assert job["core"] == "/core/python" and job["burnins"] is True
    assert job["thumbnail"].endswith("_reference_p001_thumb.jpg")
    slate = job["slate"]
    assert slate["SHOW"] == "storm" and slate["EPISODE"] == "106" and slate["VENDOR"] == "OpenSlate"
    assert slate["SUBMITTING_FOR"] == "WIP"            # the sheet wins over the default
    assert slate["FRAMES"] == "1001 - 1085"            # facts come from the files
    assert slate["CUT"] == "1009 - 1077" and slate["HANDLES"] == "8"
    assert slate["RESOLUTION"] == "4096x2160" and slate["ARTIST"] == "Open Slate"


def test_existing_shot_keeps_its_cut_and_rerun_reuses_the_version(mods, tmp_path, run):
    sg = FakeSG()
    sg.db["Shot"].append({"type": "Shot", "id": 5, "code": "STRM_E6_1450", "sg_cut_in": 1010,
                          "sg_cut_out": 1050, "description": "Remove rig",
                          "sg_sequence": {"type": "Sequence", "id": 1, "name": "EP_6"}})
    item = _item(mods, tmp_path, "STRM_E6_1450")
    results, sg, tk = run([item], sg=sg)
    assert results[0].ok and not results[0].created
    assert sg.db["Shot"][0]["sg_cut_in"] == 1010
    assert sg.db["Shot"][0]["sg_format_width"] == 4096   # filled because it was empty
    job = mods.job.read_job(results[0].job)
    assert (job["cut_in"], job["cut_out"]) == (1010, 1050)
    assert job["slate"]["SCOPE"] == "Remove rig"

    again, sg, tk = run([item], sg=sg)
    assert len(sg.db["Version"]) == 1 and len(sg.db["PublishedFile"]) == 1
    sg.db["Version"][0]["sg_uploaded_movie"] = {"name": "x.mov"}
    third, sg, tk = run([item], sg=sg)
    assert third[0].job is None and "has its MOV" in third[0].message


def test_fields_the_site_lacks_are_left_out(mods, tmp_path, run):
    sg = FakeSG()
    sg.schema = {"Shot": ["code", "sg_sequence", "sg_cut_in", "sg_cut_out", "sg_status_list"],
                 "Version": ["code", "entity", "sg_path_to_movie", "sg_first_frame"]}
    results, sg, tk = run([_item(mods, tmp_path, "STRM_E6_1450")], sg=sg, handles=4)
    assert results[0].ok, results[0].message
    shot, version = sg.db["Shot"][0], sg.db["Version"][0]
    assert "sg_head_in" not in shot and "sg_format_width" not in shot and shot["sg_cut_in"] == 1005
    assert "sg_movie_has_slate" not in version and version["sg_path_to_movie"].endswith(".mov")


def test_mov_path_falls_back_when_the_template_cannot_be_filled(mods, tmp_path, run):
    class Broken(object):
        def apply_fields(self, fields):
            raise KeyError("Projectcode")

    tk = FakeTK(FakeSG())
    tk.project_path = str(tmp_path / "proj")
    results, sg, tk = run([_item(mods, tmp_path, "STRM_E6_1450")], sg=tk.sg, tk=tk,
                          mov_template=Broken())
    assert results[0].ok
    job = mods.job.read_job(results[0].job)
    assert job["mov"] == os.path.join(str(tmp_path / "proj"), "Projects", "Plates", "EP_6",
                                      "STRM_E6_1450", "mov", "HD", "STRM_E6_1450.mov")


def test_one_bad_shot_folder_does_not_stop_the_rest(mods, tmp_path, run):
    sg = FakeSG()
    items = [_item(mods, tmp_path, "STRM_E6_1450"), _item(mods, tmp_path, "STRM_E6_1460")]
    tk = FakeTK(sg, fail_batch=True, bad={1001})
    results, sg, tk = run(items, sg=sg, tk=tk)
    assert not results[0].ok and "folders" in results[0].message
    assert results[1].ok


def test_incomplete_plate_fails_only_that_row(mods, tmp_path, run):
    items = [_item(mods, tmp_path, "BROKEN_1"), _item(mods, tmp_path, "STRM_E6_1460")]
    results, sg, tk = run(items)
    assert not results[0].ok and "plate not registered" in results[0].message
    assert results[1].ok and len(sg.db["Version"]) == 1


def test_make_job_needs_the_essentials(mods):
    with pytest.raises(ValueError):
        mods.job.make_job(shot="x")


# -- review_worker ------------------------------------------------------------------------
class Proc(object):
    def __init__(self, code, out=""):
        self.returncode, self.stdout = code, out


def _job_file(mods, tmp_path):
    job = mods.job.make_job(version_id=11, shot_id=5, shot="S", version_code="S_ref_p001",
                            plate="/p/S.%04d.exr", first=1001, last=1003, cut_in=1001,
                            cut_out=1003, mov=str(tmp_path / "ref" / "S.mov"))
    return mods.job.write_job(job), job


def test_worker_runs_nuke_in_terminal_mode_with_a_clean_environment(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    seen = []

    def runner(cmd, **kw):
        seen.append((cmd, kw["env"]))
        mods.worker.save_job(path, mods.worker.read_job(path), state="done")
        return Proc(0, "[sx-review] uploaded")

    env = {"PYTHONHOME": "/apps/Nuke15.2v1/lib/python3.10", "PYTHONPATH": "/x",
           "LD_LIBRARY_PATH": "/apps/Nuke15.2v1", "TANK_CONTEXT": "ctx",
           "HIERO_PLUGIN_PATH": "/apps/tk-nuke", "NUKE_PATH": "/studio/gizmos:/apps/tk-nuke/classic_startup",
           "SX_SG_USER": "SERIAL", "foundry_LICENSE": "4101@lic", "HOME": "/home/a"}
    code = mods.worker.main(["--nuke", "/apps/Nuke15.2", "--nuke-args=-x", path],
                            runner=runner, environ=env)
    cmd, child_env = seen[0]
    assert code == 0
    assert cmd == ["/apps/Nuke15.2", "-t", mods.worker.RENDER_SCRIPT, path]
    assert child_env == {"NUKE_PATH": "/studio/gizmos", "SX_SG_USER": "SERIAL",
                         "foundry_LICENSE": "4101@lic", "HOME": "/home/a"}
    assert os.path.isfile(mods.worker.render_log(path))


def test_worker_retries_with_an_interactive_licence(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    seen = []

    def runner(cmd, **kw):
        seen.append(cmd)
        if "-i" not in cmd:
            return Proc(1, "Foundry: no license available for nuke_r")
        mods.worker.save_job(path, mods.worker.read_job(path), state="done")
        return Proc(0, "ok")

    assert mods.worker.main(["--nuke", "nuke", path], runner=runner, environ={}) == 0
    assert seen[1] == ["nuke", "-t", "-i", mods.worker.RENDER_SCRIPT, path]


def test_worker_marks_a_crash_as_failed_with_the_output(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    code = mods.worker.main(["--nuke", "nuke", path], environ={},
                            runner=lambda cmd, **kw: Proc(139, "Segmentation fault"))
    state = mods.job.read_job(path)
    assert code == 1 and state["state"] == "failed" and "Segmentation fault" in state["error"]


def test_worker_reports_a_missing_nuke(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)

    def runner(cmd, **kw):
        raise OSError("No such file or directory")

    assert mods.worker.main(["--nuke", "/nope/Nuke", path], runner=runner, environ={}) == 1
    assert "cannot start Nuke" in mods.job.read_job(path)["error"]


# -- review_dispatch ------------------------------------------------------------------------
def test_choose_where_movs_render(mods):
    choose = mods.dispatch.choose
    assert choose("auto", None, None)[0] == "local"
    assert choose("auto", "/bin/deadlinecommand", None)[0] == "local"
    assert choose("auto", "/bin/deadlinecommand", "/sec/sg.env")[0] == "deadline"
    assert choose("deadline", None, "/sec/sg.env")[0] is None
    assert choose("local", "/bin/deadlinecommand", "/sec/sg.env")[0] == "local"


def test_local_dispatch_starts_one_detached_worker_with_system_python(mods, tmp_path, monkeypatch):
    started = []

    def popen(cmd, **kw):
        started.append((cmd, kw))
        return object()

    monkeypatch.setenv("PYTHONHOME", "/apps/Nuke15.2v1/python")
    d = mods.dispatch.Dispatch({"mode": "local", "workers": 3, "nuke": "/apps/Nuke15.2",
                                "python": "/usr/bin/python3", "session": "SERIAL",
                                "log_folder": str(tmp_path)}, popen=popen)
    where, message = d.run(["/a.job.json", "/b.job.json"], read_job=None)
    cmd, kw = started[0]
    assert where == "local" and "2 MOV(s) rendering on this workstation, 3 at a time" in message
    assert cmd[:2] == ["/usr/bin/python3", mods.dispatch.WORKER]
    assert cmd[-2:] == ["/a.job.json", "/b.job.json"] and "--nuke-args=-t" in cmd
    assert kw["env"]["SX_SG_USER"] == "SERIAL" and "PYTHONHOME" not in kw["env"]
    assert kw["start_new_session"]


def test_no_nuke_no_start(mods):
    d = mods.dispatch.Dispatch({"mode": "local"})
    assert d.run(["/a.job.json"], read_job=None) == (None, "MOVs NOT started: no Nuke executable (set review_nuke)")


def test_find_python_prefers_the_system_one(mods):
    assert mods.dispatch.find_python(exists=lambda p: p == "/usr/bin/python3") == "/usr/bin/python3"
    assert mods.dispatch.find_python("/opt/py") == "/opt/py"


def test_deadline_submits_one_nuke_terminal_job(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return Proc(0, "Result=Success\nJobID=abc123\n")

    d = mods.dispatch.Dispatch({"mode": "auto", "deadlinecommand": "/dl", "sg_env": "/sec/sg.env",
                                "nuke": "/apps/Nuke15.2", "project": "storm"}, runner=runner)
    where, message = d.run([path], read_job=mods.job.read_job)
    assert where == "deadline" and "1 MOV job(s) on Deadline" in message
    job_info, plugin_info = open(calls[0][1]).read(), open(calls[0][2]).read()
    assert "Plugin=CommandLine" in job_info
    assert "Executable=/apps/Nuke15.2" in plugin_info
    assert "-t " in plugin_info and "--sg-env /sec/sg.env" in plugin_info


def test_dispatched_command_parses_in_the_worker(mods, tmp_path):
    """The exact command the panel starts must be accepted by the worker."""
    cmd = mods.dispatch.local_command("/usr/bin/python3", "/apps/Nuke15.2", "-t -i", 2,
                                      ["/a.job.json"])
    parsed = []
    real = mods.worker.run_one
    mods.worker.run_one = lambda p, nuke, flags, extra, runner, environ: parsed.append(
        (p, nuke, flags)) or True
    try:
        assert mods.worker.main(cmd[2:]) == 0
    finally:
        mods.worker.run_one = real
    assert parsed == [("/a.job.json", "/apps/Nuke15.2", ["-t", "-i"])]


def test_worker_runs_as_a_script_with_the_system_python(tmp_path):
    out = subprocess.run([sys.executable, "-I", os.path.join(PKG, "review_worker.py"), "--help"],
                         stdout=subprocess.PIPE, universal_newlines=True)
    assert out.returncode == 0 and "--nuke" in out.stdout


def _editorial(mods, order, cut_in, cut_out, rec_in):
    cutlist = importlib.import_module("tkhe_fast.cutlist")
    return cutlist.CutInfo(order=order, cut_in=cut_in, cut_out=cut_out, duration=cut_out - cut_in + 1,
                           rec_in=rec_in, rec_out=rec_in + cut_out - cut_in,
                           src_in_tc="01:00:10:00", src_out_tc="01:00:13:13",
                           rec_in_tc="00:59:58:00", rec_out_tc="01:00:01:13", source="cut_v012.edl",
                           method="timecode")


def test_editorial_cut_sets_range_order_and_recuts_existing_shots(mods, tmp_path, run):
    sg = FakeSG()
    sg.db["Shot"].append({"type": "Shot", "id": 5, "code": "STRM_E6_1450", "sg_cut_in": 1009,
                          "sg_cut_out": 1077, "sg_cut_order": 1,
                          "sg_sequence": {"type": "Sequence", "id": 1, "name": "EP_6"}})
    sg.db["Cut"].append({"type": "Cut", "id": 900, "entity": {"type": "Sequence", "id": 1},
                         "revision_number": 3})
    a = _item(mods, tmp_path, "STRM_E6_1450")
    a.cut = _editorial(mods, 2, 1012, 1080, 70)
    b = _item(mods, tmp_path, "STRM_E6_1460")
    b.cut = _editorial(mods, 1, 1009, 1077, 1)
    results, sg, tk = run([a, b], sg=sg, handles=8)
    assert all(r.ok for r in results), [r.message for r in results]
    assert results[0].cut_change == (1009, 1077, 1012, 1080)
    assert "re-cut 1009-1077 -> 1012-1080" in results[0].message
    shots = dict((s["code"], s) for s in sg.db["Shot"])
    assert shots["STRM_E6_1450"]["sg_cut_in"] == 1012 and shots["STRM_E6_1450"]["sg_cut_order"] == 2
    assert shots["STRM_E6_1460"]["sg_cut_order"] == 1 and shots["STRM_E6_1460"]["sg_head_in"] == 1001
    cut = sg.db["Cut"][-1]
    assert cut["revision_number"] == 4 and "cut_v012.edl" in cut["code"]
    items = [c for c in sg.db["CutItem"] if c["cut"]["id"] == cut["id"]]
    assert [c["code"] for c in items] == ["STRM_E6_1460", "STRM_E6_1450"]
    assert items[1]["edit_in"] == 70 and items[1]["timecode_cut_item_in_text"] == "01:00:10:00"
    job = mods.job.read_job(results[0].job)
    assert (job["cut_in"], job["cut_out"]) == (1012, 1080)


# -- plates copied into the project ------------------------------------------------------
def _source(mods, tmp_path, shot, name, first=1001, last=1010, data=b"plate", seq="EP_6"):
    """Real frame files under tmp_path/incoming, named like a client plate."""
    folder = tmp_path / "incoming" / shot
    folder.mkdir(parents=True, exist_ok=True)
    for f in range(first, last + 1):
        (folder / ("%s.%04d.exr" % (name, f))).write_bytes(data)
    seq_obj = types.SimpleNamespace(pattern=str(folder / (name + ".%04d.exr")),
                                    first=first, last=last, count=last - first + 1, missing=[])
    it = mods.plan.PlanItem(seq_obj)
    it.shot_code, it.sequence_code, it.status = shot, seq, mods.plan.NEW_SHOT
    it.header = {"width": 4448, "height": 3096, "fps": 24.0}
    return it


def _project(tmp_path):
    root = str(tmp_path / "jobs" / "str")
    return {"plate_template": PlateTemplate(root), "mov_template": MovTemplate(root)}, root


def _plate_folder(root, shot, seq="EP_6"):
    return os.path.join(root, "Projects", "Plates", seq, shot)


def test_plate_is_copied_into_the_project_named_after_the_shot(mods, tmp_path, run):
    cfg, root = _project(tmp_path)
    item = _source(mods, tmp_path, "STRM_E3_0214", "A003C012_230712_plate_v002")
    results, sg, tk = run([item], **cfg)
    r = results[0]
    assert r.ok, r.message
    folder = _plate_folder(root, "STRM_E3_0214")
    assert sorted(os.listdir(folder)) == ["STRM_E3_0214.%04d.exr" % f for f in range(1001, 1011)] + ["mov"]
    assert os.path.isfile(item.sequence.pattern % 1001)                    # the source stays
    dest = os.path.join(folder, "STRM_E3_0214.%04d.exr")
    assert sg.db["PublishedFile"][0]["path"]["local_path"] == dest
    version = sg.db["Version"][0]
    assert version["code"] == "STRM_E3_0214" and version["sg_path_to_frames"] == dest
    assert version["description"] == "Plate ingest"
    assert "plate copied to" in r.message and "STRM_E3_0214.####.exr (10 frames" in r.message
    job = mods.job.read_job(r.job)
    # the MOV renders from the source frames while the copy runs; the project
    # copy is its fallback if the source is gone by then
    assert job["plate"] == item.sequence.pattern and job["plate_project"] == dest
    assert job["mov"].endswith(os.path.join("mov", "HD", "STRM_E3_0214.mov"))


def test_the_same_plate_again_is_not_copied_twice(mods, tmp_path, run):
    cfg, root = _project(tmp_path)
    sg = FakeSG()
    run([_source(mods, tmp_path, "STRM_E3_0214", "clip")], sg=sg, **cfg)
    results, sg, tk = run([_source(mods, tmp_path, "STRM_E3_0214", "clip")], sg=sg, **cfg)
    assert results[0].ok and results[0].copied is None
    assert "plate already in the project" in results[0].message
    assert len(sg.db["PublishedFile"]) == 1 and len(sg.db["Version"]) == 1


def test_a_different_plate_stops_the_shot_unless_replaced(mods, tmp_path, run):
    cfg, root = _project(tmp_path)
    sg = FakeSG()
    first = run([_source(mods, tmp_path, "STRM_E3_0214", "clip", data=b"old")], sg=sg, **cfg)[0][0]
    assert first.ok
    new = _source(mods, tmp_path, "STRM_E3_0214", "clip_v2", last=1012, data=b"newer!")
    results = run([new], sg=sg, **cfg)[0]
    assert not results[0].ok and results[0].message.startswith("blocked: another plate is already at")
    folder = _plate_folder(root, "STRM_E3_0214")
    assert len([f for f in os.listdir(folder) if f.endswith(".exr")]) == 10   # untouched

    results = run([new], sg=sg, replace_plates=True, **cfg)[0]
    r = results[0]
    assert r.ok, r.message
    assert sorted(f for f in os.listdir(folder) if f.endswith(".exr")) == \
        ["STRM_E3_0214.%04d.exr" % f for f in range(1001, 1013)]
    assert open(os.path.join(folder, "STRM_E3_0214.1001.exr"), "rb").read() == b"newer!"
    old = os.listdir(os.path.join(folder, "_old"))
    assert len(old) == 1 and len(os.listdir(os.path.join(folder, "_old", old[0]))) == 10
    assert "previous plate moved to" in r.message
    plates = sorted(sg.db["PublishedFile"], key=lambda p: p["version_number"])
    assert [p["version_number"] for p in plates] == [1, 2]
    assert "Replaced" in plates[0]["description"] and old[0] in plates[0]["description"]
    assert len(sg.db["Version"]) == 1                                       # same Version...
    version = sg.db["Version"][0]
    assert version["sg_last_frame"] == 1012 and {"type": "PublishedFile", "id": plates[1]["id"]} \
        in version["published_files"]
    assert r.job and mods.job.read_job(r.job)["last"] == 1012               # ...with a new MOV


def test_copy_can_renumber_to_a_start_frame(mods, tmp_path, run):
    cfg, root = _project(tmp_path)
    item = _source(mods, tmp_path, "STRM_E3_0214", "clip", first=101, last=185)
    results, sg, tk = run([item], start_frame=1001, handles=8, **cfg)
    assert results[0].ok, results[0].message
    names = sorted(n for n in os.listdir(_plate_folder(root, "STRM_E3_0214")) if n.endswith(".exr"))
    assert names[0] == "STRM_E3_0214.1001.exr" and names[-1] == "STRM_E3_0214.1085.exr"
    shot = sg.db["Shot"][0]
    assert (shot["sg_head_in"], shot["sg_cut_in"], shot["sg_cut_out"], shot["sg_tail_out"]) == \
        (1001, 1009, 1077, 1085)
    assert sg.db["Version"][0]["sg_first_frame"] == 1001
    job = mods.job.read_job(results[0].job)                 # renumbered: the MOV reads the copy
    assert job["plate"].endswith("STRM_E3_0214.%04d.exr") and "plate_project" not in job


def test_a_failed_copy_leaves_nothing_half_done(mods, tmp_path, run, monkeypatch):
    cfg, root = _project(tmp_path)
    real = mods.fast.shutil.copyfile

    def flaky(src, dst):
        if src.endswith("1005.exr"):
            raise IOError("No space left on device")
        return real(src, dst)

    monkeypatch.setattr(mods.fast.shutil, "copyfile", flaky)
    results, sg, tk = run([_source(mods, tmp_path, "STRM_E3_0214", "clip")], **cfg)
    assert not results[0].ok and "No space left on device" in results[0].message
    assert "run the ingest again to copy the plate" in results[0].message
    folder = _plate_folder(root, "STRM_E3_0214")
    assert os.listdir(folder) == ["mov"]                                   # no frames, no staging
    assert not sg.db["PublishedFile"]                                       # no plate published
    # the Version and its MOV (from the source frames) were already under way
    assert len(sg.db["Version"]) == 1 and results[0].job


def test_a_plate_already_at_its_project_path_is_published_where_it_is(mods, tmp_path, run):
    cfg, root = _project(tmp_path)
    folder = _plate_folder(root, "STRM_E3_0214")
    os.makedirs(folder)
    for f in range(1001, 1006):
        open(os.path.join(folder, "STRM_E3_0214.%04d.exr" % f), "wb").write(b"x")
    seq = types.SimpleNamespace(pattern=os.path.join(folder, "STRM_E3_0214.%04d.exr"),
                                first=1001, last=1005, count=5, missing=[])
    item = mods.plan.PlanItem(seq)
    item.shot_code, item.sequence_code, item.status = "STRM_E3_0214", "EP_6", mods.plan.NEW_SHOT
    results, sg, tk = run([item], **cfg)
    assert results[0].ok and results[0].copied is None
    assert sorted(os.listdir(folder)) == ["STRM_E3_0214.%04d.exr" % f for f in range(1001, 1006)] + ["mov"]


def test_dry_run_says_where_each_plate_goes(mods, tmp_path):
    cfg, root = _project(tmp_path)
    item = _source(mods, tmp_path, "STRM_E3_0214", "clip")
    options = types.SimpleNamespace(handles=None, in_place=False, replace_plates=False, start_frame=None)
    text = mods.fast.describe(item, options, "this workstation", cfg["plate_template"])
    assert "plate copied to %s (10 frames)" % os.path.join(
        _plate_folder(root, "STRM_E3_0214"), "STRM_E3_0214.####.exr") in text
    folder = _plate_folder(root, "STRM_E3_0214")
    os.makedirs(folder)
    open(os.path.join(folder, "STRM_E3_0214.1001.exr"), "wb").write(b"other")
    assert mods.fast.plate_plan(item, cfg["plate_template"], options)[1] is True       # blocked
    options.replace_plates = True
    text, stop = mods.fast.plate_plan(item, cfg["plate_template"], options)
    assert not stop and "previous plate (1 frames) moved to _old/" in text
    options.in_place = True
    assert mods.fast.plate_plan(item, cfg["plate_template"], options)[0] == "plate in place (10 frames)"


def test_4k_mov_path_sits_next_to_the_hd_one(mods):
    assert mods.fast.mov_4k_path("/p/X/mov/HD/X.mov") == "/p/X/mov/4K/X.mov"
    assert mods.fast.mov_4k_path("/p/X/ref/X.mov") == "/p/X/ref/X_4K.mov"


# ---- the plate name never depends on the config commit ---------------------------------
class _Versioned(object):
    definition = "Projects/Plates/{Sequence}/{Shot}/p{version}/{fileext}/{Projectcode}_sc{Sequence}_{Shot}_plate_p{version}.{SEQ}.{fileext}"
    keys = {"version": object(), "Shot": object()}


class _ShotNamed(object):
    definition = "Projects/Plates/{Sequence}/{Shot}/{Shot}.{SEQ}.exr"
    keys = {"Shot": object()}


def test_old_p_version_template_is_swapped_for_shot_plate_everywhere():
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export")))
    import ingest_service as svc
    old, new, said = _Versioned(), _ShotNamed(), []
    templates = {"shot_plate": new}
    # the preset / Hiero export path and the fast ingest both go through copy_template
    assert svc.copy_template(lambda n: old, templates, said.append) is new
    assert said and "old versioned plate template" in said[0] and "shot_plate" in said[0]
    assert svc.plate_template(lambda n: old, svc.ingest_options.RunOptions(in_place=False)
                              if hasattr(svc, "ingest_options") else types.SimpleNamespace(in_place=False),
                              templates) is new
    # a current config is left alone and nothing is said
    said[:] = []
    assert svc.copy_template(lambda n: new, templates, said.append) is new and not said
    # nothing to swap to: the configured one is kept (the doctor reports it)
    assert svc.copy_template(lambda n: old, {}, said.append) is old
    assert svc.copy_template(lambda n: old, None, said.append) is old
