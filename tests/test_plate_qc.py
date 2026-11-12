"""Plate QC on real (tiny) EXR files: headers, cut-short frames, black-ish
frames, identical neighbours, consistency and project expectations."""
import importlib
import os
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
sys.path.insert(0, HERE)
from exr_fixture import write_exr, write_sequence  # noqa: E402


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_qc")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_qc", pkg)
    yield types.SimpleNamespace(qc=importlib.import_module("tkhe_qc.plate_qc"),
                                exr=importlib.import_module("tkhe_qc.exr_header"),
                                scan=importlib.import_module("tkhe_qc.ingest_scan"))
    for n in [n for n in sys.modules if n.startswith("tkhe_qc")]:
        del sys.modules[n]


def _seq(mods, folder):
    seqs, _ = mods.scan.find_sequences([str(folder)])
    assert len(seqs) == 1
    return seqs[0]


def test_header_reads_timecode_channels_compression_and_completeness(mods, tmp_path):
    p = write_exr(str(tmp_path / "a.exr"), 4448, 3096, "dwaa", fps=24, timecode=(1, 0, 10, 12),
                  channels=("A", "B", "G", "R"))
    h = mods.exr.read_exr_header(p)
    assert (h["width"], h["height"], h["fps"], h["compression"]) == (4448, 3096, 24.0, "dwaa")
    assert h["timecode"] == (1, 0, 10, 12, False) and h["channels"] == ["A", "B", "G", "R"]
    assert mods.exr.is_complete(p) is True
    short = write_exr(str(tmp_path / "b.exr"), 4448, 3096, "dwaa", truncate_by=150)
    assert mods.exr.is_complete(short) is False
    tc = mods.exr.encode_timecode(23, 59, 59, 23, True)
    assert mods.exr.decode_timecode(tc) == (23, 59, 59, 23, True)


def test_clean_plate_passes_with_notes(mods, tmp_path):
    write_sequence(str(tmp_path / "p"), "STRM_E1_0010", 1001, 1012, compression="piz",
                   fps=24, timecode=(1, 0, 0, 0), fill=lambda f: bytes([f % 251]))
    res = mods.qc.check_plate(_seq(mods, tmp_path / "p"), expect={"fps": 24})
    assert res.errors == [] and res.warnings == [], res.findings
    assert res.summary() == "ok" and "source timecode 01:00:00:00" in res.notes
    assert res.stats["checked_complete"] == 12  # every frame (deep)
    shallow = mods.qc.check_plate(_seq(mods, tmp_path / "p"), settings={"deep": False})
    assert shallow.stats["checked_complete"] == 3 and shallow.errors == []


def test_cut_short_and_tiny_frames(mods, tmp_path):
    def trunc(f):
        return 120 if f == 1005 else 0

    def size(f):
        return 20 if f == 1008 else 400

    write_sequence(str(tmp_path / "p"), "S", 1001, 1010, compression="zip", height=64,
                   chunk_bytes=size, truncate_by=trunc, fill=lambda f: bytes([f % 251]))
    res = mods.qc.check_plate(_seq(mods, tmp_path / "p"))
    assert res.errors == ["1 frame(s) cut short (interrupted copy or render?): 1005"]
    assert res.warnings == ["1 frame(s) far smaller than the rest (black or damaged?): 1008"]
    assert res.summary().startswith("FAIL: 1 frame(s) cut short")


def test_identical_neighbours_and_resolution_change(mods, tmp_path):
    def fill(f):
        return b"z" if f in (1003, 1004) else bytes([f % 251])

    write_sequence(str(tmp_path / "p"), "S", 1001, 1006, fill=fill,
                   width=lambda f: 64 if f < 1006 else 32)
    res = mods.qc.check_plate(_seq(mods, tmp_path / "p"))
    assert any("resolution changes inside the plate: 64x48 at 1001, 32x48 at 1006" in e for e in res.errors)
    assert "1 frame(s) identical to the frame before (held or duplicated): 1004" in res.warnings


def test_project_expectations_and_channels(mods, tmp_path):
    write_sequence(str(tmp_path / "p"), "S", 1, 4, fps=25, channels=("Z",), overscan=8,
                   fill=lambda f: bytes([f]))
    res = mods.qc.check_plate(_seq(mods, tmp_path / "p"), expect={"fps": 24, "width": 1920, "height": 1080})
    assert res.errors == ["no R, G, B channels (found Z)"]
    assert "plate is 25 fps, the project 24 fps" in res.warnings
    assert "plate starts at 1, not 1001" in res.notes
    assert "plate is 64x48, the project format 1920x1080" in res.notes
    assert any("overscan" in n for n in res.notes)


def test_unreadable_first_frame(mods, tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    for f in (1001, 1002):
        (d / ("S.%04d.exr" % f)).write_bytes(b"not an exr at all")
    res = mods.qc.check_plate(_seq(mods, d))
    assert res.errors == ["frame 1001 is not a readable EXR"]


def test_big_header_needs_a_second_read(mods, tmp_path):
    p = write_exr(str(tmp_path / "big.exr"), channels=["layer%03d.R" % i for i in range(4000)])
    h = mods.exr.read_exr_header(p)
    assert h and len(h["channels"]) == 4000 and h["header_size"] > (1 << 16)
    assert mods.exr.is_complete(p) is True
