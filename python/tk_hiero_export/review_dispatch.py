# MIT License
#
# Copyright (c) 2026 SlateX
#
# Where the review MOV jobs of a fast ingest render:
#
#   deadline  one Nuke job per plate (all frames in one task, so the MOV is
#             written in order) plus a dependent CommandLine job that uploads
#             the MOV to its Version with a ShotGrid script key
#   local     one background review_worker.py process on this workstation
#             running several Nuke renders at once; it keeps going after the
#             panel (or Hiero) is closed
#
# review_render_on: "auto" uses Deadline when deadlinecommand is found AND a
# farm login file (review_deadline_sg_env) is set, otherwise local.
#
# No Hiero and no Qt in here: commands are built as lists, runners injected.

import os
import re
import shlex
import shutil
import subprocess
import sys
import time

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "review_worker.py")
DEADLINE_CANDIDATES = (
    "/opt/Thinkbox/Deadline10/bin/deadlinecommand",
    "/opt/Thinkbox/Deadline/bin/deadlinecommand",
)
SHOTGRID_PYTHON = "/opt/Shotgun/Python3/bin/python"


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


def find_python(setting="", exists=os.path.isfile, which=shutil.which):
    """The Python that runs review_worker.py (not Nuke's: no licence used)."""
    if setting:
        return setting
    if exists(SHOTGRID_PYTHON):
        return SHOTGRID_PYTHON
    return which("python3") or "python3"


def choose(mode, deadlinecommand, farm_login):
    """("deadline" | "local", reason)."""
    mode = (mode or "auto").lower()
    if mode == "local":
        return "local", "review_render_on is local"
    if not deadlinecommand:
        if mode == "deadline":
            return None, "review_render_on is deadline but deadlinecommand was not found"
        return "local", "Deadline not found on this workstation"
    if not farm_login:
        if mode == "deadline":
            return None, ("review_render_on is deadline but review_deadline_sg_env "
                          "(the farm's ShotGrid login file) is not set")
        return "local", "review_deadline_sg_env not set, so the farm could not upload"
    return "deadline", "Deadline found"


# -- local ---------------------------------------------------------------------------
def local_command(python, nuke, nuke_args, workers, core, jobs):
    cmd = [python, WORKER, "--nuke", nuke, "--nuke-args", nuke_args,
           "--workers", str(workers)]
    if core:
        cmd += ["--core", core]
    return cmd + list(jobs)


def start_local(cmd, log_path, session=None, popen=subprocess.Popen, environ=None):
    """Start the worker detached. ``session`` (a serialized tk-core user) goes
    in its environment only. Returns the process."""
    env = dict(os.environ if environ is None else environ)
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


def submit_deadline(deadlinecommand, job, job_file, python, core, sg_env, nuke_version,
                    batch, pool="", group="", runner=subprocess.run):
    """Submit the render and the dependent upload. Returns (render_id, upload_id);
    raises RuntimeError with Deadline's output when a submission fails."""
    base = os.path.splitext(job_file)[0]

    def submit(job_info, plugin_info, *extra):
        proc = runner([deadlinecommand, job_info, plugin_info] + list(extra),
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      universal_newlines=True)
        job_id = _job_id(proc.stdout)
        if proc.returncode != 0 or not job_id:
            raise RuntimeError("Deadline submission failed: %s" % (proc.stdout or "").strip())
        return job_id

    render_id = submit(
        _write_info(base + ".render_job.txt", [
            ("Plugin", "Nuke"), ("Name", "%s review MOV" % job["shot"]),
            ("BatchName", batch), ("Comment", "SlateX fast ingest"),
            ("Frames", "%d-%d" % (job["slate_frame"], job["last"])),
            ("ChunkSize", 1000000), ("Pool", pool), ("Group", group),
            ("OutputFilename0", job["mov"]),
        ]),
        _write_info(base + ".render_plugin.txt", [
            ("SceneFile", job["nk"]), ("Version", nuke_version),
            ("WriteNode", job["write_node"]), ("BatchMode", False), ("NukeX", False),
            ("Threads", 0), ("UseGpu", False), ("EnforceRenderOrder", True),
        ]),
    )
    args = [WORKER, "--upload-only", "--sg-env", sg_env]
    if core:
        args += ["--core", core]
    upload_id = submit(
        _write_info(base + ".upload_job.txt", [
            ("Plugin", "CommandLine"), ("Name", "%s review upload" % job["shot"]),
            ("BatchName", batch), ("Frames", 0), ("Pool", pool), ("Group", group),
            ("JobDependencies", render_id),
        ]),
        _write_info(base + ".upload_plugin.txt", [
            ("Executable", python),
            ("Arguments", " ".join(shlex.quote(a) for a in args + [job_file])),
        ]),
    )
    return render_id, upload_id


# -- the whole dispatch -----------------------------------------------------------------
class Dispatch(object):
    """Settings for one dispatch. ``settings`` keys: mode, workers, nuke,
    nuke_args, python, core, session, log_folder (local); deadlinecommand,
    sg_env, farm_python, farm_core, nuke_version, pool, group (Deadline);
    project."""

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
        where, reason = self.where()
        if where is None:
            return None, "MOVs NOT started: " + reason
        if where == "deadline":
            batch = "%s ingest MOVs %s" % (self.s.get("project") or "", time.strftime("%Y-%m-%d %H:%M"))
            python = self.s.get("farm_python") or "python3"
            failed = 0
            for path in job_files:
                try:
                    ids = submit_deadline(
                        self.s["deadlinecommand"], read_job(path), path, python,
                        self.s.get("farm_core"), self.s["sg_env"], self.s.get("nuke_version"),
                        batch, self.s.get("pool"), self.s.get("group"), runner=self.runner)
                    self.log("Deadline: %s -> render %s, upload %s" % (
                        os.path.basename(path), ids[0], ids[1]))
                except Exception as exc:
                    failed += 1
                    self.log("Deadline: %s NOT submitted: %s" % (os.path.basename(path), exc))
            return where, "%d MOV job(s) on Deadline (%s)%s" % (
                len(job_files) - failed, batch,
                ", %d failed to submit" % failed if failed else "")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        log_path = os.path.join(self.s.get("log_folder") or os.path.expanduser("~"),
                                "sx_review_%s.log" % stamp)
        cmd = local_command(self.s.get("python") or find_python(), self.s.get("nuke") or sys.executable,
                            self.s.get("nuke_args") or "-x", self.s.get("workers") or 4,
                            self.s.get("core"), job_files)
        self.start_local(cmd, log_path)
        return where, "%d MOV(s) rendering here, %d at a time (%s); log %s" % (
            len(job_files), self.s.get("workers") or 4, reason, log_path)

    def start_local(self, cmd, log_path):
        return start_local(cmd, log_path, self.s.get("session"), popen=self.popen)
