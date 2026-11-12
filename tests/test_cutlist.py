"""Editorial cut lists: EDL / FCP7 XML / FCPX / OTIO parsing, shot names,
timecode alignment to the plate, items and plate search."""
import importlib
import json
import os
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
sys.path.insert(0, HERE)
from exr_fixture import write_sequence  # noqa: E402

EDL = """TITLE: STORM_EP1_CUT_v012
FCM: NON-DROP FRAME

001  A001C003 V     C        01:00:10:00 01:00:13:13 00:59:58:00 01:00:01:13
* FROM CLIP NAME: STRM_E1_0010_plate_v002.mov
*ASC_SOP (1.02 1.0 0.98)(0.0 0.0 0.01)(1.0 1.0 1.0)
*ASC_SAT 0.9

002  AX       AA    C        00:00:00:00 00:00:05:00 01:00:01:13 01:00:06:13

002  A002C001 V     C        01:20:00:00 01:20:05:00 01:00:01:13 01:00:06:13
* LOC: 01:00:02:00 YELLOW  STRM_E1_0020 sky
* FROM CLIP NAME: A002C001_220101_R1AB

003  A002C001 V     C        01:20:05:00 01:20:05:00 01:00:06:13 01:00:06:13
003  A003C010 V     D    012 02:00:00:00 02:00:02:00 01:00:06:13 01:00:08:13
* FROM CLIP NAME: A002C001
* TO CLIP NAME: strm_e1_0030_bg.####.exr
M2   A003C010       048.0                02:00:00:00

004  B001 V     C        03:00:00:00 03:00:01:00 01:00:08:13 01:00:09:13
* FROM CLIP NAME: titles_card
"""

XMEML = """<?xml version="1.0" encoding="UTF-8"?>
<xmeml version="5"><sequence><name>EP1 cut</name>
<rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
<timecode><frame>86400</frame></timecode>
<media><video><track>
 <clipitem id="c1"><name>STRM_E1_0010</name><start>0</start><end>85</end><in>12</in><out>97</out>
  <file id="f1"><name>STRM_E1_0010.mov</name><pathurl>file://localhost/OSMOR/plates/STRM_E1_0010.mov</pathurl>
   <timecode><frame>864240</frame></timecode></file></clipitem>
 <clipitem id="c2"><name>A002C001</name><start>85</start><end>205</end><in>0</in><out>120</out>
  <file id="f2"><name>A002C001.mov</name></file>
  <marker><name>STRM_E1_0020</name></marker></clipitem>
 <clipitem id="c3"><name>STRM_E1_0040</name><enabled>FALSE</enabled><start>205</start><end>300</end><in>0</in><out>95</out></clipitem>
</track></video></media></sequence></xmeml>
"""

FCPXML = """<?xml version="1.0" encoding="UTF-8"?>
<fcpxml version="1.10"><resources>
 <format id="r1" frameDuration="1/25s" width="1920" height="1080"/>
 <asset id="a1" name="STRM_E1_0010" start="3600s"><media-rep kind="original-media" src="file:///plates/STRM_E1_0010.mov"/></asset>
</resources><library><event><project name="EP1"><sequence format="r1" tcStart="3600s"><spine>
 <asset-clip ref="a1" name="STRM_E1_0010" offset="3600s" duration="3s" start="3602s"/>
 <gap offset="3603s" duration="1s"/>
 <clip name="pickup" offset="3604s" duration="2s" start="0s"><marker start="0s" value="STRM_E1_0050"/></clip>
</spine></sequence></project></event></library></fcpxml>
"""


def _otio():
    def rt(v, r=24):
        return {"OTIO_SCHEMA": "RationalTime.1", "value": v, "rate": r}

    def clip(name, start, dur, url=None, markers=()):
        return {"OTIO_SCHEMA": "Clip.2", "name": name,
                "source_range": {"OTIO_SCHEMA": "TimeRange.1", "start_time": rt(start), "duration": rt(dur)},
                "media_references": {"DEFAULT_MEDIA": {"OTIO_SCHEMA": "ExternalReference.1",
                                                       "target_url": url}},
                "active_media_reference_key": "DEFAULT_MEDIA",
                "markers": [{"OTIO_SCHEMA": "Marker.2", "name": m} for m in markers]}

    return json.dumps({"OTIO_SCHEMA": "Timeline.1", "name": "EP1",
                       "global_start_time": rt(86400),
                       "tracks": {"OTIO_SCHEMA": "Stack.1", "children": [
                           {"OTIO_SCHEMA": "Track.1", "kind": "Video", "children": [
                               clip("STRM_E1_0010_comp_v003", 86412, 69, "file:///p/STRM_E1_0010.%04d.exr"),
                               {"OTIO_SCHEMA": "Gap.1", "source_range": {"start_time": rt(0), "duration": rt(10)}},
                               {"OTIO_SCHEMA": "Transition.1", "name": "x"},
                               clip("A005", 0, 50, markers=["STRM_E1_0060"])]},
                           {"OTIO_SCHEMA": "Track.1", "kind": "Audio", "children": [clip("aud", 0, 500)]}]}})


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_cut")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_cut", pkg)
    yield types.SimpleNamespace(cut=importlib.import_module("tkhe_cut.cutlist"),
                                plan=importlib.import_module("tkhe_cut.ingest_plan"),
                                scan=importlib.import_module("tkhe_cut.ingest_scan"))
    for n in [n for n in sys.modules if n.startswith("tkhe_cut")]:
        del sys.modules[n]


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_timecode_round_trip_and_drop_frame(mods):
    c = mods.cut
    assert c.tc_to_frames("01:00:00:00", 24) == 86400
    assert c.frames_to_tc(86412, 24) == "01:00:00:12"
    assert c.tc_to_frames("00:01:00;02", 29.97) == 1800
    for f in (0, 1799, 1800, 17982, 107892):
        assert c.tc_to_frames(c.frames_to_tc(f, 29.97, drop=True), 29.97) == f


def test_edl_events_names_dissolves_audio_cdl_speed(mods, tmp_path):
    c = mods.cut
    cut = c.load(_write(tmp_path, "cut.edl", EDL))
    assert cut.title == "STORM_EP1_CUT_v012" and cut.format == "edl"
    assert [e.index for e in cut.events] == [1, 2, 3, 4]       # audio and zero-length lines gone
    e1, e2, e3, e4 = cut.events
    assert e1.duration == 85 and e1.src_in == c.tc_to_frames("01:00:10:00", 24)
    assert e1.cdl["slope"] == [1.02, 1.0, 0.98] and e1.cdl["sat"] == 0.9
    assert e2.locators == ["STRM_E1_0020 sky"]
    assert e3.name == "strm_e1_0030_bg.####.exr" and e3.duration == 48 and e3.speed == 2.0
    by_shot = c.name_events(cut, c.ShotMatcher())
    assert list(by_shot) == ["STRM_E1_0010", "STRM_E1_0020", "STRM_E1_0030"]
    assert e4.shot is None


def test_xmeml_fcpxml_otio(mods, tmp_path):
    c = mods.cut
    x = c.load(_write(tmp_path, "cut.xml", XMEML))
    assert x.format == "xml" and len(x.events) == 2 and x.fps == 24.0
    assert x.events[0].path == "/OSMOR/plates/STRM_E1_0010.mov"
    assert x.events[0].src_in == 864252 and x.events[0].rec_in == 86400 and x.events[0].duration == 85
    assert c.ShotMatcher().find(x.events[1].texts()) == "STRM_E1_0020"
    f = c.load(_write(tmp_path, "cut.fcpxml", FCPXML))
    assert f.fps == 25.0 and [e.duration for e in f.events] == [75, 50]
    assert f.events[0].src_in == 90050 and f.events[1].rec_in - f.events[0].rec_in == 100
    assert c.ShotMatcher().find(f.events[1].texts()) == "STRM_E1_0050"
    o = c.load(_write(tmp_path, "cut.otio", _otio()))
    assert [e.duration for e in o.events] == [69, 50] and o.events[1].rec_in == 86400 + 69 + 10
    assert o.events[0].path == "/p/STRM_E1_0010.%04d.exr"
    names = c.name_events(o, c.ShotMatcher())
    assert list(names) == ["STRM_E1_0010", "STRM_E1_0060"]
    with pytest.raises(ValueError):
        c.load(_write(tmp_path, "cut.txt", "x"))


def test_align_by_timecode_by_handles_and_short_plate(mods):
    c = mods.cut
    ev = c.CutEvent(1, rec_in=0, rec_out=85, src_in=c.tc_to_frames("01:00:10:00", 24), fps=24)
    plate_tc = c.tc_to_frames("01:00:09:16", 24)  # plate starts 8 frames before the cut
    assert c.align(ev, 1001, 1101, plate_tc, handles=4)[:3] == (1009, 1093, "timecode")
    cut_in, cut_out, method, errors, notes = c.align(ev, 1001, 1101, None, handles=4)
    assert (cut_in, cut_out, method, errors) == (1005, 1089, "handles", [])
    cut_in, cut_out, method, errors, notes = c.align(ev, 1001, 1080, None, handles=8)
    assert errors == ["plate is 13 frame(s) short of the cut: the cut needs 1009-1093, the plate has 1001-1080"]
    far = c.align(ev, 1001, 1101, c.tc_to_frames("05:00:00:00", 24), handles=8)
    assert far[2] == "handles" and "outside the plate's timecode" in far[4][0]


def test_apply_to_items_and_find_plates(mods, tmp_path):
    c, plan, scan = mods.cut, mods.plan, mods.scan
    write_sequence(str(tmp_path / "plates" / "EP_1" / "STRM_E1_0010"), "STRM_E1_0010", 1001, 1100,
                   timecode=lambda f: (1, 0, 9, 16) if f == 1001 else None, fps=24)
    write_sequence(str(tmp_path / "plates" / "EP_1" / "STRM_E1_0020"), "STRM_E1_0020_bg", 1001, 1050)
    seqs, _ = scan.find_sequences([str(tmp_path / "plates" / "EP_1" / "STRM_E1_0010")])
    item = plan.PlanItem(seqs[0])
    item.shot_code = "STRM_E1_0010"
    from tkhe_cut import exr_header
    item.header = exr_header.read_exr_header(seqs[0].first_path)
    other = plan.PlanItem(seqs[0])
    other.shot_code = "STRM_E1_0099"
    cut = c.load(_write(tmp_path, "cut.edl", EDL))
    left = c.apply([item, other], cut, c.ShotMatcher(), handles=8)
    assert item.cut.method == "timecode" and (item.cut.cut_in, item.cut.cut_out) == (1009, 1093)
    assert item.cut.order == 1 and item.cut.rec_in == 1 and item.cut.rec_out == 85
    assert item.cut.src_in_tc == "01:00:10:00" and item.cut.cdl["sat"] == 0.9
    assert other.cut is None and other.cut_notes == ["not in cut.edl"]
    assert [e.shot for e in left] == ["STRM_E1_0020", "STRM_E1_0030", None]
    found = c.find_plates(["STRM_E1_0020", "STRM_E1_0030"], [str(tmp_path / "plates")],
                          scan.find_sequences)
    assert list(found) == ["STRM_E1_0020"] and found["STRM_E1_0020"].first == 1001
