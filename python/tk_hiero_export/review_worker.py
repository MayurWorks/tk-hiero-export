#!/usr/bin/env python3
# MIT License
#
# Copyright (c) 2026 SlateX
"""
Background review-MOV worker: renders several review MOV jobs at once, each
in its own Nuke terminal process (render_review.py), which also uploads the
MOV to its Version.

    python3 review_worker.py --nuke /apps/.../Nuke15.2 --workers 4 JOB.job.json ...
    python3 review_worker.py --nuke /apps/.../Nuke15.2 --workers 4 --spool DIR

With --spool the worker renders jobs as they are handed to it while the ingest
is still running (each ``*.add`` file in DIR names one job file), and stops
once DIR has a ``CLOSED`` file and every job it took is finished - so the
first MOVs render while later plates are still being copied.

Plain Python 3 standard library: it runs with the system python3, never
with Hiero's Python. Each job's Nuke output goes to <job>.render.log next to
the job; a render refused for want of a render licence is retried once with
an interactive licence (-i).
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

RENDER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "render_review.py")
_LOCK = threading.Lock()
TERMINAL = ("done", "failed", "rendered")

# Variables a Hiero / Toolkit session sets that must not leak into a child:
# Hiero's Python home and library path break any other Python (and can break
# Nuke's own start-up), and Toolkit's variables would start an engine inside
# the render.
DROP_PREFIXES = ("PYTHON", "TANK_", "SGTK_", "TK_", "QT_", "HIERO_")
DROP_NAMES = ("LD_LIBRARY_PATH", "LD_PRELOAD", "SHOTGUN_ENTITY_TYPE", "SHOTGUN_ENTITY_ID",
              "SHOTGUN_PIPELINE_CONFIGURATION_ID", "SHOTGUN_SITE")


def clean_env(environ=None, keep=("SX_SG_USER", "SX_SG_ENV_FILE")):
    env = dict(os.environ if environ is None else environ)
    for name in list(env):
        if name in keep:
            continue
        if name in DROP_NAMES or name.startswith(DROP_PREFIXES):
            del env[name]
    if env.get("NUKE_PATH"):  # studio plug-in paths stay, Toolkit's start-up goes
        parts = [p for p in env["NUKE_PATH"].split(os.pathsep)
                 if p and "tk-nuke" not in p and "tk_nuke" not in p]
        if parts:
            env["NUKE_PATH"] = os.pathsep.join(parts)
        else:
            del env["NUKE_PATH"]
    return env


def nuke_flags(text):
    """Nuke flags for a terminal-mode render: always -t, never -x (which
    would make Nuke treat the Python script as a .nk to execute)."""
    flags = [f for f in (text or "").split() if f != "-x"]
    if "-t" not in flags:
        flags.insert(0, "-t")
    return flags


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


def render_log(path):
    return os.path.splitext(path)[0] + ".render.log"


def licence_refused(text):
    text = (text or "").lower()
    return "licen" in text and any(w in text for w in (
        "no licen", "not available", "unable to", "failed", "checkout", "denied", "expired"))


def run_one(path, nuke, flags, extra, runner=subprocess.run, environ=None):
    """Render + upload one job in a Nuke terminal process. True when done."""
    job = read_job(path)
    save_job(path, job, state="starting", error=None)
    out_path = render_log(path)
    attempts = [list(flags)]
    if "-i" not in flags:
        attempts.append(list(flags) + ["-i"])
    output = ""
    for attempt, nuke_flags in enumerate(attempts):
        cmd = [nuke] + nuke_flags + [RENDER_SCRIPT, path] + list(extra)
        log("%s: %s" % (job.get("shot"), " ".join(cmd)))
        try:
            proc = runner(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True, env=clean_env(environ))
            output = proc.stdout or ""
            code = proc.returncode
        except OSError as exc:
            output, code = "cannot start Nuke (%s): %s" % (nuke, exc), -1
        with open(out_path, "a") as handle:
            handle.write("$ %s\n%s\n" % (" ".join(cmd), output))
        state = read_job(path).get("state")
        if state in ("done", "rendered"):
            log("%s: %s" % (job.get("shot"), state))
            return True
        if attempt + 1 < len(attempts) and licence_refused(output):
            log("%s: render licence refused, retrying with an interactive licence" % job.get("shot"))
            continue
        break
    job = read_job(path)
    if job.get("state") != "failed" or not job.get("error"):
        tail = [line for line in output.strip().splitlines() if line.strip()][-3:]
        save_job(path, job, state="failed",
                 error="Nuke exited %s: %s" % (code, " | ".join(tail)[:300] or "no output"))
    log("%s: FAILED (%s), see %s" % (job.get("shot"), read_job(path).get("error"), out_path))
    return False


SPOOL_CLOSED = "CLOSED"
SPOOL_IDLE_S = 2 * 3600  # an ingest that never closes its spool (Hiero quit): give up


def spool_add(folder, job_path, number):
    """Hand ``job_path`` to the worker watching ``folder`` (atomic: the worker
    never reads a half-written file)."""
    name = os.path.join(folder, "%06d.add" % number)
    with open(name + ".tmp", "w") as handle:
        handle.write(job_path)
    os.replace(name + ".tmp", name)
    return name


def spool_close(folder):
    with open(os.path.join(folder, SPOOL_CLOSED), "w") as handle:
        handle.write(time.strftime("%Y-%m-%d %H:%M:%S"))


def spool_jobs(folder, run, workers, poll=1.0, idle=SPOOL_IDLE_S, sleep=time.sleep, clock=time.time):
    """Render the jobs handed to ``folder`` as they come, ``workers`` at a
    time, until it is closed and they are all finished. ``run(path)`` renders
    one job and returns True when it is done. Returns [result, ...] in the
    order the jobs were taken."""
    futures, last_activity = [], clock()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        while True:
            names = sorted(n for n in os.listdir(folder) if n.endswith(".add"))
            for name in names:
                taken = os.path.join(folder, name[:-4] + ".taken")
                try:
                    os.replace(os.path.join(folder, name), taken)  # claim it
                    with open(taken) as handle:
                        path = handle.read().strip()
                except OSError:
                    continue
                log("review worker: job %s" % os.path.basename(path))
                futures.append(pool.submit(run, path))
                last_activity = clock()
            running = [f for f in futures if not f.done()]
            if running:
                last_activity = clock()
            closed = os.path.exists(os.path.join(folder, SPOOL_CLOSED))
            if not names and not running and (closed or clock() - last_activity > idle):
                if not closed:
                    log("review worker: no new job for %ds and the ingest never closed: stopping" % idle)
                break
            sleep(poll)
    return [f.result() for f in futures]


def main(argv=None, runner=subprocess.run, environ=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", nargs="*")
    parser.add_argument("--spool", help="render the jobs handed to this folder as they come")
    parser.add_argument("--nuke", required=True)
    parser.add_argument("--nuke-args", default="-t")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--sg-env")
    args = parser.parse_args(argv)

    if not args.jobs and not args.spool:
        parser.error("give job files or --spool")
    flags = nuke_flags(args.nuke_args)
    extra = ["--sg-env", args.sg_env] if args.sg_env else []

    def one(path):
        return run_one(path, args.nuke, flags, extra, runner, environ)

    if args.spool:
        log("review worker: spool %s, %d at a time, %s" % (args.spool, args.workers, args.nuke))
        results = spool_jobs(args.spool, one, args.workers)
    else:
        log("review worker: %d job(s), %d at a time, %s" % (len(args.jobs), args.workers, args.nuke))
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            results = list(pool.map(one, args.jobs))
    failed = results.count(False)
    log("review worker: %d done, %d failed" % (len(results) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
