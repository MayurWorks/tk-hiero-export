"""Scope of Work in its own Shot field (sg_scope_of_work, made by the
project creator), the sheet's Description in the Shot's own description,
Notes untouched - against storm's real Shot fields (schema_field_read on
osvfx, 16 Nov 2026), before and after ensure_schema.py adds the field."""
import csv
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from exr_fixture import write_sequence  # noqa: E402
from test_fast_ingest import FakeSG  # noqa: E402
from test_headless_ingest import Session, cli  # noqa: E402,F401

# storm's Shot fields on osvfx (16 Nov 2026), without sg_scope_of_work
STORM_SHOT_FIELDS = """addressings_cc assets cached_display_name code created_at created_by cut_duration
cut_in cut_out description filmstrip_image head_duration head_in head_out id image image_blur_hash
image_source_entity mocap_take_ranges notes open_notes open_notes_count parent_shots project
sg_color_pipeline sg_cut_duration sg_cut_in sg_cut_order sg_cut_out sg_format_height sg_format_width
sg_frame_rate sg_head_in sg_published_files sg_sequence sg_shot_type sg_status_list sg_tail_out
sg_vendor_groups sg_versions sg_working_duration shots smart_cut_duration smart_cut_in smart_cut_out
smart_cut_summary_display smart_duration_summary_display smart_head_duration smart_head_in
smart_head_out smart_tail_duration smart_tail_in smart_tail_out smart_working_duration step_0
step_106 step_133 step_134 step_136 step_2 step_35 step_6 step_7 step_8 tags tail_duration tail_in
tail_out task_template tasks updated_at updated_by""".split()


def test_field_list_is_storms():
    assert len(STORM_SHOT_FIELDS) == 72 and "sg_scope_of_work" not in STORM_SHOT_FIELDS


def run(cli, tmp_path, rows, header=("Sequence", "Shot", "Scope of Work", "EXR Path"),  # noqa: F811
        with_field=True, scope_field="sg_scope_of_work", sg=None, tag="a"):
    sg = sg or FakeSG()
    if not sg.db.get("Sequence") or sg.db["Sequence"][0]["code"] == "EP_6":
        sg.db["Sequence"] = []
    sg.schema["Shot"] = STORM_SHOT_FIELDS + (["sg_scope_of_work"] if with_field else [])
    session = Session(sg, tmp_path / "jobs")
    session.settings["review_scope_field"] = scope_field
    sheet = tmp_path / ("%s.csv" % tag)
    with open(sheet, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    report_dir = tmp_path / ("r_" + tag)
    code = cli.main(["run", "--project", "storm", "--sheet", str(sheet), "--report", str(report_dir)],
                    connect=lambda: session)
    report = json.load(open(report_dir / "ingest_report.json"))
    jobs = [json.load(open(a)) for a in cli.started[-1] if a.endswith(".job.json")] if cli.started else []
    return sg, code, report, jobs


@pytest.fixture
def plate(tmp_path):
    folder = tmp_path / "client" / "A001C003"
    write_sequence(str(folder), "A001C003", 1001, 1008, fps=24, fill=lambda f: bytes([f % 251]))
    return str(folder)


def test_scope_in_own_field_description_separate(cli, tmp_path, plate):  # noqa: F811
    header = ("Sequence", "Shot", "Scope of Work", "Description", "EXR Path")
    sg, code, report, jobs = run(cli, tmp_path, [
        ["EP_3", "STRM_E3_0214", "Remove boom mic; sky replacement", "Wide on the rooftop at dusk", plate]],
        header=header)
    assert code == 0, report
    shot = sg.db["Shot"][0]
    assert shot["sg_scope_of_work"] == "Remove boom mic; sky replacement"
    assert shot["description"] == "Wide on the rooftop at dusk"
    assert "notes" not in shot
    slate = jobs[0]["slate"]
    assert slate["SCOPE"] == "Remove boom mic; sky replacement"
    assert slate["SHOT_DESCRIPTION"] == "Wide on the rooftop at dusk"
    assert jobs[0]["scope"] == "Remove boom mic; sky replacement"


def test_rerun_updates_scope_keeps_production_description(cli, tmp_path, plate):  # noqa: F811
    sg, code, _r, _j = run(cli, tmp_path, [["EP_3", "STRM_E3_0214", "Old scope", plate]], tag="a")
    assert code == 0
    sg.db["Shot"][0]["description"] = "Production's own description"   # typed in the web app
    sg, code, report, _j = run(cli, tmp_path, [["EP_3", "STRM_E3_0214", "New scope", plate]], sg=sg, tag="b")
    assert code == 0, report
    shot = sg.db["Shot"][0]
    assert shot["sg_scope_of_work"] == "New scope"
    assert shot["description"] == "Production's own description"
    assert len(sg.db["Shot"]) == 1 and len(sg.db["Version"]) == 1


def test_slate_shot_description_falls_back_to_shotgrid(cli, tmp_path, plate):  # noqa: F811
    sg = FakeSG()
    sg.db["Sequence"] = [{"type": "Sequence", "id": 107, "code": "EP_3"}]
    sg.db["Shot"] = [{"type": "Shot", "id": 1241, "code": "STRM_E3_0214", "project": {"type": "Project", "id": 93},
                      "sg_sequence": {"type": "Sequence", "id": 107, "name": "EP_3"},
                      "description": "Wide on the rooftop at dusk"}]
    sg, code, report, jobs = run(cli, tmp_path, [["EP_3", "STRM_E3_0214", "Sky replacement", plate]], sg=sg)
    assert code == 0, report
    assert jobs[0]["slate"]["SHOT_DESCRIPTION"] == "Wide on the rooftop at dusk"
    assert sg.db["Shot"][0]["description"] == "Wide on the rooftop at dusk"
    assert sg.db["Shot"][0]["sg_scope_of_work"] == "Sky replacement"


def test_missing_field_is_reported_not_silent(cli, tmp_path, plate):  # noqa: F811
    sg, code, report, jobs = run(cli, tmp_path, [["EP_3", "STRM_E3_0214", "Sky replacement", plate]],
                                 with_field=False)
    assert code == 0  # the plate, Shot and Version are still fine
    row = report["rows"][0]
    assert "Scope of Work NOT saved (Shot has no field sg_scope_of_work)" in row["result"]
    shot = sg.db["Shot"][0]
    assert "sg_scope_of_work" not in shot and not shot.get("description")   # never put in Description
    assert jobs[0]["slate"]["SCOPE"] == "Sky replacement"                    # still on the slate


def test_legacy_setting_description_still_works(cli, tmp_path, plate):  # noqa: F811
    header = ("Sequence", "Shot", "Scope of Work", "Description", "EXR Path")
    sg, code, _r, jobs = run(cli, tmp_path, [["EP_3", "STRM_E3_0214", "Sky", "Rooftop", plate]],
                             header=header, scope_field="description", with_field=False)
    assert code == 0
    assert sg.db["Shot"][0]["description"] == "Sky"      # the scope owns description here
    assert jobs[0]["slate"]["SHOT_DESCRIPTION"] == "Rooftop"
