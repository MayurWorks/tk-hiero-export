# MIT License
#
# Copyright (c) 2026 SlateX
"""
sx-ingest doctor: on a real workstation, check what can only be checked live.
Read-only: nothing is created in ShotGrid, no folder is made, no plate is
touched; the slate self-test MOV goes to a temporary folder that is deleted.

  config     which Pipeline Configuration and config commit the project really
             runs (the config is a git_branch descriptor: a pushed commit is
             live only once the project's Pipeline Configuration points at it),
             and that it has the shot-named plate templates, not p###.
  paths      the plate and review MOV paths for one real Shot,
             resolved by Toolkit from that configuration.
  settings   the tk-hiero-export settings the configuration gives the ingest,
             that the files they name (slate .nk, vendor logo) exist, and that
             the Shot field for Scope of Work (review_scope_field) exists.
  preset     the Hiero ingest preset saved under ~/.nuke/Processors: current, or
             stale (Hiero rebuilds a stale one from the templates at the next
             ingest and logs "rebuilding it from the templates").
  slate      Nuke -t renders the review self-test MOV with the studio Netflix
             slate group (not the built-in fallback slate).

Exit 0: all OK; 2: warnings only; 1: something failed.
"""

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ElementTree

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import ingest_service as service  # noqa: E402
import review_dispatch  # noqa: E402

APP_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
PRESET_ROOTS = ("~/.nuke/Processors",)
OK, WARN, FAIL, INFO = "OK", "WARN", "FAIL", "INFO"
OLD_PLATE_MARKS = ("p{version}", "_plate_p", "/p###/")


class Report(object):
    def __init__(self, say):
        self.say = say
        self.lines = []

    def add(self, level, check, message):
        self.lines.append((level, check, message))
        for i, text in enumerate(str(message).splitlines() or [""]):
            self.say("%-4s %-9s %s" % (level if i == 0 else "", check if i == 0 else "", text))

    def exit_code(self):
        levels = set(level for level, _c, _m in self.lines)
        return 1 if FAIL in levels else 2 if WARN in levels else 0

    def summary(self):
        count = lambda lvl: len([1 for line in self.lines if line[0] == lvl])  # noqa: E731
        return "doctor: %d OK, %d warning(s), %d failure(s)" % (count(OK), count(WARN), count(FAIL))


# -- config -----------------------------------------------------------------------------
def config_info(tk):
    """(pipeline configuration name, id, descriptor uri, version) - None where
    this tk-core does not say."""
    pc = getattr(tk, "pipeline_configuration", None)

    def call(obj, name):
        try:
            return getattr(obj, name)()
        except Exception:
            return None

    descriptor = getattr(tk, "configuration_descriptor", None)
    return (call(pc, "get_name") or getattr(tk, "configuration_name", None),
            call(pc, "get_shotgun_id"),
            call(descriptor, "get_uri") if descriptor is not None else None,
            getattr(descriptor, "version", None) if descriptor is not None else None)


def git_commit(path, run=None):
    """(commit, dirty) of the git checkout at ``path``; (None, False) when it
    is not one. A path-descriptor config (storm: /apps/shotgun/repos/NFA/
    nfa-shotgun-configuration) has no descriptor version: its commit is
    whatever that folder has checked out."""
    import subprocess

    run = run or (lambda args: subprocess.run(args, capture_output=True, text=True, timeout=20))
    try:
        head = run(["git", "-C", path, "rev-parse", "HEAD"])
        if head.returncode != 0:
            return None, False
        status = run(["git", "-C", path, "status", "--porcelain", "--untracked-files=no"])
        return head.stdout.strip(), bool(status.stdout.strip())
    except Exception:
        return None, False


def config_path(tk):
    """The folder a path / dev descriptor config is read from, else None."""
    descriptor = getattr(tk, "configuration_descriptor", None)
    for getter in ("get_path",):
        try:
            path = getattr(descriptor, getter)()
            if path and os.path.isdir(path):
                return path
        except Exception:
            pass
    return None


def check_config(report, session, expect=None, git=None):
    name, pc_id, uri, version = config_info(session.tk)
    folder, dirty = None, False
    if not version:
        folder = config_path(session.tk)
        if folder:
            version, dirty = git_commit(folder, git)
            if dirty:
                report.add(WARN, "config", "the config folder %s has uncommitted changes: what runs "
                           "is not exactly commit %s" % (folder, (version or "?")[:7]))
    core = getattr(session.tk, "version", None)
    report.add(INFO, "config", "tk-core %s; Pipeline Configuration %s (id %s)\n%s"
               % (core or "?", name or "?", pc_id or "?", uri or "descriptor unknown"))
    if expect:
        if version and (str(version).startswith(expect) or expect.startswith(str(version))):
            report.add(OK, "config", "config commit %s is the one expected (%s)" % (version, expect))
        else:
            where = ("check out %s in %s (path descriptor: no ShotGrid change)" % (expect, folder)
                     if folder else "point the project's Pipeline Configuration at %s (Descriptor field)"
                     % expect)
            report.add(FAIL, "config", "config is at %s, expected %s: %s, then restart Desktop/Hiero/Nuke"
                       % ((version or "an unknown version")[:12], expect, where))
    templates = getattr(session.tk, "templates", None) or {}
    plate = templates.get("shot_plate")
    if plate is None:
        report.add(FAIL, "config", "the configuration has no shot_plate template")
        return
    definition = getattr(plate, "definition", "")
    if any(mark in definition for mark in OLD_PLATE_MARKS):
        report.add(FAIL, "config", "shot_plate is still the old p### layout (%s): this project "
                   "runs an older config commit" % definition)
    elif not definition.endswith("{Shot}.{SEQ}.exr"):
        report.add(WARN, "config", "shot_plate is %s (expected .../{Shot}/{Shot}.{SEQ}.exr)" % definition)
    else:
        report.add(OK, "config", "shot_plate: %s" % definition)


# -- paths for one Shot ---------------------------------------------------------------------
def pick_shot(sg, project, code=None):
    filters = [["project", "is", {"type": "Project", "id": project["id"]}]]
    if code:
        filters.append(["code", "is", code])
    return sg.find_one("Shot", filters, ["code", "sg_sequence"], order=[{"field_name": "id", "direction": "desc"}])


def resolve(tk, template, shot, frame=1001):
    """The path of ``template`` for ``shot`` (frames as ####), or raises."""
    context = tk.context_from_entity("Shot", shot["id"])
    fields = context.as_template_fields(template, validate=False) or {}
    fields.setdefault("Shot", shot["code"])
    if shot.get("sg_sequence"):
        fields.setdefault("Sequence", shot["sg_sequence"].get("name"))
    keys = getattr(template, "keys", {}) or {}
    for name, key in keys.items():
        if name not in fields and type(key).__name__ == "SequenceKey":
            fields[name] = "FORMAT: #"
    fields.setdefault("version", 1)
    return template.apply_fields(fields)


def check_paths(report, session, shot_code=None):
    shot = pick_shot(session.sg, session.project, shot_code)
    if shot is None:
        report.add(FAIL if shot_code else WARN, "paths", "no Shot %s in %s" % (
            shot_code or "at all", session.project.get("name")))
        return None
    code = shot["code"]
    names = (("plate", "template_copy_path", "shot_plate"),
             ("review MOV", "template_plate_path", "hiero_plate_path"))
    templates = getattr(session.tk, "templates", None) or {}
    for label, setting, expected in names:
        name = session.get_setting(setting)
        template = templates.get(name) if name else None
        if template is None:
            report.add(FAIL, "paths", "%s: %s = %r is not a template in this configuration"
                       % (label, setting, name))
            continue
        try:
            path = resolve(session.tk, template, shot).replace("\\", "/")
        except Exception as exc:
            report.add(FAIL, "paths", "%s (%s) does not resolve for %s: %s" % (label, name, code, exc))
            continue
        problems = []
        if name != expected:
            problems.append("%s is %s, the config ships %s" % (setting, name, expected))
        base = os.path.basename(path)
        if not base.startswith(code + "."):
            problems.append("file name is not <Shot>.*")
        if label == "plate" and any(mark in path for mark in ("/p0", "_plate_p")):
            problems.append("old p### plate layout")
        if label == "review MOV" and "/mov/HD/" not in path:
            problems.append("not under mov/HD/")
        folder = os.path.dirname(path)
        where = "folder exists" if os.path.isdir(folder) else "folder not made yet"
        report.add(WARN if problems else OK, "paths", "%s %s: %s  (%s)%s" % (
            code, label, path, where, "\n  " + "; ".join(problems) if problems else ""))
    return shot


# -- settings ---------------------------------------------------------------------------------
def check_settings(report, session):
    get = session.get_setting
    copy = get("ingest_copy_plates", True)
    report.add(INFO, "settings", "plates %s; review MOVs rendered on: %s; codec %s (uploaded: %s); formats %s" % (
        "copied into the project" if copy is not False else "registered in place",
        get("review_render_on") or "auto", get("review_codec") or "?",
        get("review_upload_proxy") or "h264", get("review_formats") or "?"))
    for setting, what, needed in (("review_slate_nk", "Netflix slate .nk", False),
                                  ("review_vendor_logo", "vendor logo", False)):
        path = get(setting)
        if not path:
            report.add(OK if not needed else FAIL, "settings", "%s: app default" % setting)
        elif os.path.isfile(path):
            report.add(OK, "settings", "%s: %s" % (setting, path))
        else:
            report.add(WARN, "settings", "%s: %s not found (%s left out of the MOVs)" % (setting, path, what))
    slate = get("review_slate_nk") or os.path.join(APP_ROOT, "resources", "review", "netflix_slate.nk")
    if not os.path.isfile(slate):
        report.add(FAIL, "settings", "Netflix slate %s missing: MOVs get the built-in slate" % slate)
    check_scope_field(report, session)


def check_scope_field(report, session):
    """The Shot field a sheet's Scope of Work goes to must exist, or the
    scope reaches the slate only."""
    field = session.get_setting("review_scope_field")
    if not field:
        report.add(INFO, "settings", "review_scope_field is empty: Scope of Work goes on the slate only")
        return
    try:
        schema = session.sg.schema_field_read("Shot")
    except Exception as exc:
        report.add(WARN, "settings", "Shot fields not read (%s); %s not checked" % (exc, field))
        return
    if field in schema:
        name = ((schema[field].get("name") or {}).get("value")) or field
        report.add(OK, "settings", "Scope of Work -> Shot.%s ('%s')%s" % (
            field, name, "; Description and Notes left alone" if field != "description" else ""))
    else:
        report.add(FAIL, "settings", "Shot has no field %s: Scope of Work would not be saved. Run "
                   "nfa-shotgrid-project-creator/ensure_schema.py, or set review_scope_field" % field)


# -- Hiero preset -------------------------------------------------------------------------------
class _HookParent(object):
    """What hiero_translate_template.py needs from its app, from a headless Session."""

    def __init__(self, session):
        self.session = session
        self.shotgun = session.sg
        self.sgtk = self.tank = session.tk
        self.warnings = []

    def get_setting(self, name, default=None):
        return self.session.get_setting(name, default)

    def log_warning(self, msg):
        self.warnings.append(msg)

    log_error = log_warning

    def log_debug(self, msg):
        pass

    log_info = log_debug


def hook_path(session, setting="hook_translate_template"):
    value = session.get_setting(setting) or "{self}/hiero_translate_template.py"
    if value.startswith("{self}/"):
        return os.path.join(APP_ROOT, "hooks", value[len("{self}/"):])
    if value.startswith("{config}/"):
        root = session.tk.pipeline_configuration.get_config_location()
        return os.path.join(root, "hooks", value[len("{config}/"):])
    if value == "default" or "/" not in value:  # old style: the config's hook, else the app's
        name = "hiero_translate_template" if value == "default" else value
        try:
            config_hook = os.path.join(session.tk.pipeline_configuration.get_config_location(),
                                       "hooks", name + ".py")
        except Exception:
            config_hook = None
        if value != "default" and config_hook and os.path.isfile(config_hook):
            return config_hook
        return os.path.join(APP_ROOT, "hooks", name + ".py")
    raise ValueError("hook_translate_template %r: only {self}/, {config}/ and plain hook names "
                     "are checked" % value)


def wanted_preset_paths(session, hook_module=None):
    """The ingest preset's export paths as tk-hiero-export builds them
    (app.ingest_preset_paths): the templates through the translate hook."""
    if hook_module is None:
        import tank.hook as hook_module
    hook = hook_module.create_hook_instance([hook_path(session)], _HookParent(session))
    paths = []
    for setting, output_type in (("template_nuke_script_path", "script"),
                                 ("template_plate_path", "plate"),
                                 ("template_copy_path", "copy")):
        template = session.tk.templates.get(session.get_setting(setting))
        paths.append(hook.execute(template=template, output_type=output_type).replace("\\", "/"))
    return set(paths)


def preset_files(name, roots=PRESET_ROOTS):
    found = []
    for root in roots:
        root = os.path.expanduser(root)
        for path in glob.glob(os.path.join(root, "**", "*.xml"), recursive=True):
            if os.path.splitext(os.path.basename(path))[0] == name:
                found.append(path)
    return sorted(found, key=os.path.getmtime, reverse=True)


def preset_xml_paths(path):
    """The export paths in a saved Hiero processor preset: the first item of
    every (path, task preset) pair of its exportTemplate."""
    root = ElementTree.parse(path).getroot()
    template = root.find(".//exportTemplate")
    if template is None:
        raise ValueError("no exportTemplate in %s" % path)
    paths = set()
    for pair in list(template):
        children = list(pair)
        if children and (children[0].text or "").strip():
            paths.add(children[0].text.strip().replace("\\", "/"))
    return paths


def check_preset(report, session, roots=PRESET_ROOTS, hook_module=None):
    name = session.get_setting("ingest_preset_name") or "SlateX Ingest"
    try:
        wanted = wanted_preset_paths(session, hook_module)
    except Exception as exc:
        report.add(WARN, "preset", "preset paths not worked out from the templates: %s" % exc)
        return
    files = preset_files(name, roots)
    if not files:
        report.add(OK, "preset", "no saved '%s' preset: Hiero creates it from the templates at "
                   "its first ingest:\n  %s" % (name, "\n  ".join(sorted(wanted))))
        return
    try:
        have = preset_xml_paths(files[0])
    except Exception as exc:
        report.add(WARN, "preset", "%s not read (%s); Hiero checks it at the next ingest" % (files[0], exc))
        return
    if have == wanted:
        report.add(OK, "preset", "'%s' (%s) matches the templates" % (name, files[0]))
    else:
        report.add(WARN, "preset", "'%s' (%s) is stale; the next ingest rebuilds it (Hiero logs "
                   "\"rebuilding it from the templates\")\n  saved:  %s\n  wanted: %s"
                   % (name, files[0], "\n          ".join(sorted(have - wanted)) or "-",
                      "\n          ".join(sorted(wanted - have)) or "-"))


# -- the slate in Nuke -t -------------------------------------------------------------------------
def check_slate(report, session, nuke=None, runner=subprocess.run, timeout=900, keep=False):
    settings = service.dispatch_settings(session.get_setting, nuke_exe=nuke)
    if nuke:
        settings["nuke"] = nuke
    if not settings.get("nuke"):
        report.add(FAIL, "slate", "no Nuke executable: set review_nuke or pass --nuke")
        return
    folder = tempfile.mkdtemp(prefix="sx_doctor_")
    env = review_dispatch.review_worker.clean_env()
    try:
        output, code = "", None
        for flags in (settings.get("nuke_args") or "-t", "-t -i"):
            settings["nuke_args"] = flags
            cmd = review_dispatch.Dispatch(settings).selftest_command(folder)
            report.add(INFO, "slate", " ".join(cmd))
            try:
                proc = runner(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, env=env, timeout=timeout)
            except subprocess.TimeoutExpired:
                report.add(FAIL, "slate", "Nuke did not finish the self-test in %ds" % timeout)
                return
            except OSError as exc:
                report.add(FAIL, "slate", "Nuke did not start: %s" % exc)
                return
            output, code = proc.stdout or "", proc.returncode
            if "SELFTEST OK" in output or not review_dispatch.review_worker.licence_refused(output):
                break
            report.add(INFO, "slate", "no render licence for %s; trying an interactive licence" % flags)
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        ok = [line for line in lines if "SELFTEST OK" in line]
        warnings = [line.split("SELFTEST warning:", 1)[-1].strip()
                    for line in lines if "SELFTEST warning" in line]
        if not ok:
            report.add(FAIL, "slate", "self-test failed (exit %s):\n  %s" % (code, "\n  ".join(lines[-15:])))
        elif "netflix slate" in ok[-1]:
            report.add(WARN if warnings else OK, "slate", "%s%s" % (
                ok[-1], "".join("\n  " + w for w in warnings)))
        else:
            report.add(FAIL, "slate", "%s - the Netflix slate group was NOT used:%s" % (
                ok[-1], "".join("\n  " + w for w in warnings) or " (no warning printed)"))
    finally:
        if keep:
            report.add(INFO, "slate", "self-test MOV kept in %s" % folder)
        else:
            shutil.rmtree(folder, ignore_errors=True)


# -- all of it ---------------------------------------------------------------------------------------
def run(session, say, shot=None, expect_config=None, nuke=None, skip_slate=False, keep=False,
        preset_roots=PRESET_ROOTS, runner=subprocess.run):
    report = Report(say)
    for step in (lambda: check_config(report, session, expect_config),
                 lambda: check_paths(report, session, shot),
                 lambda: check_settings(report, session),
                 lambda: check_preset(report, session, preset_roots)):
        try:
            step()
        except Exception as exc:  # one broken check must not hide the others
            report.add(FAIL, "doctor", "check crashed: %r" % exc)
    if skip_slate:
        report.add(INFO, "slate", "skipped (--no-slate)")
    else:
        check_slate(report, session, nuke=nuke, runner=runner, keep=keep)
    say(report.summary())
    return report.exit_code()
