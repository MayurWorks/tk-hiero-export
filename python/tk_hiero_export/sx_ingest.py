#!/usr/bin/env python3
# MIT License
#
# Copyright (c) 2026 SlateX
"""
SlateX headless ingest: the ingest panel's fast ingest, without Hiero.

  sx-ingest run   --project storm [--sheet shots.xlsx] [--cut cut.edl]
                  [--plates DIR ...] [--plate-root DIR ...] [--dry-run]
  sx-ingest watch DROPBOX --project storm [--once]
  sx-ingest qc    PLATE_OR_FOLDER ...          (no ShotGrid)
  sx-ingest cut   CUT_LIST [--fps 24]          (no ShotGrid)
  sx-ingest doctor --project storm [--shot STRM_E3_0214] [--expect-config 6a3ea1a]
  sx-ingest rerender --project storm (--shots A B | --sequence EP_3 | --all)
                  [--changed] [--dry-run]

run    plates from folders, a shot sheet and/or an editor's cut list (EDL,
       FCP7 XML, FCPX, OTIO); plate QC; Shots, plates in place, Versions,
       Cuts; review MOVs with the slate in the background; an HTML + JSON
       report. Exit 0: everything ingested; 2: some plates were not; 1: error.
watch  runs "run" for every sheet / cut list dropped into DROPBOX (a sheet
       and a cut list with the same name go together), then files them under
       _done/ or _failed/ with their report.
rerender the review MOV of shots that are already ingested, made again from
       ShotGrid and the disk (newest plate, the Shot's Scope of Work /
       Description / status on the slate); the Version's MOV is replaced.
       --changed: only shots whose slate differs from the MOV's. Nothing else
       is touched (no Version, plate or Cut).
doctor read-only live check: the config commit the project really runs, plate
       / MOV paths for a real Shot, the ingest settings, the saved Hiero
       preset, and the review slate in Nuke -t. Exit 0 OK, 2 warnings, 1 failed.
"""

import argparse
import json
import os
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cutlist  # noqa: E402
import fast_ingest  # noqa: E402
import headless  # noqa: E402
import ingest_doctor  # noqa: E402
import ingest_options  # noqa: E402
import ingest_plan  # noqa: E402
import ingest_report  # noqa: E402
import ingest_scan  # noqa: E402
import ingest_service as service  # noqa: E402
import plate_qc  # noqa: E402
import rerender as rerender_mod  # noqa: E402
import review_dispatch  # noqa: E402
import review_job  # noqa: E402

SHEETS = (".csv", ".xlsx", ".xlsm")
CUTS = cutlist.EXTENSIONS


def say(message):
    sys.stdout.write("%s %s\n" % (time.strftime("%H:%M:%S"), message))
    sys.stdout.flush()


class Log(object):
    """What fast_ingest logs to."""

    def info(self, m):
        say(m)

    warning = error = exception = info

    def debug(self, m):
        pass


# -- the ingest ----------------------------------------------------------------------
def ingest(session, sheet=None, cut=None, plates=(), plate_roots=(), dry_run=False, handles=None,
           status=None, task_template=None, cut_type=None, movs=True, report_dir=None, qc=True,
           title=None, in_place=None, replace_plates=False, start_frame=None):
    """One ingest. Returns (exit_code, report_dict, report_html_path)."""
    get = session.get_setting
    sg, project = session.sg, session.project
    planner = service.make_planner(sg, project, get)
    items, problems = [], []
    if plates:
        found, skipped = service.items_from_folders(list(plates), planner)
        items += found
        problems += ["not a plate: %s" % s for s in skipped][:50]
    if sheet:
        rows, sheet_problems = service.items_from_sheet(
            sheet, planner, [i.sequence.pattern for i in items],
            status or get("ingest_default_shot_status") or None,
            task_template or None)
        items += rows
        problems += ["%s: %s" % (os.path.basename(sheet), p) for p in sheet_problems]
    handles = handles if handles is not None else (get("ingest_default_handles") or 0)
    expect = service.project_expect(sg, project)
    cut_list, unmatched = None, []
    if cut:
        fps = float(expect.get("fps") or get("ingest_edit_fps") or 24)
        roots = list(plate_roots) or [r for r in (get("ingest_plate_roots") or "").split(os.pathsep) if r]
        cut_list, new_items, unmatched = service.apply_cut_list(cut, items, planner, handles, roots, fps)
        items += new_items
        say("cut list %s: %d events, %d shot(s) matched, %d without a plate here" % (
            cut_list.name, len(cut_list.events), len([i for i in items if i.cut]), len(unmatched)))
    planner.evaluate_all(items)
    service.check_choices(items, service.load_choices(sg))
    if qc and get("ingest_qc", True) is not False:
        started = time.time()
        service.run_qc(items, expect, {"expected_first": get("ingest_expected_first_frame")})
        say("plate QC: %d plate(s) in %.1fs" % (len(items), time.time() - started))
    if not items:
        say("nothing to ingest")
    if in_place is None:  # the app setting decides, like the panel's default
        in_place = get("ingest_copy_plates", True) is False
    options = ingest_options.RunOptions(handles=handles, cut_type=cut_type, dry_run=dry_run,
                                        in_place=in_place, fast=True, replace_plates=replace_plates,
                                        start_frame=start_frame)
    tk_templates = getattr(session.tk, "templates", None)
    try:
        template = service.plate_template(session.get_template, options, tk_templates)
    except ValueError as exc:
        raise headless.HeadlessError("cannot copy plates: %s" % exc)
    todo = ingest_plan.Planner.runnable(items)
    roots = list((getattr(session.tk, "roots", None) or {}).values())
    todo, blocked, warnings = service.blocking_checks(todo, sg, project, options, roots, template)
    for w in warnings:
        say("WARNING: " + w)
    for item in items:
        if not item.ok:
            say("SKIP %s: %s" % (item.shot_code or item.sequence.pattern, item.message))
        elif id(item) in blocked:
            say("BLOCKED %s: %s" % (item.shot_code, blocked[id(item)]))

    results, dispatch_message = [], None
    sources = [p for p in (sheet, cut) if p] + list(plates)
    title = title or "Ingest %s" % (project.get("name") or project["id"])
    if dry_run:
        where = review_dispatch.Dispatch(service.dispatch_settings(get)).where()[0] or "nowhere"
        for item in todo:
            item.plan_text = "dry run: " + fast_ingest.describe(item, options, where, template)
            say("%s: %s" % (item.shot_code, item.plan_text))
    elif todo:
        human = session.human_user()
        config = service.fast_config(get, session.get_template, options, session.core, human,
                                     tk_templates)
        config["fps"] = expect.get("fps") or get("ingest_edit_fps") or 24
        stream = None
        if movs:  # each MOV starts as soon as its job is written, while plates still copy
            stream = review_dispatch.Dispatch(service.dispatch_settings(
                get, session.serialized_user(), project_name=project.get("name")), log=say).stream()
        results = service.run_fast(todo, sg, session.tk, session.sgtk, project, config, human, Log(),
                                   progress=lambda r: say("%s %s: %s" % (
                                       "ok " if r.ok else "FAIL", r.item.shot_code, r.message)),
                                   mov_sink=stream.add if stream else None)
        if stream:
            _where, dispatch_message = stream.close()
            say("review MOVs: %s" % dispatch_message)

    report = ingest_report.build(title, items, results, blocked, problems, unmatched, cut_list,
                                 dry_run, dispatch_message, warnings, sources)
    html_path = None
    if report_dir:
        html_path = ingest_report.write(report, report_dir)
        say("report %s" % html_path)
    s = report["summary"]
    say("%d plate(s): %d ingested, %d not; QC %d error(s), %d warning(s); %d re-cut" % (
        s["plates"], s["ingested"], s["failed"], s["qc_errors"], s["qc_warnings"], s["recut"]))
    if dry_run:
        code = 0 if len(todo) == len(items) else 2
    else:
        code = 0 if items and s["ingested"] == len(items) else 2
    return code, report, html_path


# -- QC and cut commands (no ShotGrid) --------------------------------------------------
def cmd_qc(args):
    sequences, skipped = ingest_scan.find_sequences(args.paths)
    if not sequences:
        say("no EXR sequences in %s" % ", ".join(args.paths))
        return 1
    failed = 0
    out = []
    for seq in sequences:
        res = plate_qc.check_plate(seq, {"fps": args.fps} if args.fps else None,
                                   {"deep": not args.quick, "expected_first": args.first})
        failed += bool(res.errors)
        out.append({"plate": seq.hash_pattern, "frames": "%d-%d" % (seq.first, seq.last),
                    "summary": res.summary(), "errors": res.errors, "warnings": res.warnings,
                    "notes": res.notes, "stats": res.stats})
        if not args.json:
            say("%-8s %s  %d-%d" % ("FAIL" if res.errors else "WARN" if res.warnings else "ok",
                                     seq.hash_pattern, seq.first, seq.last))
            for level, msgs in (("error", res.errors), ("warning", res.warnings), ("note", res.notes)):
                for m in msgs:
                    say("         %s: %s" % (level, m))
    if args.json:
        print(json.dumps(out, indent=1, default=str))
    return 1 if failed else 0


def cmd_cut(args):
    cut = cutlist.load(args.cut_list, args.fps)
    matcher = cutlist.ShotMatcher(args.shot_pattern)
    cutlist.name_events(cut, matcher)
    say("%s: %s, %g fps, %d events" % (cut.name, cut.format, cut.fps, len(cut.events)))
    for e in cut.events:
        say("  %3d  %-16s %5d fr  rec %s  src %s  %s" % (
            e.index, e.shot or "?", e.duration, e.tc(e.rec_in), e.tc(e.src_in) or "-",
            e.name or e.reel or ""))
    return 0


# -- watch folder ----------------------------------------------------------------------
class Lock(object):
    def __init__(self, folder):
        self.path = os.path.join(folder, ".sx_ingest.lock")

    def __enter__(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid = int(open(self.path).read().strip() or 0)
                os.kill(pid, 0)
                raise SystemExit("another sx-ingest watch (pid %d) owns %s" % (pid, self.path))
            except (ValueError, ProcessLookupError, PermissionError):
                os.remove(self.path)  # stale
                return self.__enter__()
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return self

    def __exit__(self, *exc):
        try:
            os.remove(self.path)
        except OSError:
            pass


def pending(folder, settle, seen):
    """Jobs ready in ``folder``: [(stem, [paths])]. A file is ready when its
    size and time have not changed for ``settle`` seconds."""
    now = time.time()
    ready = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        ext = os.path.splitext(name)[1].lower()
        if name.startswith((".", "_", "~$")) or not os.path.isfile(path) or ext not in SHEETS + CUTS:
            continue
        st = os.stat(path)
        key = (st.st_size, st.st_mtime)
        if seen.get(path) != key:
            seen[path] = key
            if now - st.st_mtime < settle:
                continue
        if now - st.st_mtime < settle:
            continue
        ready.setdefault(os.path.splitext(name)[0], []).append(path)
    return sorted(ready.items())


def claim(folder, stem, paths):
    job = os.path.join(folder, "_processing", "%s_%s" % (service.stamp(), stem))
    os.makedirs(job)
    moved = []
    for p in paths:
        target = os.path.join(job, os.path.basename(p))
        os.rename(p, target)
        moved.append(target)
    return job, moved


def file_job(folder, job, ok):
    target_dir = os.path.join(folder, "_done" if ok else "_failed")
    if not os.path.isdir(target_dir):
        os.makedirs(target_dir)
    target = os.path.join(target_dir, os.path.basename(job))
    shutil.move(job, target)
    return target


def watch(folder, connect, interval=20, settle=15, once=False, ingest_kwargs=None):
    """``connect()`` returns a headless.Session (made once, again after errors)."""
    folder = os.path.abspath(folder)
    for sub in ("_processing", "_done", "_failed"):
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
    seen, session, handled = {}, None, 0
    with Lock(folder):
        say("watching %s (every %ds; files settle for %ds)" % (folder, interval, settle))
        while True:
            for stem, paths in pending(folder, settle, seen):
                job, moved = claim(folder, stem, paths)
                sheet = next((p for p in moved if p.lower().endswith(SHEETS)), None)
                cut = next((p for p in moved if p.lower().endswith(CUTS)), None)
                say("job %s: %s" % (os.path.basename(job), ", ".join(os.path.basename(p) for p in moved)))
                ok = False
                try:
                    if session is None:
                        session = connect()
                    code, _report, _html = ingest(session, sheet=sheet, cut=cut, report_dir=job,
                                                  title="Ingest %s" % stem, **(ingest_kwargs or {}))
                    ok = code == 0
                except Exception:
                    say("job %s FAILED:\n%s" % (stem, traceback.format_exc()))
                    with open(os.path.join(job, "error.txt"), "w") as handle:
                        handle.write(traceback.format_exc())
                    if session is not None:
                        session.close()
                    session = None  # reconnect for the next job
                where = file_job(folder, job, ok)
                say("job %s -> %s" % (stem, where))
                handled += 1
            if once:
                return handled
            time.sleep(interval)


# -- entry --------------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(prog="sx-ingest", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")

    def shotgrid(p):
        p.add_argument("--project", required=True, help="ShotGrid project name, code or id")
        p.add_argument("--sg-env", help="script-key file (SHOTGRID_URL, SCRIPT_NAME, SHOTGRID_API_KEY)")
        p.add_argument("--core", help="tk-core python folder (default: found automatically)")
        p.add_argument("--plate-root", action="append", default=[],
                       help="where to look for plates of cut-list shots (repeatable)")
        p.add_argument("--handles", type=int)
        p.add_argument("--status", help="Shot status for new rows (default: the app setting)")
        p.add_argument("--task-template")
        p.add_argument("--cut-type")
        p.add_argument("--no-movs", action="store_true", help="make no review MOVs")
        p.add_argument("--in-place", action="store_true", default=None,
                       help="publish the plates where they are (default: copy them into the project)")
        p.add_argument("--replace-plates", action="store_true",
                       help="move a different plate already in the project to _old/<time>/")
        p.add_argument("--start-frame", type=int, help="renumber copied plates to start here")
        p.add_argument("--no-qc", action="store_true", help="skip plate QC")

    run = sub.add_parser("run", help="ingest now")
    shotgrid(run)
    run.add_argument("--sheet")
    run.add_argument("--cut", help="EDL / FCP XML / FCPXML / OTIO")
    run.add_argument("--plates", nargs="*", default=[], help="plate folders or files")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--report", help="report folder (default ~/.shotgun/logs/sx_ingest/<time>)")

    w = sub.add_parser("watch", help="ingest whatever is dropped into a folder")
    shotgrid(w)
    w.add_argument("dropbox")
    w.add_argument("--interval", type=int, default=20)
    w.add_argument("--settle", type=int, default=15)
    w.add_argument("--once", action="store_true", help="handle what is there now, then exit")

    q = sub.add_parser("qc", help="plate QC only (no ShotGrid)")
    q.add_argument("paths", nargs="+")
    q.add_argument("--fps", type=float)
    q.add_argument("--first", type=int, default=1001)
    q.add_argument("--quick", action="store_true", help="check only suspicious frames in full")
    q.add_argument("--json", action="store_true")

    c = sub.add_parser("cut", help="show what a cut list holds (no ShotGrid)")
    c.add_argument("cut_list")
    c.add_argument("--fps", type=float, default=24.0)
    c.add_argument("--shot-pattern")
    r = sub.add_parser("rerender", help="make the review MOV of ingested shots again (new scope on the slate)")
    shotgrid(r)
    r.add_argument("--shots", nargs="*", default=[], help="Shot codes")
    r.add_argument("--sequence", help="every ingested Shot of this Sequence (e.g. EP_3)")
    r.add_argument("--all", action="store_true", help="every ingested Shot of the project")
    r.add_argument("--changed", action="store_true",
                   help="only shots whose slate (scope, description, status) differs from the MOV's")
    r.add_argument("--dry-run", action="store_true", help="list what would be rendered")
    d = sub.add_parser("doctor", help="read-only live check of the set-up (config, paths, preset, slate)")
    d.add_argument("--project", required=True, help="ShotGrid project name, code or id")
    d.add_argument("--sg-env", help="script-key file (default: the ShotGrid Desktop login)")
    d.add_argument("--core", help="tk-core python folder (default: found automatically)")
    d.add_argument("--shot", help="Shot code to resolve paths for (default: the newest Shot)")
    d.add_argument("--expect-config", help="config commit the project should run, e.g. 6a3ea1a")
    d.add_argument("--nuke", help="Nuke executable for the slate test (default: review_nuke / found)")
    d.add_argument("--no-slate", action="store_true", help="skip the Nuke -t slate test")
    d.add_argument("--keep", action="store_true", help="keep the slate self-test MOV")
    return parser


def rerender(session, shots=(), sequence=None, everything=False, changed=False, dry_run=False):
    """Review MOVs of ingested shots again. Returns the exit code."""
    if not (shots or sequence or everything):
        say("give --shots, --sequence or --all")
        return 1
    get = session.get_setting
    options = ingest_options.RunOptions(in_place=True)  # no plate template needed to re-render
    config = service.fast_config(get, session.get_template, options, session.core, session.human_user(),
                                 getattr(session.tk, "templates", None))
    config["fps"] = service.project_expect(session.sg, session.project).get("fps") or \
        get("ingest_edit_fps") or 24
    result = rerender_mod.plan(session.sg, session.project, config, shot_codes=list(shots) or None,
                               sequence=sequence, changed_only=changed)
    for code, why in result.skipped:
        say("SKIP %s: %s" % (code, why))
    for job in result.jobs:
        say(rerender_mod.describe(job))
    if not result.jobs:
        say("nothing to re-render")
        return 0 if result.skipped or dry_run else 1
    if dry_run:
        say("dry run: %d review MOV(s) would be rendered" % len(result.jobs))
        return 0
    paths = rerender_mod.write_jobs(result.jobs)
    dispatch = review_dispatch.Dispatch(service.dispatch_settings(
        get, session.serialized_user(), project_name=session.project.get("name")), log=say)
    _where, message = dispatch.run(paths, review_job.read_job)
    say("review MOVs: %s" % message)
    return 0 if _where else 1


def cmd_rerender(args, connect):
    session = connect()
    try:
        return rerender(session, args.shots, args.sequence, args.all, args.changed, args.dry_run)
    finally:
        session.close()


def cmd_doctor(args, connect):
    session = connect()
    try:
        return ingest_doctor.run(session, say, shot=args.shot, expect_config=args.expect_config,
                                 nuke=args.nuke, skip_slate=args.no_slate, keep=args.keep)
    finally:
        session.close()


def main(argv=None, connect=None):
    args = build_parser().parse_args(argv)
    if args.command in ("qc", "cut"):
        try:
            return cmd_qc(args) if args.command == "qc" else cmd_cut(args)
        except Exception as exc:
            say("ERROR: %s" % exc)
            return 1
    if args.command not in ("run", "watch", "doctor", "rerender"):
        build_parser().print_help()
        return 1

    def default_connect():
        return headless.bootstrap(args.project, sg_env=args.sg_env, core=args.core, log=say)

    connect = connect or default_connect
    if args.command == "doctor":
        try:
            return cmd_doctor(args, connect)
        except Exception as exc:
            say("ERROR: %s" % exc)
            if type(exc).__name__ != "HeadlessError":
                say(traceback.format_exc())
            return 1
    if args.command == "rerender":
        try:
            return cmd_rerender(args, connect)
        except Exception as exc:
            say("ERROR: %s" % exc)
            if type(exc).__name__ != "HeadlessError":
                say(traceback.format_exc())
            return 1
    kwargs = dict(plate_roots=args.plate_root, handles=args.handles, status=args.status,
                  task_template=args.task_template, cut_type=args.cut_type,
                  movs=not args.no_movs, qc=not args.no_qc, in_place=args.in_place,
                  replace_plates=args.replace_plates, start_frame=args.start_frame)
    try:
        if args.command == "watch":
            watch(args.dropbox, connect, args.interval, args.settle, args.once, kwargs)
            return 0
        if not (args.sheet or args.cut or args.plates):
            say("give --sheet, --cut and/or --plates")
            return 1
        session = connect()
        try:
            report = args.report or os.path.join(os.path.expanduser("~"), ".shotgun", "logs",
                                                 "sx_ingest", service.stamp())
            code, _r, _h = ingest(session, sheet=args.sheet, cut=args.cut, plates=args.plates,
                                  dry_run=args.dry_run, report_dir=report, **kwargs)
            return code
        finally:
            session.close()
    except SystemExit:
        raise
    except Exception as exc:
        say("ERROR: %s" % exc)
        if type(exc).__name__ != "HeadlessError":  # set-up problems need no traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
