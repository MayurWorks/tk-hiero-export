"""The whole review-MOV chain with real processes: the panel's dispatch starts
the worker (detached, clean environment), the worker runs "Nuke -t
render_review.py job", the render writes the MOV and uploads it. Nuke and
tk-core are stand-ins; everything between them is the real code."""
import importlib
import json
import os
import stat
import sys
import time
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))

FAKE_NUKE_MODULE = '''
import sys
sys.path.insert(0, %(tests)r)
from test_render_review import FakeNuke
_nuke = FakeNuke()


def __getattr__(name):
    return getattr(_nuke, name)
'''

FAKE_NUKE_EXE = '''#!%(python)s
# Stand-in for Nuke15.2: "-t [-i] script args" runs the script with the fake nuke module.
import os, runpy, sys
sys.path.insert(0, %(fake)r)
assert "PYTHONHOME" not in os.environ and "TANK_CONTEXT" not in os.environ, "env not cleaned"
args = sys.argv[1:]
assert args[0] == "-t", args
while args and args[0].startswith("-"):
    args.pop(0)
sys.argv = args
runpy.run_path(args[0], run_name="__main__")
'''

FAKE_SGTK = '''
import json, os


class _SG(object):
    def _log(self, *call):
        with open(os.environ["SX_TEST_CALLS"], "a") as handle:
            handle.write(json.dumps(call) + "\\n")

    def upload(self, entity_type, entity_id, path, field):
        self._log("upload", entity_type, entity_id, os.path.getsize(path), field)

    def update(self, entity_type, entity_id, data):
        self._log("update", entity_type, entity_id, data)

    def upload_thumbnail(self, entity_type, entity_id, path):
        self._log("thumbnail", entity_type, entity_id)

    def find_one(self, *args):
        return {"image": None}


class _User(object):
    def create_sg_connection(self):
        return _SG()


class authentication(object):
    @staticmethod
    def deserialize_user(payload):
        assert payload == "SERIAL", payload
        return _User()
'''


@pytest.fixture
def mods(monkeypatch):
    pkg = types.ModuleType("tkhe_e2e")
    pkg.__path__ = [PKG]
    monkeypatch.setitem(sys.modules, "tkhe_e2e", pkg)
    yield types.SimpleNamespace(job=importlib.import_module("tkhe_e2e.review_job"),
                                dispatch=importlib.import_module("tkhe_e2e.review_dispatch"))
    for n in [n for n in sys.modules if n.startswith("tkhe_e2e")]:
        del sys.modules[n]


def test_dispatch_worker_nuke_render_and_upload(mods, tmp_path, monkeypatch):
    fake = tmp_path / "fake"
    (fake / "sgtk").mkdir(parents=True)
    (fake / "nuke.py").write_text(FAKE_NUKE_MODULE % {"tests": HERE})
    (fake / "sgtk" / "__init__.py").write_text(FAKE_SGTK)
    exe = fake / "Nuke15.2"
    exe.write_text(FAKE_NUKE_EXE % {"python": sys.executable, "fake": str(fake)})
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    calls = tmp_path / "calls.jsonl"

    jobs = []
    for shot in ("STRM_E6_1450", "STRM_E6_1460"):
        job = mods.job.make_job(
            extra={"EPISODE": "106", "VENDOR": "OpenSlate"}, version_id=len(jobs) + 11,
            shot_id=len(jobs) + 5, shot=shot, version_code=shot + "_reference_p001",
            plate="/plates/%s.%%04d.exr" % shot, first=1001, last=1010, cut_in=1001,
            cut_out=1010, mov=str(tmp_path / shot / "ref" / (shot + "_reference_p001.mov")),
            project="storm", fps=24, ocio_config="aces_1.2", read_colorspace="ACES - ACEScg",
            write_colorspace="Output - Rec.709", core=str(fake))
        jobs.append(mods.job.write_job(job))

    # what Hiero's environment looks like to the child processes
    monkeypatch.setenv("PYTHONHOME", "/apps/Nuke15.2v1/lib/python3.10")
    monkeypatch.setenv("TANK_CONTEXT", "x")
    monkeypatch.setenv("SX_TEST_CALLS", str(calls))
    d = mods.dispatch.Dispatch({"mode": "local", "workers": 2, "nuke": str(exe),
                                "python": sys.executable, "session": "SERIAL",
                                "log_folder": str(tmp_path / "logs")})
    where, message = d.run(jobs, mods.job.read_job)
    assert where == "local", message

    deadline = time.time() + 60
    while time.time() < deadline:
        states = [mods.job.read_job(p).get("state") for p in jobs]
        if all(s in ("done", "failed") for s in states):
            break
        time.sleep(0.2)
    while time.time() < deadline and "review worker: 2 done" not in open(d.last_log).read():
        time.sleep(0.1)  # the worker writes its last line just after the jobs finish
    worker_log = open(d.last_log).read()
    assert states == ["done", "done"], (states, worker_log,
                                        [open(os.path.splitext(p)[0] + ".render.log").read()
                                         for p in jobs if os.path.exists(os.path.splitext(p)[0] + ".render.log")])
    for p in jobs:
        job = mods.job.read_job(p)
        assert os.path.getsize(job["mov"]) > 0
        assert os.path.isfile(os.path.splitext(job["mov"])[0] + "_thumb.jpg")
    uploads = [json.loads(line) for line in open(calls)]
    assert sorted(c[2] for c in uploads if c[0] == "upload") == [11, 12]
    assert all(c[4] == "sg_uploaded_movie" for c in uploads if c[0] == "upload")
    assert "2 done, 0 failed" in worker_log
