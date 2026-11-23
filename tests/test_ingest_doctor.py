"""sx-ingest doctor: config commit, plate / MOV paths from REAL tk-core
templates (the config repo's templates.yml), the real translate hook for the
Hiero preset, a saved preset XML, and the Nuke -t slate self-test (Nuke faked
as a runner). The tk-core parts skip without TK_CORE_PYTHON / NFA_CFG_CORE."""
import importlib
import os
import re
import subprocess
import sys
import types

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "python", "tk_hiero_export"))
CFG = os.environ.get("NFA_CFG_CORE") or os.path.abspath(
    os.path.join(HERE, "..", "..", "nfa-shotgun-configuration", "core"))
CFG_SETTINGS = os.path.join(os.path.dirname(CFG), "env", "includes", "settings", "tk-hiero-export.yml")
TK_CORE = os.environ.get("TK_CORE_PYTHON") or "/home/claude/tk-core/python"
HAVE_TK = os.path.isdir(os.path.join(TK_CORE, "tank")) and os.path.isfile(os.path.join(CFG, "templates.yml"))
needs_tk = pytest.mark.skipif(not HAVE_TK, reason="needs TK_CORE_PYTHON and the config repo")

SHOT = {"type": "Shot", "id": 214, "code": "STRM_E3_0214", "sg_sequence": {"type": "Sequence", "id": 3, "name": "EP_3"}}


@pytest.fixture
def doc():
    if PKG not in sys.path:
        sys.path.insert(0, PKG)
    for name in ("ingest_doctor", "sx_ingest", "ingest_service", "review_dispatch"):
        sys.modules.pop(name, None)
    yield importlib.import_module("ingest_doctor")


# -- real templates from the config repo --------------------------------------------------
def _merge(dst, src):
    for k, v in (src or {}).items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


def real_templates(overrides=None):
    if TK_CORE not in sys.path:
        sys.path.insert(0, TK_CORE)
    from tank import template as tk_template, templatekey

    top = yaml.safe_load(open(os.path.join(CFG, "templates.yml")))
    data = {}
    for inc in top.get("includes", []):
        _merge(data, yaml.safe_load(open(os.path.normpath(os.path.join(CFG, inc)))))
    _merge(data, {k: v for k, v in top.items() if k != "includes"})
    paths = data["paths"]
    paths.update(overrides or {})
    for name, d in list(paths.items()):
        defn = d if isinstance(d, str) else d["definition"]
        while "@" in defn:
            m = re.search(r"@(\w+)", defn)
            ref = paths[m.group(1)]
            defn = defn.replace(m.group(0), ref if isinstance(ref, str) else ref["definition"])
        paths[name] = defn
    keys = templatekey.make_keys(data["keys"])
    return tk_template.make_template_paths(paths, keys, {"primary": {sys.platform: "/jobs/storm"}},
                                           default_root="primary")


# -- fakes ------------------------------------------------------------------------------------
class Context(object):
    def as_template_fields(self, template, validate=False):
        known = {"Sequence": "EP_3", "Shot": "STRM_E3_0214"}
        return {k: v for k, v in known.items() if k in template.keys}


class PC(object):
    def get_name(self):
        return "Primary"

    def get_shotgun_id(self):
        return 7

    def get_config_location(self):
        return CFG and os.path.dirname(CFG)


class Descriptor(object):
    def __init__(self, version):
        self.version = version

    def get_uri(self):
        return ("sgtk:descriptor:git_branch?branch=main&path=git@github.com:MayurWorks/"
                "nfa-shotgun-configuration.git&version=%s" % self.version)


class FakeTK(object):
    version = "v0.23.8"

    def __init__(self, templates, config_version="6a3ea1a0c0ffee"):
        self.templates = templates
        self.pipeline_configuration = PC()
        self.configuration_descriptor = Descriptor(config_version)
        self.roots = {"primary": "/jobs/storm"}

    def context_from_entity(self, entity_type, entity_id):
        return Context()


class FakeSG(object):
    def __init__(self, shots=(SHOT,), shot_fields=("code", "description", "sg_scope_of_work")):
        self.shots = list(shots)
        self.shot_fields = shot_fields

    def schema_field_read(self, entity_type):
        names = {"sg_scope_of_work": "Scope of Work", "description": "Description"}
        return dict((f, {"name": {"value": names.get(f, f)}}) for f in self.shot_fields)

    def find_one(self, entity_type, filters, fields=None, **kw):
        if entity_type == "Step":
            return {"type": "Step", "id": 1, "short_name": "CMP"}
        if entity_type == "Shot":
            codes = [f[2] for f in filters if f[0] == "code"]
            rows = [s for s in self.shots if not codes or s["code"] in codes]
            return rows[0] if rows else None
        return None


def config_settings():
    if PKG not in sys.path:
        sys.path.insert(0, PKG)
    import headless

    settings = headless.info_defaults()
    if os.path.isfile(CFG_SETTINGS):
        settings.update(yaml.safe_load(open(CFG_SETTINGS))["settings.tk-hiero-export"])
    settings.pop("location", None)
    settings["review_nuke"] = "/apps/linux/2d/foundary/Nuke15.2v1/Nuke15.2"
    return settings


class Session(object):
    def __init__(self, tk, sg=None, settings=None):
        self.tk, self.sg = tk, sg or FakeSG()
        self.project = {"type": "Project", "id": 93, "name": "storm"}
        self.settings = settings if settings is not None else config_settings()
        self.closed = False

    def get_setting(self, name, default=None):
        value = self.settings.get(name, default)
        return default if value is None else value

    def close(self):
        self.closed = True


def lines_of(report):
    return [(lvl, chk, msg) for lvl, chk, msg in report.lines]


def levels(report, check):
    return [lvl for lvl, chk, _m in report.lines if chk == check and lvl != "INFO"]


# -- config -----------------------------------------------------------------------------------
@needs_tk
def test_config_current_commit_and_shot_named_plates(doc):
    out = []
    report = doc.Report(out.append)
    doc.check_config(report, Session(FakeTK(real_templates())), expect="6a3ea1a")
    assert levels(report, "config") == ["OK", "OK"]
    assert "MayurWorks/nfa-shotgun-configuration" in out[0] + out[1]
    assert "Projects/Plates/{Sequence}/{Shot}/{Shot}.{SEQ}.exr" in out[-1]


@needs_tk
def test_config_old_commit_and_old_plate_template_fail(doc):
    old = {"shot_plate": "Projects/Plates/{Sequence}/{Shot}/p{version}/exr/{Shot}_plate_p{version}.{SEQ}.exr"}
    report = doc.Report(lambda m: None)
    doc.check_config(report, Session(FakeTK(real_templates(old), "8536150")), expect="6a3ea1a")
    fails = [m for lvl, _c, m in report.lines if lvl == "FAIL"]
    assert len(fails) == 2
    assert "point the project's Pipeline Configuration at 6a3ea1a" in fails[0]
    assert "old p### layout" in fails[1]
    assert report.exit_code() == 1


# -- paths ------------------------------------------------------------------------------------------
@needs_tk
def test_paths_resolve_shot_named(doc, tmp_path):
    report = doc.Report(lambda m: None)
    shot = doc.check_paths(report, Session(FakeTK(real_templates())), "STRM_E3_0214")
    assert shot["code"] == "STRM_E3_0214"
    text = "\n".join(m for _l, _c, m in report.lines)
    assert "/jobs/storm/Projects/Plates/EP_3/STRM_E3_0214/STRM_E3_0214.####.exr" in text
    assert "/jobs/storm/Projects/Plates/EP_3/STRM_E3_0214/mov/HD/STRM_E3_0214.mov" in text
    assert levels(report, "paths") == ["OK", "OK"]


@needs_tk
def test_paths_flag_legacy_copy_template_and_missing_shot(doc):
    session = Session(FakeTK(real_templates()))
    session.settings["template_copy_path"] = "hiero_copy_path_legacy"
    session.settings["Projectcode"] = "STRM"
    report = doc.Report(lambda m: None)
    doc.check_paths(report, session, "STRM_E3_0214")
    # the legacy template needs {Projectcode}: either it does not resolve, or it is flagged
    plate = [(lvl, m) for lvl, _c, m in report.lines if "plate" in m and "MOV" not in m]
    assert plate and plate[0][0] in ("WARN", "FAIL")

    report = doc.Report(lambda m: None)
    assert doc.check_paths(report, Session(FakeTK(real_templates()), FakeSG(())), "STRM_E9_9999") is None
    assert report.lines[0][0] == "FAIL" and "no Shot STRM_E9_9999" in report.lines[0][2]


# -- settings ---------------------------------------------------------------------------------------
def test_settings_missing_logo_warns(doc, tmp_path):
    session = Session(FakeTK({}), settings={"review_vendor_logo": str(tmp_path / "nope.png"),
                                            "review_slate_nk": ""})
    report = doc.Report(lambda m: None)
    doc.check_settings(report, session)
    assert any(lvl == "WARN" and "nope.png not found" in m for lvl, _c, m in report.lines)
    assert not any(lvl == "FAIL" for lvl, _c, _m in report.lines)  # the shipped slate .nk exists


# -- Hiero preset -----------------------------------------------------------------------------------
PRESET_XML = """<root presetname="tk_hiero_export.sg_shot_processor.ShotgunShotProcessor"
      tasktype="tk_hiero_export.sg_shot_processor.ShotgunShotProcessor">
  <exportRoot valuetype="str">/jobs/storm</exportRoot>
  <exportTemplate valuetype="list">
%s
  </exportTemplate>
</root>
"""
PAIR = """    <SequenceItem valuetype="tuple">
      <SequenceItem valuetype="str">%s</SequenceItem>
      <SequenceItem valuetype="tk_hiero_export.sg_copy_plate_export.ShotgunCopyPlatePreset">
        <root presetname="x" tasktype="y"><readPaths valuetype="list"/></root>
      </SequenceItem>
    </SequenceItem>"""


def write_preset(folder, paths, name="SlateX Ingest"):
    target = folder / "tk_hiero_export.sg_shot_processor.ShotgunShotProcessor"
    target.mkdir(parents=True, exist_ok=True)
    (target / ("%s.xml" % name)).write_text(PRESET_XML % "\n".join(PAIR % p for p in paths))


@needs_tk
def test_preset_current_stale_and_missing(doc, tmp_path):
    session = Session(FakeTK(real_templates()))
    wanted = doc.wanted_preset_paths(session)
    assert "Projects/Plates/{sequence}/{shot}/{shot}.####.exr" in wanted
    assert "Projects/Plates/{sequence}/{shot}/mov/HD/{shot}.mov" in wanted
    assert any(p.endswith(".nk") and "/CMP/" in p for p in wanted)  # Step short name from ShotGrid

    report = doc.Report(lambda m: None)
    doc.check_preset(report, session, roots=[str(tmp_path)])
    assert report.lines[0][0] == "OK" and "creates it" in report.lines[0][2]

    write_preset(tmp_path, sorted(wanted))
    report = doc.Report(lambda m: None)
    doc.check_preset(report, session, roots=[str(tmp_path)])
    assert report.lines[0][0] == "OK" and "matches the templates" in report.lines[0][2]

    old = sorted(wanted - {"Projects/Plates/{sequence}/{shot}/{shot}.####.exr"}) + [
        "Projects/Plates/{sequence}/{shot}/p{tk_version}/exr/{shot}_plate_p{tk_version}.####.exr"]
    write_preset(tmp_path, old)
    report = doc.Report(lambda m: None)
    doc.check_preset(report, session, roots=[str(tmp_path)])
    level, _c, message = report.lines[0]
    assert level == "WARN" and "is stale; the next ingest rebuilds it" in message
    assert "p{tk_version}" in message and "{shot}.####.exr" in message


def test_preset_unreadable_xml_warns(doc, tmp_path, monkeypatch):
    target = tmp_path / "proc"
    target.mkdir()
    (target / "SlateX Ingest.xml").write_text("<root><broken")
    monkeypatch.setattr(doc, "wanted_preset_paths", lambda session, hook_module=None: {"a"})
    report = doc.Report(lambda m: None)
    doc.check_preset(report, Session(FakeTK({}), settings={}), roots=[str(tmp_path)])
    assert report.lines[0][0] == "WARN" and "not read" in report.lines[0][2]


# -- slate in Nuke -t ----------------------------------------------------------------------------------
class Runner(object):
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        out = self.outputs.pop(0)
        if isinstance(out, BaseException):
            raise out
        folder = cmd[-1]
        assert os.path.isdir(folder)
        return subprocess.CompletedProcess(cmd, 0 if "SELFTEST OK" in out else 1, out, None)


def slate_session(nuke="/apps/linux/2d/foundary/Nuke15.2v1/Nuke15.2"):
    return Session(FakeTK({}), settings={"review_nuke": nuke, "review_nuke_args": "-t"})


def test_slate_netflix_ok_and_temp_folder_removed(doc):
    runner = Runner("[12:00:01] SELFTEST OK /tmp/x/sx_review_selftest.mov (4096 bytes, netflix slate)\n")
    report = doc.Report(lambda m: None)
    doc.check_slate(report, slate_session(), runner=runner)
    assert levels(report, "slate") == ["OK"]
    cmd, kw = runner.calls[0]
    assert cmd[:2] == ["/apps/linux/2d/foundary/Nuke15.2v1/Nuke15.2", "-t"]
    assert cmd[-2] == "--selftest" and cmd[-3].endswith("render_review.py")
    assert not os.path.exists(cmd[-1])
    assert "SHOTGUN_PIPELINE_CONFIGURATION_ID" not in kw["env"]


def test_slate_builtin_fallback_fails_with_reason(doc):
    runner = Runner("SELFTEST OK /tmp/x.mov (4096 bytes, built-in slate), 1 warning(s)\n"
                    "SELFTEST warning: nodePaste(/x/netflix_slate.nk): Text: unknown command\n")
    report = doc.Report(lambda m: None)
    doc.check_slate(report, slate_session(), runner=runner)
    level, _c, message = [line for line in report.lines if line[0] != "INFO"][0]
    assert level == "FAIL" and "NOT used" in message and "unknown command" in message


def test_slate_licence_retry_and_failures(doc):
    runner = Runner("Foundry: no licenses available for nuke_r\n",
                    "SELFTEST OK /tmp/x.mov (4096 bytes, netflix slate)\n")
    report = doc.Report(lambda m: None)
    doc.check_slate(report, slate_session(), runner=runner)
    assert len(runner.calls) == 2 and runner.calls[1][0][1:3] == ["-t", "-i"]
    assert levels(report, "slate") == ["OK"]

    report = doc.Report(lambda m: None)
    doc.check_slate(report, slate_session(), runner=Runner(subprocess.TimeoutExpired("nuke", 900)))
    assert levels(report, "slate") == ["FAIL"]

    report = doc.Report(lambda m: None)
    doc.check_slate(report, slate_session(), runner=Runner("Traceback ...\nImportError: nuke\n"))
    assert levels(report, "slate") == ["FAIL"] and "ImportError" in report.lines[-1][2]


def test_slate_without_nuke_fails(doc, monkeypatch):
    monkeypatch.setattr(doc.service, "find_nuke", lambda *a, **k: None)
    report = doc.Report(lambda m: None)
    doc.check_slate(report, slate_session(nuke=""), runner=Runner())
    assert report.lines[0][0] == "FAIL" and "review_nuke" in report.lines[0][2]


# -- the whole run and the CLI ---------------------------------------------------------------------------
@needs_tk
def test_run_all_ok_exit_0_and_cli(doc, tmp_path, monkeypatch):
    session = Session(FakeTK(real_templates()))
    session.settings["review_vendor_logo"] = ""
    out = []
    code = doc.run(session, out.append, shot="STRM_E3_0214", expect_config="6a3ea1a",
                   preset_roots=[str(tmp_path)],
                   runner=Runner("SELFTEST OK /tmp/x.mov (1 bytes, netflix slate)\n"))
    assert code == 0, "\n".join(out)
    assert out[-1].startswith("doctor: ") and "0 failure(s)" in out[-1]

    import sx_ingest

    monkeypatch.setattr(doc, "PRESET_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(sx_ingest.ingest_doctor, "PRESET_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(sx_ingest.ingest_doctor.check_preset, "__defaults__", ((str(tmp_path),), None))
    said = []
    monkeypatch.setattr(sx_ingest, "say", said.append)
    code = sx_ingest.main(["doctor", "--project", "storm", "--no-slate", "--expect-config", "8536150"],
                          connect=lambda: session)
    assert code == 1 and session.closed
    assert any("expected 8536150" in line for line in said)


def test_one_crashing_check_does_not_hide_the_rest(doc, monkeypatch):
    monkeypatch.setattr(doc, "check_paths", lambda *a: 1 / 0)
    session = Session(FakeTK({}), settings={"review_slate_nk": ""})
    out = []
    code = doc.run(session, out.append, skip_slate=True, preset_roots=[])
    text = "\n".join(out)
    assert code == 1 and "ZeroDivisionError" in text and "settings" in text and "skipped" in text


def test_hook_path_forms(doc, tmp_path):
    class Cfg(object):
        def get_config_location(self):
            return str(tmp_path)

    tk = types.SimpleNamespace(pipeline_configuration=Cfg())
    app_hook = os.path.join(doc.APP_ROOT, "hooks", "hiero_translate_template.py")
    for value in ("hiero_translate_template", "default", "{self}/hiero_translate_template.py", None):
        session = Session(tk, settings={"hook_translate_template": value})
        assert doc.hook_path(session) == app_hook
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "hiero_translate_template.py").write_text("")
    session = Session(tk, settings={"hook_translate_template": "hiero_translate_template"})
    assert doc.hook_path(session) == str(tmp_path / "hooks" / "hiero_translate_template.py")
    session = Session(tk, settings={"hook_translate_template": "{config}/sx/translate.py"})
    assert doc.hook_path(session) == str(tmp_path / "hooks" / "sx" / "translate.py")
    assert os.path.isfile(app_hook)


def test_scope_field_present_missing_and_empty(doc):
    report = doc.Report(lambda m: None)
    doc.check_scope_field(report, Session(FakeTK({}), settings={"review_scope_field": "sg_scope_of_work"}))
    assert report.lines[0][0] == "OK" and "Shot.sg_scope_of_work ('Scope of Work')" in report.lines[0][2]
    assert "Description and Notes left alone" in report.lines[0][2]

    report = doc.Report(lambda m: None)
    doc.check_scope_field(report, Session(FakeTK({}), FakeSG(shot_fields=("code", "description")),
                                          settings={"review_scope_field": "sg_scope_of_work"}))
    assert report.lines[0][0] == "FAIL" and "ensure_schema.py" in report.lines[0][2]

    report = doc.Report(lambda m: None)
    doc.check_scope_field(report, Session(FakeTK({}), settings={"review_scope_field": ""}))
    assert report.lines[0][0] == "INFO"


# -- a path-descriptor config (storm): the commit is the folder's git HEAD ------------------------
def _path_config(tmp_path, dirty=False):
    import subprocess
    repo = tmp_path / "nfa-shotgun-configuration"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo)] + list(a), check=True, capture_output=True)  # noqa: E731
    git("init", "-q")
    (repo / "a.yml").write_text("x: 1\n")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
    if dirty:
        (repo / "a.yml").write_text("x: 2\n")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    class PathDescriptor(object):
        version = None

        def get_uri(self):
            return "sgtk:descriptor:path?linux_path=%s" % repo

        def get_path(self):
            return str(repo)

    return repo, head, PathDescriptor()


@needs_tk
def test_path_descriptor_config_is_checked_by_its_git_commit(doc, tmp_path):
    repo, head, descriptor = _path_config(tmp_path)
    tk = FakeTK(real_templates())
    tk.configuration_descriptor = descriptor
    report = doc.Report(lambda m: None)
    doc.check_config(report, Session(tk), expect=head[:7])
    assert levels(report, "config") == ["OK", "OK"]
    report = doc.Report(lambda m: None)
    doc.check_config(report, Session(tk), expect="5ae1fca")
    fail = [m for lvl, _c, m in report.lines if lvl == "FAIL"][0]
    assert "check out 5ae1fca in %s" % repo in fail and "no ShotGrid change" in fail


@needs_tk
def test_uncommitted_changes_in_the_config_folder_are_a_warning(doc, tmp_path):
    repo, head, descriptor = _path_config(tmp_path, dirty=True)
    tk = FakeTK(real_templates())
    tk.configuration_descriptor = descriptor
    report = doc.Report(lambda m: None)
    doc.check_config(report, Session(tk), expect=head[:7])
    assert "WARN" in levels(report, "config")
    assert any("uncommitted changes" in m for lvl, _c, m in report.lines if lvl == "WARN")


def test_git_commit_of_a_folder_that_is_not_a_repo(doc, tmp_path):
    assert doc.git_commit(str(tmp_path)) == (None, False)
