# MIT License
#
# Copyright (c) 2026 SlateX
#
# Where the review MOV jobs of a fast ingest render:
#
#   local     one background review_worker.py (system python3) on this
#             workstation, rendering several MOVs at once with Nuke in terminal
#             mode; it keeps going after the panel or Hiero is closed
#   deadline  one CommandLine job per plate running the same Nuke terminal
#             render on the farm, uploading with a ShotGrid script key
#
# review_render_on "auto" uses Deadline when deadlinecommand is found AND a
# farm login file (review_deadline_sg_env) is set, otherwise local.
#
# No Hiero and no Qt in here: commands are built as lists, runners injected.

import os
import re
import shlex
import shutil
import subprocess
import time

try:
    from . import review_worker
except ImportError:  # unit tests load the files directly
    import review_worker

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "review_worker.py")
RENDER_SCRIPT = review_worker.RENDER_SCRIPT
DEADLINE_CANDIDATES = (
    "/opt/Thinkbox/Deadline10/bin/deadlinecommand",
    "/opt/Thinkbox/Deadline/bin/deadlinecommand",
)
SYSTEM_PYTHONS = ("/usr/bin/python3", "/usr/local/bin/python3", "/opt/Shotgun/Python3/bin/python")


def find_deadlinecommand(environ=None, which=shutil.which, exists=os.path.isfile):
    environ = os.environ if environ is None else environ
    if environ.get("DEADLINE_PATH"):
        path = os.path.join(environ["DEADLINE_PATH"], "deadlinecommand")
        if exists(path):
            return path
    found = which("deadlinecommand")
    if found:
        return found
    for path in DEADLINE_CANDIDATES:
        if exists(path):
            return path
    return None


def find_python(setting="", exists=os.path.isfile):
    """The Python 3 that runs review_worker.py: the setting, else the system
    one (never Hiero's own)."""
    if setting:
        return setting
    for path in SYSTEM_PYTHONS:
        if exists(path):
            return path
    return "python3"


def choose(mode, deadlinecommand, farm_login):
    """("deadline" | "local" | None, reason)."""
    mode = (mode or "auto").lower()
    if mode == "local":
        return "local", "review_render_on is local"
    if not deadlinecommand:
        if mode == "deadline":
            return None, "review_render_on is deadline but deadlinecommand was not found"
        return "local", "no Deadline on this workstation"
    if not farm_login:
        if mode == "deadline":
            return None, ("review_render_on is deadline but review_deadline_sg_env "
                          "(the farm's ShotGrid login file) is not set")
        return "local", "review_deadline_sg_env not set, so the farm could not upload"
    return "deadline", "Deadline found"


# -- local ---------------------------------------------------------------------------
def local_command(python, nuke, nuke_args, workers, jobs):
    # "--nuke-args=-t": as one word, or argparse takes "-t" for an option
    return [python, WORKER, "--nuke", nuke, "--nuke-args=%s" % (nuke_args or "-t"),
            "--workers", str(workers)] + list(jobs)


def start_local(cmd, log_path, session=None, popen=subprocess.Popen, environ=None):
    """Start the worker detached, with a clean environment. ``session`` (a
    serialized tk-core user) goes in its environment only."""
    env = review_worker.clean_env(environ)
    if session:
        env["SX_SG_USER"] = session
    folder = os.path.dirname(log_path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    out = open(log_path, "a")
    try:
        return popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                     env=env, close_fds=True, start_new_session=True)
    finally:
        out.close()  # the child has its own handle


# -- Deadline ------------------------------------------------------------------------
def _write_info(path, values):
    with open(path, "w") as handle:
        for key, value in values:
            if value not in (None, ""):
                handle.write("%s=%s\n" % (key, value))
    return path


def _job_id(output):
    match = re.search(r"JobID=(\S+)", output or "")
    return match.group(1) if match else None


def submit_deadline(deadlinecommand, job, job_file, nuke, nuke_args, sg_env, batch,
                    pool="", group="", runner=subprocess.run):
    """One CommandLine job: Nuke renders the MOV and uploads it. Returns its id."""
    base = os.path.splitext(job_file)[0]
    args = review_worker.nuke_flags(nuke_args) + [RENDER_SCRIPT, job_file, "--sg-env", sg_env]
    job_info = _write_info(base + ".deadline_job.txt", [
        ("Plugin", "CommandLine"), ("Name", "%s review MOV" % job["shot"]),
        ("BatchName", batch), ("Comment", "SlateX fast ingest"), ("Frames", 0),
        ("Pool", pool), ("Group", group), ("OutputFilename0", job["mov"]),
    ])
    plugin_info = _write_info(base + ".deadline_plugin.txt", [
        ("Executable", nuke), ("Arguments", " ".join(shlex.quote(a) for a in args)),
    ])
    proc = runner([deadlinecommand, job_info, plugin_info], stdout=subprocess.PIPE,
                  stderr=subprocess.STDOUT, universal_newlines=True,
                  env=review_worker.clean_env())
    job_id = _job_id(proc.stdout)
    if proc.returncode != 0 or not job_id:
        raise RuntimeError("Deadline submission failed: %s" % (proc.stdout or "").strip()[:300])
    return job_id


# -- the whole dispatch -----------------------------------------------------------------
class Dispatch(object):
    """Settings for one dispatch. ``settings`` keys: mode, workers, nuke,
    nuke_args, python, session, log_folder (local); deadlinecommand, sg_env,
    farm_nuke, pool, group (Deadline); project."""

    def __init__(self, settings, log=None, runner=subprocess.run, popen=subprocess.Popen):
        self.s = settings
        self.log = log or (lambda m: None)
        self.runner, self.popen = runner, popen

    def where(self):
        return choose(self.s.get("mode"), self.s.get("deadlinecommand"), self.s.get("sg_env"))

    def run(self, job_files, read_job):
        """Start rendering ``job_files``. Returns (where, message)."""
        if not job_files:
            return None, "no MOV to render"
        if not self.s.get("nuke"):
            return None, "MOVs NOT started: no Nuke executable (set review_nuke)"
        where, reason = self.where()
        if where is None:
            return None, "MOVs NOT started: " + reason
        if where == "deadline":
            batch = "%s ingest MOVs %s" % (self.s.get("project") or "",
                                           time.strftime("%Y-%m-%d %H:%M"))
            failed = 0
            for path in job_files:
                try:
                    job_id = submit_deadline(
                        self.s["deadlinecommand"], read_job(path), path,
                        self.s.get("farm_nuke") or self.s["nuke"], self.s.get("nuke_args"),
                        self.s["sg_env"], batch, self.s.get("pool"), self.s.get("group"),
                        runner=self.runner)
                    self.log("Deadline: %s -> job %s" % (os.path.basename(path), job_id))
                except Exception as exc:
                    failed += 1
                    self.log("Deadline: %s NOT submitted: %s" % (os.path.basename(path), exc))
            return where, "%d MOV job(s) on Deadline (%s)%s" % (
                len(job_files) - failed, batch,
                ", %d failed to submit" % failed if failed else "")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        log_path = os.path.join(self.s.get("log_folder") or os.path.expanduser("~"),
                                "sx_review_%s.log" % stamp)
        cmd = local_command(self.s.get("python") or find_python(), self.s["nuke"],
                            self.s.get("nuke_args") or "-t", self.s.get("workers") or 4,
                            job_files)
        self.start_local(cmd, log_path)
        self.last_log = log_path
        return where, "%d MOV(s) rendering on this workstation, %d at a time; log %s" % (
            len(job_files), self.s.get("workers") or 4, log_path)

    def start_local(self, cmd, log_path):
        return start_local(cmd, log_path, self.s.get("session"), popen=self.popen)

    def selftest_command(self, folder):
        """Nuke command rendering the self-test MOV (no ShotGrid)."""
        return ([self.s["nuke"]] + review_worker.nuke_flags(self.s.get("nuke_args"))
                + [RENDER_SCRIPT, "--selftest", folder])
