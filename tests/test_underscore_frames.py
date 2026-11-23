"""Plates numbered with an underscore (STRM_E3_0214_1002.exr) ingest exactly like
dot-numbered ones (STRM_E3_0214.1002.exr), and land as <Shot>.####.exr."""
import os

import pytest

from exr_fixture import write_exr
from test_headless_ingest import FakeSG, Session, cli  # noqa: F401


def _underscore_plate(folder, name, first, last):
    os.makedirs(str(folder), exist_ok=True)
    for f in range(first, last + 1):
        write_exr(os.path.join(str(folder), "%s_%04d.exr" % (name, f)), fps=24, fill=bytes([f % 251]))


def test_underscore_numbered_plate_ingests_to_shot_named_dot_frames(cli, tmp_path):
    plates = tmp_path / "plates" / "EP_3" / "STRM_E3_0214"
    _underscore_plate(plates, "STRM_E3_0214", 1001, 1010)
    sg = FakeSG()
    session = Session(sg, tmp_path / "jobs")
    code = cli.main(["run", "--project", "storm", "--plates", str(plates), "--report", str(tmp_path / "r")],
                    connect=lambda: session)
    assert code == 0
    folder = tmp_path / "jobs" / "Projects" / "Plates" / "EP_3" / "STRM_E3_0214"
    assert sorted(p.name for p in folder.glob("*.exr"))[:2] == ["STRM_E3_0214.1001.exr", "STRM_E3_0214.1002.exr"]
    assert len(list(folder.glob("*.exr"))) == 10
    assert sg.db["Version"][0]["code"] == "STRM_E3_0214"


# ---- the scanner, the publish name and the Hiero clip, for every separator --------------
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
if PKG not in sys.path:
    sys.path.insert(0, PKG)


@pytest.mark.parametrize("sep", [".", "_", "-"])
def test_every_separator_is_one_sequence_named_the_same(tmp_path, sep):
    import ingest_scan
    for f in range(1001, 1006):
        (tmp_path / ("STRM_E3_0214%s%04d.exr" % (sep, f))).write_bytes(b"x")
    for target in ([str(tmp_path)], [str(tmp_path / ("STRM_E3_0214%s1003.exr" % sep))],
                   [str(tmp_path / ("STRM_E3_0214%s####.exr" % sep))]):
        sequences, skipped = ingest_scan.find_sequences(target)
        assert skipped == [] and len(sequences) == 1
        seq = sequences[0]
        assert (seq.head, seq.sep, seq.first, seq.last, seq.count) == ("STRM_E3_0214", sep, 1001, 1005, 5)
        assert seq.hash_pattern.endswith("STRM_E3_0214%s####.exr" % sep)
        assert seq.media_sources == [seq.hash_pattern, seq.pattern, seq.first_path]


def test_two_shots_in_one_folder_stay_two_sequences(tmp_path):
    import ingest_scan
    for shot in ("STRM_E3_0214", "STRM_E3_0215"):
        for f in range(1001, 1004):
            (tmp_path / ("%s_%04d.exr" % (shot, f))).write_bytes(b"x")
    sequences, _ = ingest_scan.find_sequences([str(tmp_path)])
    assert [s.head for s in sequences] == ["STRM_E3_0214", "STRM_E3_0215"] and all(s.count == 3 for s in sequences)


@pytest.mark.parametrize("name", ["STRM_E3_0214_%04d.exr", "STRM_E3_0214-%04d.exr", "STRM_E3_0214.%04d.exr",
                                  "STRM_E3_0214_####.exr", "STRM_E3_0214.####.exr"])
def test_publish_name_drops_the_frame_token_for_any_separator(name):
    import plate_publish
    assert plate_publish.publish_name("/p/" + name) == "STRM_E3_0214.exr"


def _fake_hiero(monkeypatch, readable):
    """A hiero.core whose MediaSource only understands the forms in ``readable``
    ({source: frames})."""
    core = types.ModuleType("hiero.core")
    calls = []

    class MediaSource(object):
        def __init__(self, path):
            calls.append(path)
            self.path = path

    class Clip(object):
        def __init__(self, source):
            self.source = source

        def duration(self):
            return readable.get(self.source.path, 0)

    core.MediaSource, core.Clip = MediaSource, Clip
    hiero = types.ModuleType("hiero")
    hiero.core = core
    monkeypatch.setitem(sys.modules, "hiero", hiero)
    monkeypatch.setitem(sys.modules, "hiero.core", core)
    return calls


def _sequence(tmp_path, sep="_"):
    import ingest_scan
    for f in range(1001, 1011):
        (tmp_path / ("STRM_E3_0214%s%04d.exr" % (sep, f))).write_bytes(b"x")
    return ingest_scan.find_sequences([str(tmp_path)])[0][0]


def test_hiero_gets_the_first_form_that_reads_every_frame(tmp_path, monkeypatch):
    import ingest_timeline
    seq = _sequence(tmp_path)
    calls = _fake_hiero(monkeypatch, {seq.first_path: 10})           # only the first frame resolves it
    clip, duration = ingest_timeline._read_clip(seq)
    assert duration == 10 and clip.source.path == seq.first_path and calls == seq.media_sources
    calls = _fake_hiero(monkeypatch, {seq.hash_pattern: 10})          # the #### pattern: no more tries
    assert ingest_timeline._read_clip(seq)[1] == 10 and calls == [seq.hash_pattern]


def test_hiero_partial_read_is_used_and_logged_and_nothing_read_fails(tmp_path, monkeypatch):
    import ingest_timeline
    seq = _sequence(tmp_path)
    said = []
    _fake_hiero(monkeypatch, {seq.pattern: 4})
    assert ingest_timeline._read_clip(seq, said.append)[1] == 4 and "4 of 10 frames" in said[0]
    _fake_hiero(monkeypatch, {})
    with pytest.raises(ValueError, match="Hiero read no frames.*tried"):
        ingest_timeline._read_clip(seq)
