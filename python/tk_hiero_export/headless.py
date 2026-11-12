# MIT License
#
# Copyright (c) 2026 SlateX
#
# Toolkit without Hiero: find tk-core, log in, bootstrap the project's
# pipeline configuration (the same one Desktop uses) and read the
# tk-hiero-export settings from it, so the headless ingest behaves exactly
# like the ingest panel.
#
# Login, in this order:
#   --sg-env FILE   a script key: SHOTGRID_URL, SCRIPT_NAME, SHOTGRID_API_KEY
#                   (+ SHOTGRID_HTTP_PROXY) lines - for a server / watch folder
#   otherwise       the person logged in to ShotGrid Desktop on this machine
#
# tk-core, in this order: --core, $SX_TK_CORE, the newest core Desktop has
# cached under ~/.shotgun, the shared bundle cache.

import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
INFO_YML = os.path.abspath(os.path.join(HERE, "..", "..", "info.yml"))
CORE_GLOBS = (
    "~/.shotgun/*/*/cfg/install/core/python",
    "/apps/shotgun/repos/bundle_cache/app_store/tk-core/v*/python",
    "/apps/shotgun/bundle_cache/app_store/tk-core/v*/python",
)


class HeadlessError(Exception):
    pass


def _is_core(path):
    return bool(path) and os.path.isfile(os.path.join(path, "sgtk", "__init__.py"))


def _version_key(path):
    match = re.search(r"/v(\d+)\.(\d+)\.(\d+)", path)
    return tuple(int(x) for x in match.groups()) if match else (0, 0, 0)


def find_core(explicit=None, environ=None, globs=CORE_GLOBS):
    environ = os.environ if environ is None else environ
    for path in (explicit, environ.get("SX_TK_CORE")):
        if path:
            if _is_core(path):
                return path
            raise HeadlessError("no tk-core at %s (expected sgtk/__init__.py inside)" % path)
    cached = [p for p in glob.glob(os.path.expanduser(globs[0])) if _is_core(p)]
    if cached:
        return max(cached, key=lambda p: os.path.getmtime(p))
    shared = [p for g in globs[1:] for p in glob.glob(g) if _is_core(p)]
    if shared:
        return max(shared, key=_version_key)
    raise HeadlessError("tk-core not found: pass --core or set SX_TK_CORE (log in to ShotGrid "
                        "Desktop once on this machine and its cached core is used)")


def import_sgtk(core):
    if core not in sys.path:
        sys.path.insert(0, core)
    import sgtk  # noqa: E402

    return sgtk


def read_env_file(path):
    values = {}
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    missing = [k for k in ("SHOTGRID_URL", "SCRIPT_NAME", "SHOTGRID_API_KEY") if not values.get(k)]
    if missing:
        raise HeadlessError("%s is missing %s" % (path, ", ".join(missing)))
    return values


def authenticate(sgtk, sg_env=None):
    auth = sgtk.authentication.ShotgunAuthenticator()
    if sg_env:
        v = read_env_file(sg_env)
        user = auth.create_script_user(api_script=v["SCRIPT_NAME"], api_key=v["SHOTGRID_API_KEY"],
                                       host=v["SHOTGRID_URL"],
                                       http_proxy=v.get("SHOTGRID_HTTP_PROXY") or None)
    else:
        user = auth.get_user()
    sgtk.set_authenticated_user(user)
    return user


def find_project(sg, ref):
    """A Project by id, name, Toolkit name or code."""
    ref = str(ref).strip()
    if ref.isdigit():
        found = sg.find_one("Project", [["id", "is", int(ref)]], ["name"])
        if found:
            return found
    try:
        known = set(sg.schema_field_read("Project"))
    except Exception:
        known = {"name"}
    for field in ("name", "tank_name", "sg_code", "sg_projectcode", "code"):
        if field not in known:
            continue
        found = sg.find("Project", [[field, "is", ref]], ["name"])
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise HeadlessError("%d projects have %s '%s'; use the project id" % (len(found), field, ref))
    raise HeadlessError("no ShotGrid project '%s' (give its name, code or id)" % ref)


def info_defaults(path=INFO_YML):
    """Every tk-hiero-export setting's default, from info.yml."""
    try:
        import yaml
    except ImportError:
        from tank_vendor import yaml
    with open(path) as handle:
        data = yaml.safe_load(handle) or {}
    return dict((k, (v or {}).get("default_value")) for k, v in (data.get("configuration") or {}).items())


def app_settings(tk, project, engine="tk-nuke", app="tk-hiero-export", log=None):
    """The app's settings as the project's configuration has them, over the
    app's own defaults."""
    settings = info_defaults()
    try:
        context = tk.context_from_entity("Project", project["id"])
        env = tk.pipeline_configuration.get_environment("project", context)
        settings.update(env.get_app_settings(engine, app) or {})
    except Exception as exc:
        if log:
            log("warning: %s settings not read from the configuration (%s); app defaults used"
                % (app, exc))
    settings.pop("location", None)
    return settings


class Session(object):
    def __init__(self, sgtk, tk, sg, project, user, settings, core, engine=None):
        self.sgtk, self.tk, self.sg = sgtk, tk, sg
        self.project = {"type": "Project", "id": project["id"], "name": project.get("name")}
        self.user, self.settings, self.core, self.engine = user, settings, core, engine

    def get_setting(self, name, default=None):
        value = self.settings.get(name, default)
        return default if value is None else value

    def get_template(self, name):
        template_name = self.settings.get(name)
        if not template_name:
            return None
        return self.tk.templates.get(template_name)

    def human_user(self):
        try:
            return self.sgtk.util.get_current_user(self.tk)
        except Exception:
            return None

    def serialized_user(self):
        try:
            return self.sgtk.authentication.serialize_user(self.user)
        except Exception:
            return None

    def close(self):
        if self.engine is not None:
            try:
                self.engine.destroy()
            except Exception:
                pass


def bootstrap(project_ref, sg_env=None, core=None, log=print, plugin_id="basic.shell"):
    core = find_core(core)
    sgtk = import_sgtk(core)
    log("tk-core %s" % core)
    user = authenticate(sgtk, sg_env)
    sg = user.create_sg_connection()
    project = find_project(sg, project_ref)
    log("project %s (id %s)" % (project.get("name"), project["id"]))
    manager = sgtk.bootstrap.ToolkitManager(user)
    manager.plugin_id = plugin_id
    entity = {"type": "Project", "id": project["id"]}
    engine = None
    try:
        engine = manager.bootstrap_engine("tk-shell", entity=entity)
        tk = engine.sgtk
    except Exception as exc:
        log("tk-shell did not start (%s); using the configuration without an engine" % exc)
        path, _descriptor = manager.prepare_engine("tk-shell", entity)
        tk = sys.modules["sgtk"].sgtk_from_path(path)
    sgtk = sys.modules.get("sgtk", sgtk)  # the bootstrap may have swapped tk-core
    try:
        core = os.path.dirname(os.path.dirname(os.path.abspath(sgtk.__file__)))
    except (AttributeError, TypeError):
        pass
    settings = app_settings(tk, project, log=log)
    return Session(sgtk, tk, tk.shotgun if hasattr(tk, "shotgun") else sg, project, user, settings,
                   core, engine)
