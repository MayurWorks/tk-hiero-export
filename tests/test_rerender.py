"""Re-render the review MOV of ingested shots: a plate is ingested for real (the
fast-ingest code against a fake ShotGrid), production then writes / changes the
Shot's Scope of Work, and rerender builds the MOV job again from ShotGrid and
the disk - newest plate, new scope on the slate, the Version's own MOV path -
and dispatches it like an ingest does. Also `sx-ingest rerender`."""
import importlib
import os
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from exr_fixture import write_sequence  # noqa: E402
from test_fast_ingest import (FakeSG, FakeTK, MovTemplate, PlateTemplate, _item,  # noqa: E402,F401
                              mods, run)  # noqa: F401

PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
PROJECT = {"type": "Project", "id": 93, "name": "storm"}


@pytest.fixture
def rr(mods):
    mods.rerender = importlib.import_module("tkhe_fast.rerender")
    return mods


def ingest(rr, run, tmp_path, shot="STRM_E6_1450", first=1001, last=1010, **config):
    """A real ingest with real (tiny) EXRs, plate in place; MOV jobs are
    written but nothing renders."""
    folder = tmp_path / "plates" / shot
    write_sequence(str(folder), shot, first, last, width=64, height=48, fps=24.0)
    item = _item(rr, tmp_path, shot, first=first, last=last)
    item.scope = "Remove the wire"
    mov = str(tmp_path / "mov" / "HD" / (shot + ".mov"))

    class Mov(object):
        def apply_fields(self, fields):
            return mov

    results, sg, tk = run([item], mov_template=Mov(), scope_field="sg_scope_of_work", **config)
    assert results[0].ok, results[0].message
    return sg, mov, results[0]


def plan(rr, sg, **kw):
    config = {"plate_type": "Plate", "scope_field": "sg_scope_of_work", "artist": "Open Slate",
              "submitting_for": "Plate ingest", "fps": 24,
              "review": {"formats": ["HD"], "codec": "prores4444", "ocio_config": "aces_1.2",
                         "read_colorspace": "ACES - ACEScg", "write_colorspace": "Output - Rec.709"}}
    config.update(kw.pop("config", {}))
    return rr.rerender.plan(sg, PROJECT, config, **kw)


def test_scope_written_after_ingest_reaches_the_new_slate(rr, run, tmp_path):
    sg, mov, first = ingest(rr, run, tmp_path)
    sg.db["Shot"][0].update(sg_scope_of_work="Remove wire, clean the rig", description="Alley, night",
                            sg_status_list="ip")
    result = plan(rr, sg, shot_codes=["STRM_E6_1450"])
    assert result.skipped == [] and len(result.jobs) == 1
    job = result.jobs[0]
    assert job["slate"]["SCOPE"] == "Remove wire, clean the rig"
    assert job["slate"]["SHOT_DESCRIPTION"] == "Alley, night" and job["slate"]["STATUS"] == "ip"
    version = sg.db["Version"][0]
    assert job["version_id"] == version["id"] and job["version_code"] == version["code"]
    assert job["mov"] == mov and job["first"] == 1001 and job["last"] == 1010
    assert job["plate"].endswith("STRM_E6_1450.%04d.exr")
    assert (job["width"], job["height"], job["fps"]) == (64, 48, 24.0)  # read from the EXR
    assert job["state"] == "queued" and job["artist"] == "Open Slate"


def test_the_sheets_other_slate_text_is_kept_from_the_old_job_file(rr, run, tmp_path):
    folder = tmp_path / "plates" / "STRM_E6_1450"
    write_sequence(str(folder), "STRM_E6_1450", 1001, 1010, width=64, height=48)
    item = _item(rr, tmp_path, "STRM_E6_1450", first=1001, last=1010)
    item.slate = {"NOTES": "Hold the hero", "LENS": "35mm", "SCOPE": "sheet scope"}
    mov = str(tmp_path / "mov" / "HD" / "STRM_E6_1450.mov")
    mov_tpl = types.SimpleNamespace(apply_fields=lambda fields: mov)
    results, sg, tk = run([item], mov_template=mov_tpl, scope_field="sg_scope_of_work")
    assert results[0].ok
    sg.db["Shot"][0]["sg_scope_of_work"] = "New scope"
    job = plan(rr, sg, shot_codes=["STRM_E6_1450"]).jobs[0]
    assert job["slate"]["NOTES"] == "Hold the hero" and job["slate"]["LENS"] == "35mm"
    assert job["slate"]["SCOPE"] == "New scope"


def test_a_blank_scope_in_shotgrid_does_not_blank_the_old_slate(rr, run, tmp_path):
    sg, mov, _ = ingest(rr, run, tmp_path)  # the ingest wrote "Remove the wire" on the Shot
    sg.db["Shot"][0]["sg_scope_of_work"] = ""
    assert plan(rr, sg, shot_codes=["STRM_E6_1450"]).jobs[0]["slate"]["SCOPE"] == "Remove the wire"


def test_newest_plate_wins_and_missing_things_are_named(rr, run, tmp_path):
    sg, mov, _ = ingest(rr, run, tmp_path)
    shot = sg.db["Shot"][0]
    plate = sg.db["PublishedFile"][0]
    sg.db["PublishedFile"].append(dict(plate, id=9001, version_number=2,
                                       path={"local_path": plate["path"]["local_path"].replace(
                                           "plates/STRM_E6_1450", "plates/v2/STRM_E6_1450")}))
    write_sequence(str(tmp_path / "plates" / "v2" / "STRM_E6_1450"), "STRM_E6_1450", 1001, 1020, width=64, height=48)
    result = plan(rr, sg, shot_codes=["STRM_E6_1450", "STRM_E6_9999"])
    assert result.jobs[0]["last"] == 1020 and "plates/v2" in result.jobs[0]["plate"]
    assert ("STRM_E6_9999", "no such Shot in ShotGrid") in result.skipped

    sg.db["PublishedFile"].clear()
    assert "no published plate" in plan(rr, sg, shot_codes=["STRM_E6_1450"]).skipped[0][1]
    sg.db["PublishedFile"].append(plate)
    sg.db["Version"].clear()
    assert "no Version" in plan(rr, sg, shot_codes=["STRM_E6_1450"]).skipped[0][1]


def test_plate_frames_gone_from_disk_is_skipped_not_rendered(rr, run, tmp_path):
    sg, mov, _ = ingest(rr, run, tmp_path)
    for name in os.listdir(str(tmp_path / "plates" / "STRM_E6_1450")):
        os.remove(str(tmp_path / "plates" / "STRM_E6_1450" / name))
    result = plan(rr, sg, shot_codes=["STRM_E6_1450"])
    assert result.jobs == [] and "not found on disk" in result.skipped[0][1]


def test_changed_only_skips_a_slate_that_is_already_current(rr, run, tmp_path):
    sg, mov, _ = ingest(rr, run, tmp_path)
    sg.db["Shot"][0].update(sg_scope_of_work="Scope A", sg_status_list="ip")
    job = plan(rr, sg, shot_codes=["STRM_E6_1450"]).jobs[0]
    job["state"] = "done"  # the MOV was rendered and uploaded with this slate
    rr.rerender.review_job.save_job(rr.rerender.review_job.job_path(job), job)
    again = plan(rr, sg, shot_codes=["STRM_E6_1450"], changed_only=True)
    assert again.jobs == [] and "already current" in again.skipped[0][1]
    sg.db["Shot"][0]["sg_scope_of_work"] = "Scope B"
    assert plan(rr, sg, shot_codes=["STRM_E6_1450"], changed_only=True).jobs[0]["slate"]["SCOPE"] == "Scope B"
    # a MOV that never finished is always worth rendering again
    job["state"] = "failed"
    rr.rerender.review_job.save_job(rr.rerender.review_job.job_path(job), job)
    sg.db["Shot"][0]["sg_scope_of_work"] = "Scope A"
    assert len(plan(rr, sg, shot_codes=["STRM_E6_1450"], changed_only=True).jobs) == 1


def test_a_site_without_the_scope_field_still_renders_and_says_why(rr, run, tmp_path):
    sg, mov, _ = ingest(rr, run, tmp_path)
    real_find = sg.find

    def find(entity_type, filters, fields=None, **kw):
        if entity_type == "Shot" and "sg_scope_of_work" in (fields or []):
            raise Exception("Field sg_scope_of_work does not exist")
        return real_find(entity_type, filters, fields, **kw)

    sg.find = find
    result = plan(rr, sg, shot_codes=["STRM_E6_1450"])
    assert len(result.jobs) == 1
    assert any(code == "*" and "ensure_schema" in why for code, why in result.skipped)


def test_sequence_filter_and_job_files(rr, run, tmp_path):
    sg, mov, _ = ingest(rr, run, tmp_path)
    jobs = plan(rr, sg, sequence="EP_6").jobs  # the fake ignores the dotted filter: all shots
    paths = rr.rerender.write_jobs(jobs)
    assert paths == [mov[:-4] + ".job.json"] and os.path.isfile(paths[0])
    assert rr.rerender.review_job.read_job(paths[0])["state"] == "queued"
    assert "re-render" in rr.rerender.describe(jobs[0]) and "STRM_E6_1450" in rr.rerender.describe(jobs[0])


# ----------------------------------------------------------------- sx-ingest rerender
class Session(object):
    def __init__(self, sg, settings=None):
        self.sg, self.project, self.core = sg, PROJECT, None
        self.tk = types.SimpleNamespace(templates={})
        self.settings = {"exr_plate_published_file_type": "Plate", "review_scope_field": "sg_scope_of_work",
                         "review_render_on": "local", "review_nuke": "/apps/Nuke15.2", "review_workers": 2}
        self.settings.update(settings or {})
        self.closed = False

    def get_setting(self, name, default=None):
        value = self.settings.get(name, default)
        return default if value is None else value

    def get_template(self, name):
        return None

    def human_user(self):
        return {"name": "Open Slate"}

    def serialized_user(self):
        return None

    def close(self):
        self.closed = True


@pytest.fixture
def cli(monkeypatch):
    if PKG not in sys.path:
        sys.path.insert(0, PKG)
    for name in ("sx_ingest", "rerender", "review_dispatch", "ingest_service"):
        sys.modules.pop(name, None)
    return importlib.import_module("sx_ingest")


def test_cli_dry_run_lists_and_renders_nothing(rr, run, tmp_path, cli, capsys):
    sg, mov, _ = ingest(rr, run, tmp_path)
    sg.db["Shot"][0]["sg_scope_of_work"] = "Wire removal"
    session = Session(sg)
    code = cli.main(["rerender", "--project", "storm", "--shots", "STRM_E6_1450", "--dry-run"],
                    connect=lambda: session)
    out = capsys.readouterr().out
    assert code == 0 and "re-render" in out and "Wire removal" in out and "dry run: 1 review MOV" in out
    assert session.closed and not os.path.exists(mov[:-4] + ".render.log")
    assert rr.rerender.review_job.read_job(mov[:-4] + ".job.json")["slate"]["SCOPE"] == "Remove the wire"


def test_cli_needs_to_be_told_which_shots(rr, run, tmp_path, cli, capsys):
    sg, mov, _ = ingest(rr, run, tmp_path)
    assert cli.main(["rerender", "--project", "storm"], connect=lambda: Session(sg)) == 1
    assert "--shots, --sequence or --all" in capsys.readouterr().out


def test_cli_hands_the_jobs_to_the_dispatch(rr, run, tmp_path, cli, capsys, monkeypatch):
    sg, mov, _ = ingest(rr, run, tmp_path)
    sg.db["Shot"][0]["sg_scope_of_work"] = "Wire removal"
    started = []

    def start(self, cmd, log_path):
        started.append(cmd)

    monkeypatch.setattr(cli.review_dispatch.Dispatch, "start_local", start)
    code = cli.main(["rerender", "--project", "storm", "--all"], connect=lambda: Session(sg))
    out = capsys.readouterr().out
    assert code == 0 and started and started[0][-1] == mov[:-4] + ".job.json"
    assert "1 MOV(s) rendering on this workstation" in out
    assert rr.rerender.review_job.read_job(mov[:-4] + ".job.json")["slate"]["SCOPE"] == "Wire removal"


def test_cli_without_nuke_says_so_and_fails(rr, run, tmp_path, cli, capsys, monkeypatch):
    sg, mov, _ = ingest(rr, run, tmp_path)
    monkeypatch.setattr(cli.service, "find_nuke", lambda *a, **k: None)
    code = cli.main(["rerender", "--project", "storm", "--all"],
                    connect=lambda: Session(sg, {"review_nuke": ""}))
    assert code == 1 and "no Nuke executable" in capsys.readouterr().out
