"""The ingest works on several shots at once and starts each MOV while the
plate is still copying: Shots first (everything depends on them), then per
shot Version -> MOV handed to the renderer -> copy -> PublishedFile, with
``parallel_shots`` shots in flight; the review worker takes MOV jobs as they
come (spool) and the Hiero export path keeps only its own tasks."""
import os
import sys
import threading
import time
import types

import pytest

from test_fast_ingest import (FakeSG, FakeTK, _plate_folder, _project, _source,  # noqa: F401
                              mods, run)

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))


# ---------------------------------------------------------------- the engine
def _slow_copy(mods, monkeypatch, seconds, log):
    real = mods.fast.copy_frames

    def copy(source, destination, frames, offset=0, workers=8, progress=None):
        log.append(("copy start", os.path.basename(os.path.dirname(destination)), time.time()))
        time.sleep(seconds)
        out = real(source, destination, frames, offset, workers, progress)
        log.append(("copy end", os.path.basename(os.path.dirname(destination)), time.time()))
        return out

    monkeypatch.setattr(mods.fast, "copy_frames", copy)


def test_shots_are_worked_on_at_the_same_time(mods, tmp_path, run, monkeypatch):
    cfg, root = _project(tmp_path)
    items = [_source(mods, tmp_path, "STRM_E3_%04d" % n, "clip") for n in (10, 20, 30)]
    log = []
    _slow_copy(mods, monkeypatch, 0.4, log)
    started = time.time()
    results, sg, tk = run(items, parallel_shots=3, **cfg)
    took = time.time() - started
    assert all(r.ok for r in results), [r.message for r in results]
    assert took < 1.0, took                                       # 3 x 0.4 s one after the other is 1.2 s
    starts = [t for kind, _s, t in log if kind == "copy start"]
    ends = [t for kind, _s, t in log if kind == "copy end"]
    assert max(starts) < min(ends)                                # all three copies overlapped
    assert len(sg.db["Version"]) == 3 and len(sg.db["PublishedFile"]) == 3


def test_one_at_a_time_when_asked(mods, tmp_path, run, monkeypatch):
    cfg, root = _project(tmp_path)
    items = [_source(mods, tmp_path, "STRM_E3_%04d" % n, "clip") for n in (10, 20)]
    log = []
    _slow_copy(mods, monkeypatch, 0.2, log)
    results, sg, tk = run(items, parallel_shots=1, **cfg)
    assert all(r.ok for r in results)
    kinds = [k for k, _s, _t in log]
    assert kinds == ["copy start", "copy end", "copy start", "copy end"]


def test_the_mov_is_handed_over_before_the_plate_is_copied(mods, tmp_path, run, monkeypatch):
    cfg, root = _project(tmp_path)
    item = _source(mods, tmp_path, "STRM_E3_0214", "A003C012")
    log = []
    _slow_copy(mods, monkeypatch, 0.2, log)
    handed = []

    def sink(job_path):
        handed.append((job_path, time.time(), os.listdir(_plate_folder(root, "STRM_E3_0214"))))
        return True

    results, sg, tk = run([item], run_kwargs={"mov_sink": sink}, **cfg)
    r = results[0]
    assert r.ok and r.mov_started and handed[0][0] == r.job
    copy_start = [t for kind, _s, t in log if kind == "copy start"][0]
    assert handed[0][1] <= copy_start                             # MOV first, then the copy
    assert not [n for n in handed[0][2] if n.endswith(".exr")]     # not one frame copied yet
    job = mods.job.read_job(r.job)
    assert job["plate"] == item.sequence.pattern                 # renders the source frames
    assert job["plate_project"].endswith("STRM_E3_0214.%04d.exr")
    assert set(r.timing) >= {"version", "copy", "publish"}


def test_shots_come_first_and_on_shots_is_told(mods, tmp_path, run):
    cfg, root = _project(tmp_path)
    items = [_source(mods, tmp_path, "STRM_E3_%04d" % n, "clip") for n in (10, 20)]
    seen = []

    def on_shots(results):
        seen.append(([r.shot["code"] for r in results], len(sg_ref[0].db["Version"])))

    sg = FakeSG()
    sg_ref = [sg]
    results, sg, tk = run(items, sg=sg, run_kwargs={"on_shots": on_shots}, **cfg)
    assert seen == [(["STRM_E3_0010", "STRM_E3_0020"], 0)]       # both Shots exist, no Version yet


def test_a_failing_sink_never_stops_the_shot(mods, tmp_path, run):
    cfg, root = _project(tmp_path)

    def sink(job_path):
        raise RuntimeError("worker could not start")

    results, sg, tk = run([_source(mods, tmp_path, "STRM_E3_0214", "clip")], run_kwargs={"mov_sink": sink}, **cfg)
    assert results[0].ok and results[0].job and not results[0].mov_started


def test_each_thread_gets_its_own_shotgrid_connection(mods, tmp_path):
    main = FakeSG()
    made = []

    class TK(FakeTK):
        @property
        def shotgun(self):
            made.append(threading.current_thread().name)
            return main  # tk-core gives every thread its own; here one fake serves all

    engine = mods.fast.FastIngest(main, TK(main), None, {"type": "Project", "id": 93}, {})
    assert engine.sg is main and made == []                      # the calling thread: the given one
    out = []
    worker = threading.Thread(target=lambda: out.append((engine.sg, engine.sg)), name="w1")
    worker.start()
    worker.join()
    assert made == ["w1"] and out[0][0] is out[0][1]             # asked once per thread, then reused
    plain = mods.fast.FastIngest(main, FakeTK(main), None, {"type": "Project", "id": 93}, {})
    worker = threading.Thread(target=lambda: out.append(plain.sg))
    worker.start()
    worker.join()
    assert out[-1] is main                                       # a tk without .shotgun: the given one


def test_copy_threads_are_shared_by_the_shots(mods, tmp_path, run, monkeypatch):
    cfg, root = _project(tmp_path)
    items = [_source(mods, tmp_path, "STRM_E3_%04d" % n, "clip") for n in (10, 20, 30, 40)]
    seen = []
    real = mods.fast.copy_frames
    monkeypatch.setattr(mods.fast, "copy_frames", lambda s, d, f, o=0, w=8, p=None: seen.append(w) or real(s, d, f, o, w, p))
    run(items, parallel_shots=4, copy_workers=8, **cfg)
    assert seen == [2, 2, 2, 2]                                   # 8 in all, at least 2 each


# ---------------------------------------------------------------- the review worker's spool
@pytest.fixture
def worker(mods):
    return mods.worker


def test_spool_renders_jobs_handed_over_while_it_runs(worker, tmp_path):
    spool = str(tmp_path / "spool")
    os.makedirs(spool)
    worker.spool_add(spool, "/jobs/a.job.json", 1)
    rendered, ticks = [], []

    def run_one(path):
        rendered.append(path)
        return True

    def sleep(_s):
        ticks.append(1)
        if len(ticks) == 2:
            worker.spool_add(spool, "/jobs/b.job.json", 2)      # handed over later in the ingest
        if len(ticks) == 4:
            worker.spool_close(spool)

    results = worker.spool_jobs(spool, run_one, 2, sleep=sleep)
    assert rendered == ["/jobs/a.job.json", "/jobs/b.job.json"] and results == [True, True]
    assert sorted(os.listdir(spool)) == ["000001.taken", "000002.taken", "CLOSED"]


def test_spool_gives_up_when_the_ingest_never_closes(worker, tmp_path):
    spool = str(tmp_path / "spool")
    os.makedirs(spool)
    clock = [0]

    def sleep(s):
        clock[0] += 3600

    assert worker.spool_jobs(spool, lambda p: True, 1, sleep=sleep, clock=lambda: clock[0], idle=7200) == []


def test_worker_main_takes_a_spool(worker, tmp_path, monkeypatch):
    spool = str(tmp_path / "spool")
    os.makedirs(spool)
    worker.spool_close(spool)
    seen = []
    monkeypatch.setattr(worker, "spool_jobs", lambda folder, run, workers: seen.append((folder, workers)) or [])
    assert worker.main(["--nuke", "/apps/Nuke", "--workers", "3", "--spool", spool]) == 0
    assert seen == [(spool, 3)]
    with pytest.raises(SystemExit):
        worker.main(["--nuke", "/apps/Nuke"])                      # neither jobs nor a spool


# ---------------------------------------------------------------- the dispatch stream
def _dispatch(mods, tmp_path, **settings):
    started = []
    s = {"mode": "local", "nuke": "/apps/Nuke15.2", "workers": 2, "python": "/usr/bin/python3",
         "log_folder": str(tmp_path / "logs")}
    s.update(settings)
    d = mods.dispatch.Dispatch(s)
    d.start_local = lambda cmd, log_path: started.append(cmd)
    return d, started


def test_local_stream_starts_one_worker_and_feeds_it(mods, tmp_path):
    d, started = _dispatch(mods, tmp_path)
    stream = d.stream()
    threads = [threading.Thread(target=stream.add, args=("/jobs/%d.job.json" % n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(started) == 1 and "--spool" in started[0] and "--workers" in started[0]
    spool = started[0][started[0].index("--spool") + 1]
    handed = sorted(open(os.path.join(spool, n)).read() for n in os.listdir(spool) if n.endswith(".add"))
    assert handed == sorted("/jobs/%d.job.json" % n for n in range(8))
    where, message = stream.close()
    assert where == "local" and "8 MOV(s)" in message and os.path.isfile(os.path.join(spool, "CLOSED"))


def test_two_streams_in_the_same_second_get_their_own_spool(mods, tmp_path):
    d, started = _dispatch(mods, tmp_path)
    a, b = d.stream(), d.stream()
    a.add("/jobs/a.job.json")
    b.add("/jobs/b.job.json")
    spools = [cmd[cmd.index("--spool") + 1] for cmd in started]
    assert len(set(spools)) == 2


def test_stream_without_nuke_or_jobs(mods, tmp_path):
    d, started = _dispatch(mods, tmp_path, nuke=None)
    stream = d.stream()
    assert stream.add("/jobs/a.job.json") is False and started == []
    assert stream.close() == (None, "MOVs NOT started: no Nuke executable (set review_nuke)")
    d, started = _dispatch(mods, tmp_path)
    assert d.stream().close() == ("local", "no MOV to render") and started == []


def test_deadline_stream_submits_each_job_as_it_comes(mods, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(mods.dispatch, "submit_deadline", lambda *a, **k: calls.append(a[2]) or "JOB%d" % len(calls))
    monkeypatch.setattr(mods.dispatch.review_worker, "read_job", lambda p: {"shot": "S"})
    d, started = _dispatch(mods, tmp_path, mode="deadline", deadlinecommand="/opt/dl", sg_env="/x.env")
    monkeypatch.setattr(d, "where", lambda: ("deadline", ""))
    stream = d.stream()
    assert stream.add("/jobs/a.job.json") and calls == ["/jobs/a.job.json"]
    stream.add("/jobs/b.job.json")
    where, message = stream.close()
    assert where == "deadline" and message.startswith("2 MOV job(s) on Deadline") and started == []


# ---------------------------------------------------------------- the render falls back to the copy
def test_render_reads_the_project_copy_when_the_source_is_gone(mods, tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (dst / "S.1001.exr").write_bytes(b"x")
    job = {"plate": str(src / "S.%04d.exr"), "plate_project": str(dst / "S.%04d.exr"), "first": 1001}
    assert mods.render.readable_plate(job) == job["plate_project"]
    (src / "S.1001.exr").write_bytes(b"x")
    assert mods.render.readable_plate(job) == job["plate"]
    assert mods.render.readable_plate({"plate": job["plate"], "first": 1001}) == job["plate"]


# ---------------------------------------------------------------- the Hiero export keeps its own tasks
def test_scripts_only_template_drops_the_mov_and_plate_copy(monkeypatch):
    sys.path.insert(0, PKG)
    import ingest_options as opts

    def preset(name):
        return type(name, (), {})()

    template = (("script.nk", preset("ShotgunNukeShotPreset")),
                ("mov/HD/{shot}.mov", preset("ShotgunTranscodePreset")),
                ("{shot}.####.exr", preset("ShotgunCopyPlatePreset")),
                ("x.exr", preset("CopyPreset")),
                ("studio.txt", preset("StudioExtraPreset")))
    light = opts.scripts_only_template(template)
    assert [p for p, _ in light] == ["script.nk", "studio.txt"]
    props = {"exportTemplate": template}
    said = []
    with opts.scripts_only(props, said.append) as changed:
        assert changed and props["exportTemplate"] == light
    assert props["exportTemplate"] is template and "2 of 5 task(s)" in said[0]
    with opts.scripts_only({}) as changed:
        assert changed is False
