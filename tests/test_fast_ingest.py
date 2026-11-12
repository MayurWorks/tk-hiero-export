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
            if row["code"] == pattern:
                return row
        return sg.create("PublishedFile", {"entity": context.entity, "path": {
            "local_path": pattern}, "version_number": number, "code": pattern})

    monkeypatch.setattr(mods.fast.pp, "register_plate_publish", publish)

    def go(items, sg=None, tk=None, **config):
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
        return engine.run(items), sg, tk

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
    version = sg.db["Version"][0]
    assert version["sg_path_to_frames"].endswith("STRM_E6_1450.%04d.exr")
    assert version["sg_movie_has_slate"] and version["user"]["id"] == 88
    assert version["code"] == "STR_scEP_6_STRM_E6_1450_reference_p001"
    plate = sg.db["PublishedFile"][0]
    assert plate["version"]["id"] == version["id"]
    assert len(sg.db["Cut"]) == 2 and sg.db["Cut"][0]["sg_cut_type"] == "Ingest"
    items_ep6 = [c for c in sg.db["CutItem"] if c["cut"]["id"] == sg.db["Cut"][0]["id"]]
    assert [(c["edit_in"], c["edit_out"]) for c in items_ep6] == [(1, 69), (70, 138)]


def test_job_has_slate_frame_and_slate_values(mods, tmp_path, run):
    results, sg, tk = run([_item(mods, tmp_path, "STRM_E6_1450")], handles=8)
    job = mods.job.read_job(results[0].job)
    assert job["slate_frame"] == 1000 and job["state"] == "queued"
    assert job["shot"] == "STRM_E6_1450" and job["sequence"] == "EP_6"
    nk = open(job["nk"]).read()
    assert 'file "%s"' % job["mov"] in nk
    assert "first_frame 1000" in nk and "which {{\"frame < 1001\"}}" in nk
    assert "SUBMITTING FOR  Plate ingest" in nk and "__" not in nk.replace("__init__", "")


def test_existing_shot_keeps_its_cut_and_rerun_reuses_the_version(mods, tmp_path, run):
    sg = FakeSG()
    sg.db["Shot"].append({"type": "Shot", "id": 5, "code": "STRM_E6_1450", "sg_cut_in": 1010,
                          "sg_cut_out": 1050, "description": "Remove rig [wire] & {paint}",
                          "sg_sequence": {"type": "Sequence", "id": 1, "name": "EP_6"}})
    item = _item(mods, tmp_path, "STRM_E6_1450")
    results, sg, tk = run([item], sg=sg)
    assert results[0].ok and not results[0].created
    assert sg.db["Shot"][0]["sg_cut_in"] == 1010
    job = mods.job.read_job(results[0].job)
    assert (job["cut_in"], job["cut_out"]) == (1010, 1050)
    nk = open(job["nk"]).read()
    assert "Remove rig \\[wire\\] & \\{paint\\}" in nk  # escaped for TCL

    again, sg, tk = run([item], sg=sg)
    assert len(sg.db["Version"]) == 1 and len(sg.db["PublishedFile"]) == 1
    sg.db["Version"][0]["sg_uploaded_movie"] = {"name": "x.mov"}
    third, sg, tk = run([item], sg=sg)
    assert third[0].job is None and "has its MOV" in third[0].message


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


# -- review_job -------------------------------------------------------------------------
def test_template_tokens_and_hash_patterns(mods):
    assert mods.job.nuke_pattern("/a/b.####.exr") == "/a/b.%04d.exr"
    assert mods.job.fill("__SHOT__ __UNKNOWN__ __FIRST__", {"SHOT": 'a"b', "FIRST": 1001}) == \
        'a\\"b __UNKNOWN__ 1001'
    with pytest.raises(ValueError):
        mods.job.make_job(shot="x")


# -- review_worker ------------------------------------------------------------------------
class Proc(object):
    def __init__(self, code, out=""):
        self.returncode, self.stdout = code, out


def _job_file(mods, tmp_path):
    job = mods.job.make_job(version_id=11, shot_id=5, shot="S", version_code="S_ref_p001",
                            plate="/p/S.%04d.exr", first=1001, last=1003, cut_in=1001,
                            cut_out=1003, mov=str(tmp_path / "ref" / "S.mov"),
                            nk=str(tmp_path / "ref" / "S.nk"))
    return mods.job.write_job(job, "Write {\n file \"__MOV__\"\n}\n"), job


class UploadSG(object):
    def __init__(self):
        self.uploads, self.updates, self.shared = [], [], []

    def upload(self, et, eid, path, field):
        self.uploads.append((et, eid, field))

    def update(self, et, eid, data):
        self.updates.append((et, eid, data))

    def find_one(self, et, filters, fields):
        if et == "Shot":
            return {"id": 5, "image": None}
        return {"id": 11, "image": "https://x/thumb.jpg"}

    def share_thumbnail(self, entities, source_entity=None):
        self.shared.append((entities, source_entity))


def test_worker_renders_with_slate_range_then_uploads(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    seen = []

    def runner(cmd, **kw):
        seen.append(cmd)
        open(job["mov"], "wb").write(b"mov")
        return Proc(0, "Writing S.mov")

    sg = UploadSG()
    code = mods.worker.main(["--nuke", "/apps/Nuke15.2", "--workers", "2", path],
                            runner=runner, sg_factory=lambda: sg)
    assert code == 0
    assert seen[0] == ["/apps/Nuke15.2", "-x", "-F", "1000-1003", job["nk"]]
    assert sg.uploads == [("Version", 11, "sg_uploaded_movie")]
    assert sg.shared and mods.job.read_job(path)["state"] == "done"


def test_worker_marks_failed_render_and_skips_upload(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    sg = UploadSG()
    code = mods.worker.main(["--nuke", "nuke", path],
                            runner=lambda cmd, **kw: Proc(1, "License not available"),
                            sg_factory=lambda: sg)
    state = mods.job.read_job(path)
    assert code == 1 and state["state"] == "failed" and "License" in state["error"]
    assert sg.uploads == []


def test_worker_env_file_login(mods, tmp_path):
    env = tmp_path / "sg.env"
    env.write_text("SHOTGRID_URL=https://x\nSCRIPT_NAME=review\nSHOTGRID_API_KEY='k'\n")
    assert mods.worker.read_env_file(str(env))["SHOTGRID_API_KEY"] == "k"
    with pytest.raises(RuntimeError):
        mods.worker.connect(environ={})


# -- review_dispatch ------------------------------------------------------------------------
def test_choose_where_movs_render(mods):
    choose = mods.dispatch.choose
    assert choose("auto", None, None)[0] == "local"
    assert choose("auto", "/bin/deadlinecommand", None)[0] == "local"
    assert choose("auto", "/bin/deadlinecommand", "/sec/sg.env")[0] == "deadline"
    assert choose("deadline", None, "/sec/sg.env")[0] is None
    assert choose("local", "/bin/deadlinecommand", "/sec/sg.env")[0] == "local"


def test_local_dispatch_starts_one_detached_worker(mods, tmp_path):
    started = []

    def popen(cmd, **kw):
        started.append((cmd, kw))
        return object()

    d = mods.dispatch.Dispatch({"mode": "local", "workers": 3, "nuke": "/apps/Nuke15.2",
                                "python": "/opt/Shotgun/Python3/bin/python", "core": "/core",
                                "session": "SERIAL", "log_folder": str(tmp_path)}, popen=popen)
    where, message = d.run(["/a.job.json", "/b.job.json"], read_job=None)
    cmd, kw = started[0]
    assert where == "local" and "2 MOV(s) rendering here, 3 at a time" in message
    assert cmd[:2] == ["/opt/Shotgun/Python3/bin/python", mods.dispatch.WORKER]
    assert cmd[-2:] == ["/a.job.json", "/b.job.json"] and "--core" in cmd
    assert kw["env"]["SX_SG_USER"] == "SERIAL" and kw["start_new_session"]


def test_deadline_submits_render_then_dependent_upload(mods, tmp_path):
    path, job = _job_file(mods, tmp_path)
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return Proc(0, "Result=Success\nJobID=job%d\n" % len(calls))

    d = mods.dispatch.Dispatch({"mode": "auto", "deadlinecommand": "/dl", "sg_env": "/sec/sg.env",
                                "farm_python": "python3", "nuke_version": "15.2",
                                "project": "storm"}, runner=runner)
    where, message = d.run([path], read_job=mods.job.read_job)
    assert where == "deadline" and "1 MOV job(s) on Deadline" in message
    render_info = open(calls[0][1]).read()
    assert "Plugin=Nuke" in render_info and "Frames=1000-1003" in render_info
    assert "WriteNode=ReviewWrite" in open(calls[0][2]).read()
    upload_info = open(calls[1][1]).read()
    assert "JobDependencies=job1" in upload_info and "Plugin=CommandLine" in upload_info
    assert "--upload-only" in open(calls[1][2]).read()


def test_worker_script_runs_standalone(tmp_path):
    out = subprocess.run([sys.executable, os.path.join(PKG, "review_worker.py"), "--help"],
                         stdout=subprocess.PIPE, universal_newlines=True)
    assert out.returncode == 0 and "--upload-only" in out.stdout


def test_shipped_template_file_matches_the_built_in_one(mods):
    path = os.path.join(PKG, "..", "..", "resources", "review_template_default.nk")
    assert open(path).read() == mods.job.DEFAULT_TEMPLATE
