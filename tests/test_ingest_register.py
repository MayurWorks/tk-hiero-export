"""Register in place: Shots/Sequences found or created, plates registered where
they are, re-runs idempotent, editorial ranges never overwritten."""
import importlib
import os
import sys
import types

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_reg")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_reg", pkg)
    yield types.SimpleNamespace(
        reg=importlib.import_module("tkhe_reg.ingest_register"),
        plan=importlib.import_module("tkhe_reg.ingest_plan"),
        scan=importlib.import_module("tkhe_reg.ingest_scan"),
    )
    for n in [n for n in sys.modules if n.startswith("tkhe_reg")]:
        del sys.modules[n]


class FakeSg:
    def __init__(self):
        self.rows = {"Sequence": [], "Shot": [], "PublishedFile": [], "TaskTemplate": [
            {"type": "TaskTemplate", "id": 7, "code": "Comp"}]}
        self.creates, self.updates = [], []

    def _match(self, row, filters):
        for field, op, value in filters:
            if field == "published_file_type.PublishedFileType.code":
                continue
            have = row.get(field)
            if isinstance(value, dict):
                have, value = (have or {}).get("id"), value["id"]
            if have != value:
                return False
        return True

    def find(self, entity, filters, fields=None):
        return [r for r in self.rows[entity] if self._match(r, filters)]

    def find_one(self, entity, filters, fields=None):
        found = self.find(entity, filters)
        return found[0] if found else None

    def create(self, entity, data):
        row = dict(data, type=entity, id=100 + len(self.creates))
        self.rows[entity].append(row)
        self.creates.append((entity, data))
        return row

    def update(self, entity, eid, data):
        self.updates.append((entity, eid, data))
        for row in self.rows[entity]:
            if row["id"] == eid:
                row.update(data)


class FakeTk:
    roots = {"primary": "/jobs/SlateX/storm"}

    def __init__(self):
        self.folders = []

    def create_filesystem_structure(self, entity_type, entity_id):
        self.folders.append((entity_type, entity_id))

    def context_from_entity(self, entity_type, entity_id):
        return types.SimpleNamespace(entity={"type": entity_type, "id": entity_id})


def _frames(tmp_path, name="STRM_E1_9999", first=1001, last=1003, folder="plates"):
    d = tmp_path / folder
    d.mkdir(parents=True, exist_ok=True)
    for f in range(first, last + 1):
        (d / ("%s.%04d.exr" % (name, f))).write_bytes(b"x")
    return d


def _item(mods, d, shot="STRM_E1_9999", seq="EP_1", status=None, shot_status=None, template=None):
    sequences, _ = mods.scan.find_sequences([str(d)])
    it = mods.plan.PlanItem(sequences[0])
    it.shot_code, it.sequence_code = shot, seq
    it.status = status or mods.plan.NEW_SHOT_AND_SEQUENCE
    it.shot_status, it.task_template = shot_status, template
    return it


@pytest.fixture
def registrar(mods, monkeypatch):
    sg, tk = FakeSg(), FakeTk()
    calls = []

    def register_plate_publish(sgtk, tk_, sg_, ctx, pattern, version, ptype, logger=None):
        calls.append((ctx.entity["id"], pattern, version, ptype))
        row = {"type": "PublishedFile", "id": 900 + len(calls), "entity": ctx.entity,
               "version_number": version, "path": {"local_path": pattern}}
        sg.rows["PublishedFile"].append(row)
        return row

    monkeypatch.setattr(mods.reg.pp, "register_plate_publish", register_plate_publish)
    r = mods.reg.Registrar(sg, tk, object(), {"id": 1}, "Plate", default_template="Comp")
    return types.SimpleNamespace(r=r, sg=sg, tk=tk, calls=calls)


def test_new_shot_and_sequence_are_created_with_range_status_template(mods, registrar, tmp_path):
    item = _item(mods, _frames(tmp_path), shot_status="rdy")
    ok, message = registrar.r.register(item)
    assert ok and message.startswith("created Shot, registered v001 in place")
    shot = registrar.sg.rows["Shot"][0]
    assert shot["sg_cut_in"] == 1001 and shot["sg_cut_out"] == 1003
    assert shot["sg_cut_duration"] == 3 and shot["sg_status_list"] == "rdy"
    assert shot["task_template"]["id"] == 7
    assert registrar.sg.rows["Sequence"][0]["code"] == "EP_1"
    assert registrar.tk.folders == [("Shot", shot["id"])]
    assert registrar.calls[0][1].endswith("STRM_E1_9999.%04d.exr")
    assert "outside project storage" in message  # tmp_path is not under /jobs/SlateX/storm


def test_second_run_is_idempotent(mods, registrar, tmp_path):
    d = _frames(tmp_path)
    registrar.r.register(_item(mods, d))
    ok, message = registrar.r.register(_item(mods, d))
    assert ok and message == "already registered as v001"
    assert len(registrar.calls) == 1 and len(registrar.sg.rows["Shot"]) == 1


def test_existing_shot_keeps_its_editorial_range(mods, registrar, tmp_path):
    registrar.sg.rows["Shot"].append({"type": "Shot", "id": 5, "code": "STRM_E1_0010",
                                      "project": {"type": "Project", "id": 1},
                                      "sg_cut_in": 1009})
    item = _item(mods, _frames(tmp_path, "STRM_E1_0010"), shot="STRM_E1_0010",
                 status=mods.plan.EXISTS, shot_status="ip")
    ok, message = registrar.r.register(item)
    assert ok and message.startswith("matched Shot")
    assert registrar.sg.updates == [("Shot", 5, {"sg_status_list": "ip"})]


def test_a_second_plate_for_the_shot_gets_the_next_version(mods, registrar, tmp_path):
    registrar.r.register(_item(mods, _frames(tmp_path, folder="a")))
    ok, message = registrar.r.register(_item(mods, _frames(tmp_path, folder="b")))
    assert ok and "v002" in message


def test_version_in_file_name_wins(mods):
    assert mods.reg.version_from_path("/p/STRM_E1_0010_plate_p003.%04d.exr") == 3
    assert mods.reg.version_from_path("/p/STRM_E1_0010.%04d.exr") is None


def test_problem_rows_and_refused_publishes_are_reported(mods, registrar, tmp_path, monkeypatch):
    bad = _item(mods, _frames(tmp_path))
    bad.own_errors = ["no shot name"]
    assert registrar.r.register(bad) == (False, "skipped: no shot name")
    monkeypatch.setattr(mods.reg.pp, "register_plate_publish", lambda *a, **k: None)
    ok, message = registrar.r.register(_item(mods, _frames(tmp_path, folder="c")))
    assert not ok and message.startswith("failed: not registered")


def test_dry_run_describe(mods, tmp_path):
    item = _item(mods, _frames(tmp_path), shot_status="rdy")
    assert mods.reg.describe(item) == (
        "create Shot STRM_E1_9999 + Sequence EP_1, register 3 frames in place (no copy), status rdy")
