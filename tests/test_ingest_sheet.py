"""Shot sheet ingest: .csv / .xlsx rows -> plates, names, statuses and the
slate tokens the review MOV's slate frame shows."""
import importlib
import os
import sys
import types

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python", "tk_hiero_export"))


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_sheet")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_sheet", pkg)
    yield types.SimpleNamespace(
        sheet=importlib.import_module("tkhe_sheet.ingest_sheet"),
        scan=importlib.import_module("tkhe_sheet.ingest_scan"),
        job=importlib.import_module("tkhe_sheet.review_job"),
    )
    for n in [n for n in sys.modules if n.startswith("tkhe_sheet")]:
        del sys.modules[n]


def _plates(tmp_path, shot, first=1001, last=1003, folder=None):
    folder = tmp_path / (folder or shot)
    folder.mkdir(parents=True, exist_ok=True)
    for f in range(first, last + 1):
        (folder / ("%s.%04d.exr" % (shot, f))).write_bytes(b"x")
    return folder


HEADERS = ["Shot Name", "Plate Path", "Sequence", "Scope of Work", "Submitting For",
           "Status", "Handles", "Vendor", "Episode", "Lens Info"]


def _rows(tmp_path):
    a = _plates(tmp_path, "STRM_E6_1450")
    b = _plates(tmp_path, "STRM_E6_1460")
    return [
        ["STRM_E6_1450", str(a), "EP_6", "Remove rig [wire]; paint out {logo}", "WIP",
         "rdy", "8", "OpenSlate", "106", "35mm"],
        ["STRM_E6_1460", str(b / "STRM_E6_1460.1002.exr"), "", "Sky replacement", "",
         "", "", "OpenSlate", "106", ""],
        ["", "", "", "", "", "", "", "", "", ""],                       # blank: ignored
        ["STRM_E6_1470", str(tmp_path / "missing"), "", "", "", "", "", "", "", ""],
    ]


def test_csv_rows_become_shots_with_slate_tokens(mods, tmp_path):
    import csv
    path = tmp_path / "shots.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADERS)
        writer.writerows(_rows(tmp_path))
    rows, problems = mods.sheet.load(str(path), mods.scan.find_sequences)
    assert [r.fields["shot"] for r in rows] == ["STRM_E6_1450", "STRM_E6_1460"]
    assert len(problems) == 1 and "row 5 (STRM_E6_1470)" in problems[0]
    first = rows[0]
    assert first.sequence.first == 1001 and first.sequence.last == 1003
    assert first.fields["scope"].startswith("Remove rig") and first.fields["handles"] == "8"
    assert first.slate["VENDOR"] == "OpenSlate" and first.slate["LENS_INFO"] == "35mm"
    assert first.slate["SCOPE"] == first.fields["scope"] and first.slate["SUBMITTING_FOR"] == "WIP"
    assert rows[1].sequence.head == "STRM_E6_1460"  # a single frame stands for the sequence


def test_xlsx_first_sheet_numbers_and_semicolon_csv(mods, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(HEADERS)
    for row in _rows(tmp_path):
        sheet.append([int(v) if v.isdigit() and len(v) < 4 else v for v in row])
    book.create_sheet("Notes").append(["ignored"])
    path = tmp_path / "shots.xlsx"
    book.save(str(path))
    rows, problems = mods.sheet.load(str(path), mods.scan.find_sequences)
    assert [r.fields["shot"] for r in rows] == ["STRM_E6_1450", "STRM_E6_1460"]
    assert rows[0].fields["handles"] == "8" and rows[0].slate["EPISODE"] == "106"

    semi = tmp_path / "semi.csv"
    semi.write_text("Shot;Plate\nSTRM_E6_1450;%s\n" % _plates(tmp_path, "STRM_E6_1450"))
    rows, _ = mods.sheet.load(str(semi), mods.scan.find_sequences)
    assert rows[0].fields["shot"] == "STRM_E6_1450"


def test_sheet_without_required_columns_is_refused(mods, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("Name,Folder\nx,y\n")
    with pytest.raises(ValueError) as err:
        mods.sheet.load(str(path), mods.scan.find_sequences)
    assert "Shot" in str(err.value)


def test_folder_with_several_plates_picks_the_shot(mods, tmp_path):
    folder = _plates(tmp_path, "STRM_E6_1450", folder="mixed")
    _plates(tmp_path, "STRM_E6_1460", folder="mixed")
    path = tmp_path / "s.csv"
    path.write_text("Shot,Plate\nSTRM_E6_1460,%s\nOTHER_9999,%s\n" % (folder, folder))
    rows, problems = mods.sheet.load(str(path), mods.scan.find_sequences)
    assert rows[0].sequence.head == "STRM_E6_1460"
    assert "2 EXR sequences" in problems[0]


def test_slate_gets_sheet_columns_but_not_structural_tokens(mods):
    job = mods.job.make_job(version_id=1, shot_id=2, shot="S", version_code="S_p001",
                            plate="/p/S.%04d.exr", first=1001, last=1010, cut_in=1001,
                            cut_out=1010, mov="/m/S.mov", nk="/m/S.nk",
                            submitting_for="Plate ingest",
                            slate={"VENDOR": "OpenSlate", "MOV": "/evil.mov",
                                   "SUBMITTING_FOR": "WIP", "EPISODE": "106"})
    text = mods.job.fill(mods.job.DEFAULT_TEMPLATE, mods.job.slate_values(job))
    assert "VENDOR          OpenSlate" in text and "EPISODE         106" in text
    assert 'file "/m/S.mov"' in text and "/evil.mov" not in text
    assert "SUBMITTING FOR  WIP" in text and "__" not in text
    assert "disable {{frame>=1001}}" in text
