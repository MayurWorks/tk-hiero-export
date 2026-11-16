"""The studio's everyday shot sheet: Sequence, Shot, Scope of Work and the
plate path - written the ways people really write them (any plate column
name, a Nuke Read's text, quotes, EP3 / 3 / blank for EP_3, camera-named
plates). End to end through sx-ingest run, against the fake ShotGrid and
Toolkit of test_headless_ingest."""
import csv
import importlib
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
sys.path.insert(0, HERE)
if PKG not in sys.path:
    sys.path.insert(0, PKG)
from exr_fixture import write_sequence  # noqa: E402
from test_fast_ingest import FakeSG  # noqa: E402
from test_headless_ingest import Session, cli  # noqa: E402,F401

sheet_mod = importlib.import_module("ingest_sheet")
plan_mod = importlib.import_module("ingest_plan")


# -- columns and paths -------------------------------------------------------------------
@pytest.mark.parametrize("header", ["Plate", "Plate Path", "Path", "EXR Path", "Shot EXR Path",
                                    "Image Sequence Path", "EXR image sequence path",
                                    "Plate Location", "Source Folder", "exr"])
def test_any_plate_column_name(header):
    columns = sheet_mod.map_columns(["Sequence", "Shot", "Scope of Work", header])
    assert columns == {"sequence": "Sequence", "shot": "Shot", "scope": "Scope of Work",
                       "plate": header}


def test_exact_names_win_and_sequence_is_never_the_plate():
    assert sheet_mod.map_columns(["Shot", "Notes Path", "Plate"])["plate"] == "Plate"
    assert sheet_mod.map_columns(["Shot", "Sequence", "Sequence Path"]) == {
        "shot": "Shot", "sequence": "Sequence", "plate": "Sequence Path"}
    assert "plate" not in sheet_mod.map_columns(["Shot", "Sequence", "Scope of Work"])


@pytest.mark.parametrize("text, expected", [
    ('"/p/a b/x.####.exr"', "/p/a b/x.####.exr"),
    ("'/p/x'", "/p/x"),
    ("/p/x.####.exr 1001-1100", "/p/x.####.exr"),
    ("/p/x.%04d.exr 1001 - 1100", "/p/x.%04d.exr"),
    ("/p/x.[1001-1100].exr", "/p/x.####.exr"),
    ("file:///p/x.1001.exr", "/p/x.1001.exr"),
    ("  /p/x/  ", "/p/x/"),
    ("/p/x.1001.exr", "/p/x.1001.exr"),
])
def test_clean_plate_path(text, expected):
    assert sheet_mod.clean_plate_path(text) == expected


def test_existing_path_is_left_alone(tmp_path):
    odd = tmp_path / "Reel 1001-1100"
    odd.mkdir()
    assert sheet_mod.clean_plate_path(str(odd)) == str(odd)


def test_ingest_columns_are_not_slate_extras():
    columns = sheet_mod.map_columns(["Sequence", "Shot", "Scope of Work", "EXR Path", "Lens"])
    fields, slate = sheet_mod.row_details(
        {"Sequence": "EP3", "Shot": "STRM_E3_0214", "Scope of Work": "Sky", "EXR Path": "/client/a",
         "Lens": "35mm"}, columns)
    assert fields["sequence"] == "EP3" and fields["plate"] == "/client/a"
    assert slate == {"LENS": "35mm", "SCOPE": "Sky"}


# -- Sequence spellings ----------------------------------------------------------------------
@pytest.fixture
def planner():
    return plan_mod.Planner({"STRM_E1_0010": {"sequence": "EP_1"}}, ["EP_1", "EP_2", "SEQ010"])


@pytest.mark.parametrize("typed, guessed, code, note", [
    ("EP_3", "EP_3", "EP_3", None),
    ("EP3", "EP_3", "EP_3", "read as EP_3"),
    ("ep_3", "EP_3", "EP_3", "read as EP_3"),
    ("3", "EP_3", "EP_3", "read as EP_3"),
    ("03", "EP_3", "EP_3", "read as EP_3"),
    ("E3", "EP_3", "EP_3", "read as EP_3"),
    ("Ep 3", "EP_3", "EP_3", "read as EP_3"),
    ("EP3", None, "EP_3", "read as EP_3"),            # new number, written like EP_1 / EP_2
    ("seq20", None, "SEQ020", "read as SEQ020"),       # zero padding like SEQ010
    ("ep_2", "EP_3", "EP_2", "the shot name suggests EP_3"),
    ("EP_4", "EP_3", "EP_4", "the shot name suggests EP_3"),
    ("Reel A", None, "Reel A", None),
    ("", "EP_3", None, None),
])
def test_conform_sequence(planner, typed, guessed, code, note):
    got, got_note = planner.conform_sequence(typed, "STRM_E3_0214", guessed)
    assert got == code
    assert (note is None and got_note is None) or (note and note in got_note)


def test_existing_shot_keeps_its_sequence(planner):
    assert planner.conform_sequence("1", "STRM_E1_0010", "EP_1")[0] == "EP_1"


def test_sequence_from_the_shot_name_not_a_folder(planner):
    assert planner.sequence_for_shot("STRM_E3_0214") == "EP_3"
    assert planner.sequence_for_shot("A001C003_230101_R1AB") is None
    assert planner.sequence_for_shot("") is None


# -- end to end ------------------------------------------------------------------------------------
def _write(path, rows, xlsx=False):
    header = ["Sequence", "Shot", "Scope of Work", "EXR Path"]
    if xlsx:
        openpyxl = pytest.importorskip("openpyxl")
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(header)
        for row in rows:
            sheet.append(row)
        book.save(path)
    else:
        with open(path, "w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            writer.writerows(rows)
    return str(path)


@pytest.mark.parametrize("xlsx", [False, True])
def test_four_column_sheet_ingests_into_ep_3(cli, tmp_path, xlsx):  # noqa: F811
    client = tmp_path / "client"
    # camera-named plates: the shot name, not the file name, gives the Sequence
    write_sequence(str(client / "r1"), "A001C003_230101_R1AB", 1001, 1010, fps=24,
                   fill=lambda f: bytes([f % 251]))
    write_sequence(str(client / "r2"), "A002C001_230101_R1AB", 1001, 1010, fps=24,
                   fill=lambda f: bytes([f % 251]))
    write_sequence(str(client / "r3"), "B001C010_230102_R2CD", 1001, 1012, fps=24,
                   fill=lambda f: bytes([f % 251]))
    write_sequence(str(client / "r4"), "B002C004_230102_R2CD", 1001, 1012, fps=24,
                   fill=lambda f: bytes([f % 251]))
    rows = [
        ["EP_3", "STRM_E3_0214", "Remove boom mic, sky replacement", str(client / "r1")],
        ["EP3", "STRM_E3_0215", "Paint out crew reflection",
         str(client / "r2" / "A002C001_230101_R1AB.####.exr") + " 1001-1010"],
        ["3", "STRM_E3_0216", "Monitor comp", '"%s"' % (client / "r3" / "B001C010_230102_R2CD.[1001-1012].exr")],
        ["", "STRM_E3_0217", "Wire removal", str(client / "r4" / "B002C004_230102_R2CD.1001.exr")],
    ]
    sheet = _write(tmp_path / ("shots.xlsx" if xlsx else "shots.csv"), rows, xlsx)
    sg = FakeSG()
    sg.db["Sequence"] = []
    session = Session(sg, tmp_path / "jobs")
    code = cli.main(["run", "--project", "storm", "--sheet", sheet, "--report", str(tmp_path / "r")],
                    connect=lambda: session)
    report = json.load(open(tmp_path / "r" / "ingest_report.json"))
    assert code == 0, report
    assert [s["code"] for s in sg.db["Sequence"]] == ["EP_3"]
    shots = dict((s["code"], s) for s in sg.db["Shot"])
    assert sorted(shots) == ["STRM_E3_0214", "STRM_E3_0215", "STRM_E3_0216", "STRM_E3_0217"]
    for code_, row in zip(sorted(shots), rows):
        shot = shots[code_]
        assert shot["sg_sequence"]["name"] == "EP_3"
        assert shot["description"] == row[2]
        folder = tmp_path / "jobs" / "Projects" / "Plates" / "EP_3" / code_
        assert (folder / ("%s.1001.exr" % code_)).is_file()
    assert not (tmp_path / "jobs" / "Projects" / "Plates" / "EP3").exists()
    assert not (tmp_path / "jobs" / "Projects" / "Plates" / "3").exists()
    versions = dict((v["code"], v) for v in sg.db["Version"])
    assert versions["STRM_E3_0216"]["sg_path_to_movie"].endswith(
        "/Plates/EP_3/STRM_E3_0216/mov/HD/STRM_E3_0216.mov")
    jobs = [a for a in cli.started[0] if a.endswith(".job.json")]
    assert len(jobs) == 4
    for path in jobs:
        slate = json.load(open(path))["slate"]
        assert slate["SEQUENCE"] == "EP_3" and slate["SCOPE"]
        assert not any("client" in str(v) for v in slate.values())     # no source path on the slate
    notes = dict((r["shot"], " ".join(r.get("notes") or [])) for r in report["rows"])
    assert "Sequence 'EP3' from the sheet read as EP_3" in notes["STRM_E3_0215"]
    assert "Sequence '3' from the sheet read as EP_3" in notes["STRM_E3_0216"]
    assert "read as" not in notes["STRM_E3_0214"] + notes["STRM_E3_0217"]


# -- a plate column picked by its header must hold paths --------------------------------------------
@pytest.mark.parametrize("headers, row, plate", [
    (["Shot", "Shoot Location", "Director", "EXR Path"],
     {"Shoot Location": "Rooftop", "Director": "J. Smith", "EXR Path": "/in/a"}, "EXR Path"),
    (["Shot", "Location", "Folder"], {"Location": "Mumbai", "Folder": "/in/x"}, "Folder"),
    (["Shot", "Source Folder", "Plate Location"], {"Source Folder": "/a", "Plate Location": "/b"}, "Plate Location"),
    (["Shot", "Directory"], {"Directory": "/in/x"}, "Directory"),
    (["Shot", "Shoot Location"], {"Shoot Location": "Rooftop"}, None),
    (["Shot", "Director"], {"Director": "/odd/but/a/path"}, None),
])
def test_plate_column_ranking_and_values(headers, row, plate):
    assert sheet_mod.map_columns(headers, [row]).get("plate") == plate


def test_sheet_without_a_path_column_says_so(tmp_path):
    sheet = tmp_path / "s.csv"
    sheet.write_text("Shot,Shoot Location\nSTRM_E3_0214,Rooftop\n")
    with pytest.raises(ValueError, match="needs a Plate column"):
        sheet_mod.load(str(sheet), lambda *a, **k: [])
