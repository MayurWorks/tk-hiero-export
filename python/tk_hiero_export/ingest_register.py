# MIT License
#
# Copyright (c) 2026 SlateX
#
# "Register in place": make plates that already sit on the server count as
# ingested, without Hiero copying a single frame. Per plate it finds or creates
# the Sequence and Shot (frame range from the files, status, task template),
# creates the Shot's folders, and registers the EXR sequence where it is as the
# Shot's "Plate" PublishedFile - the same records the Hiero export leaves, so
# Nuke's plate Read, the Loader and the ingest gate treat both alike.
#
# No Hiero and no Qt in here: ShotGrid, tk and sgtk are passed in, so the same
# Registrar can run from the panel or from a command-line tool.

import os

try:
    from . import ingest_plan as plan
    from . import plate_publish as pp
except ImportError:  # unit tests load the files directly
    import ingest_plan as plan
    import plate_publish as pp

_STATUS_FIELD = "sg_status_list"


def cut_fields(sequence):
    """Shot frame-range fields from the frames on disk (no handles)."""
    first, last = sequence.first, sequence.last
    return {
        "sg_head_in": first,
        "sg_cut_in": first,
        "sg_cut_out": last,
        "sg_tail_out": last,
        "sg_cut_duration": last - first + 1,
        "sg_working_duration": last - first + 1,
    }


def version_from_path(path):
    """Plate version in the file name (``_p003`` / ``_v003``), or None."""
    name = pp._FRAME_TOKEN.sub("", os.path.basename(path.replace("\\", "/")))
    match = pp._VERSION_TOKEN.search(os.path.splitext(name)[0])
    return int(match.group(0)[2:]) if match else None


class Registrar(object):
    """Registers plan items (ingest_plan.PlanItem) in place. One per run."""

    def __init__(self, sg, tk, sgtk_module, project, plate_type,
                 default_template=None, logger=None):
        self.sg, self.tk, self.sgtk = sg, tk, sgtk_module
        self.project = {"type": "Project", "id": project["id"]}
        self.plate_type = plate_type
        self.default_template = default_template
        self.logger = logger
        self._sequences = {}
        self._templates = {}
        self.roots = [r.replace("\\", "/").rstrip("/") + "/"
                      for r in (getattr(tk, "roots", None) or {}).values() if r]

    # -- one plate --------------------------------------------------------------
    def register(self, item):
        """(ok, message) for one plan item. Never raises."""
        if not item.ok:
            return False, "skipped: " + item.message
        try:
            return self._register(item)
        except Exception as exc:
            if self.logger:
                self.logger.exception("register in place failed for %s" % item.shot_code)
            return False, "failed: %s" % exc

    def _register(self, item):
        pattern = item.sequence.pattern
        shot, created = self._shot(item)
        self.tk.create_filesystem_structure("Shot", shot["id"])

        existing = self._existing_version(shot, pattern)
        if existing is not None:
            return True, "already registered as v%03d" % existing

        version = version_from_path(pattern) or self._next_version(shot)
        context = self.tk.context_from_entity("Shot", shot["id"])
        published = pp.register_plate_publish(
            self.sgtk, self.tk, self.sg, context, pattern, version,
            self.plate_type, logger=self.logger,
        )
        if not published:
            return False, "failed: not registered - missing, empty or no frames (see log)"
        message = "%s Shot, registered v%03d in place" % (
            "created" if created else "matched", version)
        if not self.under_project_storage(pattern):
            message += " - WARNING: outside project storage, moving the files breaks it"
        return True, message

    # -- ShotGrid entities -------------------------------------------------------
    def _sequence(self, code):
        if code not in self._sequences:
            found = self.sg.find_one(
                "Sequence", [["project", "is", self.project], ["code", "is", code]], ["code"])
            self._sequences[code] = found or self.sg.create(
                "Sequence", {"project": self.project, "code": code})
        return self._sequences[code]

    def _template(self, code):
        if code and code not in self._templates:
            self._templates[code] = self.sg.find_one(
                "TaskTemplate", [["code", "is", code]], ["code"])
        return self._templates.get(code)

    def _shot(self, item):
        """(shot, created). A new Shot gets range, status and task template;
        an existing one only gets the range when it has none, and the status
        when one was chosen - editorial cut ranges are never overwritten."""
        sequence = self._sequence(item.sequence_code)
        shot = self.sg.find_one(
            "Shot", [["project", "is", self.project], ["code", "is", item.shot_code]],
            ["code", "sg_sequence", "sg_cut_in"])
        if shot is None:
            data = {"project": self.project, "code": item.shot_code,
                    "sg_sequence": {"type": "Sequence", "id": sequence["id"]}}
            data.update(cut_fields(item.sequence))
            template = self._template(item.task_template or self.default_template)
            if template:
                data["task_template"] = {"type": "TaskTemplate", "id": template["id"]}
            if item.shot_status:
                data[_STATUS_FIELD] = item.shot_status
            return self.sg.create("Shot", data), True

        updates = {}
        if shot.get("sg_cut_in") is None:
            updates.update(cut_fields(item.sequence))
        if item.shot_status:
            updates[_STATUS_FIELD] = item.shot_status
        if updates:
            self.sg.update("Shot", shot["id"], updates)
        return shot, False

    # -- PublishedFiles ----------------------------------------------------------
    def _plates(self, shot):
        return self.sg.find(
            "PublishedFile",
            [["entity", "is", {"type": "Shot", "id": shot["id"]}],
             ["published_file_type.PublishedFileType.code", "is", self.plate_type]],
            ["version_number", "path"])

    def _existing_version(self, shot, pattern):
        """Version of a plate PublishedFile that already points at ``pattern``."""
        wanted = pp.to_printf_pattern(pattern)[0]
        for row in self._plates(shot):
            local = ((row.get("path") or {}).get("local_path") or "").replace("\\", "/")
            if local and pp.to_printf_pattern(local)[0] == wanted:
                return row.get("version_number") or 0
        return None

    def _next_version(self, shot):
        versions = [r.get("version_number") or 0 for r in self._plates(shot)]
        return max(versions) + 1 if versions else 1

    def under_project_storage(self, path):
        path = path.replace("\\", "/")
        return not self.roots or any(path.startswith(root) for root in self.roots)


def describe(item):
    """Dry-run line for a register-in-place run."""
    if not item.ok:
        return "skipped: " + item.message
    what = "match Shot %s" % item.shot_code if item.status == plan.EXISTS \
        else "create Shot %s" % item.shot_code
    if item.status == plan.NEW_SHOT_AND_SEQUENCE:
        what += " + Sequence %s" % item.sequence_code
    what += ", register %d frames in place (no copy)" % item.sequence.count
    if item.shot_status:
        what += ", status %s" % item.shot_status
    return what
