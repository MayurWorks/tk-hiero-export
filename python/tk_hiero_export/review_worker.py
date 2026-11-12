#!/usr/bin/env python
# MIT License
#
# Copyright (c) 2026 SlateX
#
# Renders review MOV jobs (review_job.py) and uploads each MOV to its Version.
# A plain script, run outside Hiero so the artist keeps working:
#
#   python review_worker.py --nuke /apps/.../Nuke15.2 --workers 4 \
#       --core /path/to/tk-core/python  JOB.job.json [JOB.job.json ...]
#
#   --render-only / --upload-only   one half (the Deadline mode: the farm's
#                                   Nuke job renders, a dependent job uploads)
#
# ShotGrid login, in this order:
#   SX_SG_USER (environment)  a tk-core serialized user - the artist's own
#                             session, handed over by the panel; never on disk
#   --sg-env FILE             SHOTGRID_URL / SCRIPT_NAME / SHOTGRID_API_KEY
#                             [/ SHOTGRID_HTTP_PROXY] lines (a script key, for
#                             farm machines)
#
# Each job file's "state" follows queued -> rendering -> uploading -> done, or
# "failed" with "error"; the ingest panel shows it.

import argparse
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_LOCK = threading.Lock()
SHARE_TRIES, SHARE_WAIT_S = 12, 5


def log(message):
    with _LOCK:
        sys.stdout.write("%s %s\n" % (time.strftime("%H:%M:%S"), message))
        sys.stdout.flush()


def read_job(path):
    with open(path) as handle:
        return json.load(handle)


def save_job(path, job, **changes):
    job.update(changes)
    job["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(job, handle, indent=1, sort_keys=True)
    os.replace(tmp, path)


# -- ShotGrid ------------------------------------------------------------------------
def read_env_file(path):
    values = {}
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def connect(core=None, env_file=None, environ=None):
    """A ShotGrid connection, from SX_SG_USER or a script-key env file."""
    environ = os.environ if environ is None else environ
    if core and core not in sys.path:
        sys.path.insert(0, core)
    if environ.get("SX_SG_USER"):
        import sgtk

        user = sgtk.authentication.deserialize_user(environ["SX_SG_USER"])
        return user.create_sg_connection()
    if env_file:
        values = read_env_file(env_file)
        try:
            import shotgun_api3
        except ImportError:
            from tank_vendor import shotgun_api3
        return shotgun_api3.Shotgun(
            values["SHOTGRID_URL"], script_name=values["SCRIPT_NAME"],
            api_key=values["SHOTGRID_API_KEY"],
            http_proxy=values.get("SHOTGRID_HTTP_PROXY") or None)
    raise RuntimeError("no ShotGrid login: set SX_SG_USER or pass --sg-env")


# -- one job -------------------------------------------------------------------------
def render(job, nuke_cmd, runner=subprocess.run):
    """Render the job's Nuke script. Returns (ok, detail)."""
    first, last = job["slate_frame"], job["last"]
    folder = os.path.dirname(job["mov"])
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    if os.path.exists(job["mov"]):
        os.remove(job["mov"])  # a stale/partial MOV must not be uploaded
    cmd = list(nuke_cmd) + ["-F", "%d-%d" % (first, last), job["nk"]]
    started = time.time()
    proc = runner(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                  universal_newlines=True)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-15:])
    if proc.returncode != 0:
        return False, "Nuke exited %s: %s" % (proc.returncode, tail)
    if not os.path.isfile(job["mov"]) or os.path.getsize(job["mov"]) == 0:
        return False, "Nuke finished but wrote no MOV: %s" % tail
    return True, "rendered in %.0fs" % (time.time() - started)


def share_thumbnail(sg, job, sleep=time.sleep):
    """Give the Shot the Version's thumbnail when it has none. ShotGrid makes
    the Version thumbnail from the uploaded MOV a little later, so wait."""
    shot = sg.find_one("Shot", [["id", "is", job["shot_id"]]], ["image"])
    if not shot or shot.get("image"):
        return
    for _ in range(SHARE_TRIES):
        version = sg.find_one("Version", [["id", "is", job["version_id"]]], ["image"])
        if version and version.get("image") and "no_preview" not in version["image"]:
            sg.share_thumbnail([{"type": "Shot", "id": job["shot_id"]}],
                               source_entity={"type": "Version", "id": job["version_id"]})
            return
        sleep(SHARE_WAIT_S)


def upload(sg, job):
    sg.upload("Version", job["version_id"], job["mov"], "sg_uploaded_movie")
    sg.update("Version", job["version_id"], {"sg_path_to_movie": job["mov"],
                                             "sg_movie_has_slate": True})
    try:
        share_thumbnail(sg, job)
    except Exception as exc:  # cosmetic: never fail the job for it
        log("%s: Shot thumbnail not set: %s" % (job["shot"], exc))


def run_job(path, nuke_cmd, sg_factory, render_only=False, upload_only=False,
            runner=subprocess.run):
    job = read_job(path)
    try:
        if not upload_only:
            save_job(path, job, state="rendering", error=None)
            log("%s: rendering %s" % (job["shot"], job["mov"]))
            ok, detail = render(job, nuke_cmd, runner=runner)
            if not ok:
                save_job(path, job, state="failed", error=detail)
                log("%s: FAILED %s" % (job["shot"], detail))
                return False
            log("%s: %s" % (job["shot"], detail))
            if render_only:
                save_job(path, job, state="rendered")
                return True
        save_job(path, job, state="uploading")
        upload(sg_factory(), job)
        save_job(path, job, state="done", error=None)
        log("%s: uploaded to Version %s" % (job["shot"], job["version_id"]))
        return True
    except Exception as exc:
        save_job(path, job, state="failed", error=str(exc))
        log("%s: FAILED %s" % (job.get("shot"), exc))
        return False


def main(argv=None, runner=subprocess.run, sg_factory=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", nargs="+")
    parser.add_argument("--nuke", default="Nuke")
    parser.add_argument("--nuke-args", default="-x")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--core")
    parser.add_argument("--sg-env")
    parser.add_argument("--render-only", action="store_true")
    parser.add_argument("--upload-only", action="store_true")
    args = parser.parse_args(argv)

    nuke_cmd = [args.nuke] + shlex.split(args.nuke_args)
    local = threading.local()

    def factory():
        # shotgun_api3 connections are not shared between threads
        if sg_factory is not None:
            return sg_factory()
        if not hasattr(local, "sg"):
            local.sg = connect(args.core, args.sg_env)
        return local.sg

    log("review worker: %d job(s), %d at a time" % (len(args.jobs), args.workers))
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        done = list(pool.map(lambda p: run_job(
            p, nuke_cmd, factory, args.render_only, args.upload_only, runner), args.jobs))
    failed = done.count(False)
    log("review worker: %d done, %d failed" % (len(done) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
