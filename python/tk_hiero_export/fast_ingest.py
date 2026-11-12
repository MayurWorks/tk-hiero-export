# MIT License
#
# Copyright (c) 2026 SlateX
#
# Fast ingest: everything an ingest leaves in ShotGrid, in seconds per plate,
# with no Hiero export and no copying. For each plate (an ingest_plan.PlanItem
# whose EXRs already sit where they will stay):
#
#   Sequence + Shot     matched or created (batched): cut in/out, head/tail
#                       from the frames on disk and the handles, status, task
#                       template; an existing Shot's cut is never overwritten
#   folders             one create_filesystem_structure call for all Shots
#   plate               "Plate" PublishedFile pointing at the files in place
#   Version             linked to the Shot, the plate and the Shot's task,
#                       movie path set, "movie has slate" on
#   review MOV job      a job file next to the MOV; review_dispatch has it
#                       rendered in the background by render_review.py
#                       (Netflix-style slate as frame 1, plate in HD with
#                       burn-ins) and uploaded to the Version
#   Cut                 one Cut per Sequence with a CutItem per Shot
#
# ShotGrid, tk and sgtk are passed in: no Hiero and no Qt in here.

import os
import time

try:
    from . import ingest_plan as plan
    from . import plate_publish as pp
    from . import review_job
except ImportError:  # unit tests load the files directly
    import ingest_plan as plan
    import plate_publish as pp
    import review_job

STATUS_FIELD = "sg_status_list"
SHOT_FIELDS = ["code", "sg_sequence", "sg_cut_in", "sg_cut_out", "sg_head_in", "sg_tail_out",
               STATUS_FIELD, "sg_format_width", "sg_format_height", "sg_frame_rate", "sg_cut_order"]
# always on every entity: never filtered out
CORE_FIELDS = ("project", "code", "id", "type", "entity", "name")


def version_from_path(path):
    """Plate version in the file name (``_p003`` / ``_v003``), or None."""
    name = pp._FRAME_TOKEN.sub("", os.path.basename(path.replace("\\", "/")))
    match = pp._VERSION_TOKEN.search(os.path.splitext(name)[0])
    return int(match.group(0)[2:]) if match else None


def cut_fields(first, last, handles=0):
    """Shot range fields for plate frames ``first``-``last``. The handles are
    inside the plate: the cut starts ``handles`` frames after its first frame
    (no handles when the plate is too short for them)."""
    handles = handles or 0
    if last - first + 1 <= 2 * handles:
        handles = 0
    cut_in, cut_out = first + handles, last - handles
    return {
        "sg_head_in": first,
        "sg_cut_in": cut_in,
        "sg_cut_out": cut_out,
        "sg_tail_out": last,
        "sg_cut_duration": cut_out - cut_in + 1,
        "sg_working_duration": last - first + 1,
    }


def editorial_cut_fields(first, last, info):
    """Shot range fields from an editorial cut (cutlist.CutInfo) on plate
    frames ``first``-``last``."""
    cut_in, cut_out = info.cut_in, info.cut_out
    out = {
        "sg_head_in": min(first, cut_in),
        "sg_cut_in": cut_in,
        "sg_cut_out": cut_out,
        "sg_tail_out": max(last, cut_out),
        "sg_cut_duration": cut_out - cut_in + 1,
        "sg_working_duration": max(last, cut_out) - min(first, cut_in) + 1,
    }
    if info.order is not None:
        out["sg_cut_order"] = info.order
    return out


class Result(object):
    def __init__(self, item):
        self.item = item
        self.ok = False
        self.message = ""
        self.job = None           # job file path
        self.shot = None
        self.created = False
        self.version = None
        self.cut = None           # (cut_in, cut_out)
        self.cut_change = None    # (old_in, old_out, new_in, new_out) when re-cut
        self.cut_name = None      # the ShotGrid Cut this plate went into

    def fail(self, message):
        self.ok, self.message = False, message
        return self


class FastIngest(object):
    """
    One run. ``config`` keys (all optional except plate_type and mov_template):
      plate_type        PublishedFileType code of the plate ("Plate")
      mov_template      tk template of the review MOV (hiero_plate_path)
      default_template  TaskTemplate code for new Shots
      task_filter       extra ShotGrid filters picking the Version's Task
      handles           frames of handle inside each plate
      create_cut        make a Cut per Sequence (default True)
      cut_type          Cut.sg_cut_type value
      scope_field       Shot field shown as "scope of work" on the slate
      submitting_for    slate text
      artist            slate text (the person ingesting)
      review            dict: template_nk, ocio_config, read_colorspace,
                        write_colorspace, fps, burnins
      core              tk-core python folder, for the MOV upload
    """

    def __init__(self, sg, tk, sgtk_module, project, config, user=None, logger=None):
        self.sg, self.tk, self.sgtk = sg, tk, sgtk_module
        self.project = {"type": "Project", "id": project["id"]}
        self.project_name = project.get("name") or ""
        self.config = config
        self.user = user
        self.logger = logger
        self._templates = {}
        self._schema = {}

    # -- fields the site has ------------------------------------------------------------
    def _known(self, entity_type):
        """Field names of ``entity_type`` on this site, or None when unknown."""
        if entity_type not in self._schema:
            try:
                self._schema[entity_type] = set(self.sg.schema_field_read(entity_type))
            except Exception as exc:
                self._log("warning", "fast ingest: %s fields not read (%s); sending all"
                          % (entity_type, exc))
                self._schema[entity_type] = None
        return self._schema[entity_type]

    def _only_known(self, entity_type, data):
        """``data`` without the fields this site lacks (one unknown field would
        fail the whole create)."""
        known = self._known(entity_type)
        if known is None:
            return data
        dropped = [k for k in data if k not in known and k not in CORE_FIELDS]
        if dropped:
            self._log("info", "fast ingest: %s has no %s on this site; skipped"
                      % (entity_type, ", ".join(sorted(dropped))))
        return dict((k, v) for k, v in data.items() if k not in dropped)

    def _known_fields(self, entity_type, fields):
        known = self._known(entity_type)
        return list(fields) if known is None else [
            f for f in fields if f in known or f in CORE_FIELDS]

    def _log(self, level, message):
        if self.logger is not None:
            getattr(self.logger, level)(message)

    # -- the run ------------------------------------------------------------------
    def run(self, items, progress=None):
        """[Result] in the order of ``items``. ``progress(result)`` is called as
        each plate finishes. Never raises for one bad plate."""
        results = [Result(i) for i in items]
        started = time.time()
        try:
            self._shots(results)
        except Exception as exc:
            self._log("exception", "fast ingest: Sequences/Shots step failed")
            for r in results:
                r.shot = None
                r.fail("failed: Shot: %s" % exc)
        live = self._folders([r for r in results if r.shot is not None])
        tasks = self._tasks([r.shot for r in live])
        existing = self._existing_versions(live)
        for r in live:
            try:
                self._plate_and_version(r, tasks, existing)
            except Exception as exc:
                self._log("exception", "fast ingest failed for %s" % r.item.shot_code)
                r.fail("failed: %s" % exc)
            if progress:
                progress(r)
        if self.config.get("create_cut", True):
            self._cuts([r for r in results if r.ok])
        self._log("info", "fast ingest: %d of %d plate(s) in %.1fs" % (
            sum(1 for r in results if r.ok), len(results), time.time() - started))
        return results

    # -- Sequences and Shots (batched) -----------------------------------------------
    def _sequences(self, codes):
        found = self.sg.find("Sequence", [["project", "is", self.project],
                                          ["code", "in", sorted(codes)]], ["code"])
        by_code = dict((s["code"], s) for s in found)
        missing = sorted(set(codes) - set(by_code))
        if missing:
            created = self.sg.batch([
                {"request_type": "create", "entity_type": "Sequence",
                 "data": {"project": self.project, "code": c}} for c in missing])
            by_code.update((s["code"], s) for s in created)
        return by_code

    def _template(self, code):
        if code and code not in self._templates:
            self._templates[code] = self.sg.find_one(
                "TaskTemplate", [["code", "is", code]], ["code"])
        return self._templates.get(code)

    def _shots(self, results):
        handles = self.config.get("handles") or 0
        scope_field = self.config.get("scope_field")
        fields = self._known_fields("Shot", SHOT_FIELDS + ([scope_field] if scope_field else []))
        if scope_field and scope_field not in fields:
            scope_field = None
        sequences = self._sequences(set(r.item.sequence_code for r in results))
        codes = sorted(set(r.item.shot_code for r in results))
        found = self.sg.find("Shot", [["project", "is", self.project],
                                      ["code", "in", codes]], fields)
        shots = dict((s["code"], s) for s in found)

        creates, updates, owners = [], [], []
        for r in results:
            it = r.item
            item_handles = handles if it.handles is None else it.handles
            editorial = getattr(it, "cut", None)
            if editorial is not None and editorial.cut_in is not None:
                cut = editorial_cut_fields(it.sequence.first, it.sequence.last, editorial)
            else:
                editorial = None
                cut = cut_fields(it.sequence.first, it.sequence.last, item_handles)
            shot = shots.get(it.shot_code)
            if shot is None:
                data = {"project": self.project, "code": it.shot_code,
                        "sg_sequence": {"type": "Sequence",
                                        "id": sequences[it.sequence_code]["id"]}}
                data.update(cut)
                template = self._template(it.task_template or self.config.get("default_template"))
                if template:
                    data["task_template"] = {"type": "TaskTemplate", "id": template["id"]}
                if it.shot_status:
                    data[STATUS_FIELD] = it.shot_status
                if it.scope and scope_field:
                    data[scope_field] = it.scope
                data.update(self._format_fields(it))
                data = self._only_known("Shot", data)
                shots[it.shot_code] = dict(data, id=None, _pending=True)
                creates.append({"request_type": "create", "entity_type": "Shot",
                                "data": data, "return_fields": fields})
                owners.append(r)
                r.created = True
                r.cut = (cut["sg_cut_in"], cut["sg_cut_out"])
                continue
            if shot.get("_pending"):  # same new Shot twice in one run
                r.cut = (shot.get("sg_cut_in"), shot.get("sg_cut_out"))
                continue
            update = {}
            old = (shot.get("sg_cut_in"), shot.get("sg_cut_out"))
            if old[0] is None:
                update.update(cut)
                shot.update(cut)
            elif editorial is not None and old != (cut["sg_cut_in"], cut["sg_cut_out"]):
                # the editor's cut is the latest word on the range: re-cut
                r.cut_change = old + (cut["sg_cut_in"], cut["sg_cut_out"])
                update.update(cut)
                shot.update(cut)
            elif editorial is not None and editorial.order is not None and \
                    shot.get("sg_cut_order") != editorial.order:
                update["sg_cut_order"] = editorial.order
            if it.shot_status:
                update[STATUS_FIELD] = it.shot_status
            if it.scope and scope_field and shot.get(scope_field) != it.scope:
                update[scope_field] = it.scope  # the sheet is the latest word
                shot[scope_field] = it.scope
            for key, value in self._format_fields(it).items():
                if not shot.get(key):
                    update[key] = value
            update = self._only_known("Shot", update)
            if update and not shot.get("_queued"):
                shot["_queued"] = True
                updates.append({"request_type": "update", "entity_type": "Shot",
                                "entity_id": shot["id"], "data": update})
            r.shot = shot
            r.cut = (shot.get("sg_cut_in"), shot.get("sg_cut_out"))

        if creates:
            for r, made in zip(owners, self.sg.batch(creates)):
                shots[r.item.shot_code] = made
        if updates:
            self.sg.batch(updates)
        for r in results:
            if r.shot is None or r.shot.get("_pending"):
                r.shot = shots[r.item.shot_code]

    @staticmethod
    def _format_fields(item):
        """Plate size and rate for the Shot (read by Nuke's project settings)."""
        header = item.header or {}
        out = {}
        if header.get("width") and header.get("height"):
            out["sg_format_width"] = int(header["width"])
            out["sg_format_height"] = int(header["height"])
        if header.get("fps"):
            out["sg_frame_rate"] = float(header["fps"])
        return out

    # -- folders (one call) ---------------------------------------------------------
    def _folders(self, live):
        ids = sorted(set(r.shot["id"] for r in live))
        if not ids:
            return live
        try:
            self.tk.create_filesystem_structure("Shot", ids)
            return live
        except Exception as exc:
            self._log("warning", "fast ingest: folders in one go failed (%s), "
                                 "retrying shot by shot" % exc)
        ok = []
        for r in live:
            try:
                self.tk.create_filesystem_structure("Shot", r.shot["id"])
                ok.append(r)
            except Exception as exc:
                r.fail("failed: folders: %s" % str(exc).splitlines()[0])
        return ok

    # -- Version tasks and existing Versions (one query each) --------------------------
    def _tasks(self, shots):
        if not shots:
            return {}
        filters = list(self.config.get("task_filter") or [])
        filters.append(["entity", "in", [{"type": "Shot", "id": s["id"]} for s in shots]])
        by_shot = {}
        for task in self.sg.find("Task", filters, ["entity", "content"]):
            by_shot.setdefault((task.get("entity") or {}).get("id"), []).append(task)
        # like the Hiero export: a Task only when exactly one matches
        return dict((k, v[0]) for k, v in by_shot.items() if len(v) == 1)

    def _existing_versions(self, live):
        if not live:
            return {}
        rows = self.sg.find(
            "Version",
            [["project", "is", self.project],
             ["entity", "in", [{"type": "Shot", "id": r.shot["id"]} for r in live]]],
            ["code", "entity", "sg_uploaded_movie"])
        return dict(((v["entity"]["id"], v["code"]), v) for v in rows if v.get("entity"))

    # -- per plate ----------------------------------------------------------------------
    def _plates(self, shot):
        return self.sg.find(
            "PublishedFile",
            [["entity", "is", {"type": "Shot", "id": shot["id"]}],
             ["published_file_type.PublishedFileType.code", "is", self.config["plate_type"]]],
            ["version_number", "path"])

    def _plate_version(self, shot, pattern):
        """(version number, already registered?) for the plate at ``pattern``."""
        wanted = pp.to_printf_pattern(pattern)[0]
        plates = self._plates(shot)
        for row in plates:
            local = ((row.get("path") or {}).get("local_path") or "").replace("\\", "/")
            if local and pp.to_printf_pattern(local)[0] == wanted:
                return row.get("version_number") or 1, True
        named = version_from_path(pattern)
        if named:
            return named, False
        numbers = [r.get("version_number") or 0 for r in plates]
        return (max(numbers) + 1 if numbers else 1), False

    def _plate_and_version(self, r, tasks, existing):
        it, shot = r.item, r.shot
        pattern = it.sequence.pattern
        number, _ = self._plate_version(shot, pattern)
        context = self.tk.context_from_entity("Shot", shot["id"])
        publish = pp.register_plate_publish(
            self.sgtk, self.tk, self.sg, context, pattern, number,
            self.config["plate_type"], logger=self.logger)
        if not publish:
            return r.fail("failed: plate not registered - missing, empty or no frames (see log)")

        mov = self._mov_path(context, shot, it, number)
        code = os.path.splitext(os.path.basename(mov))[0]
        first, last = it.sequence.first, it.sequence.last

        version = existing.get((shot["id"], code))
        if version is None:
            data = {
                "project": self.project,
                "code": code,
                "entity": {"type": "Shot", "id": shot["id"]},
                "description": "Plate ingest (in place)",
                "sg_path_to_frames": pattern,
                "sg_path_to_movie": mov,
                "sg_first_frame": first,
                "sg_last_frame": last,
                "frame_count": last - first + 1,
                "frame_range": "%d-%d" % (first, last),
                "sg_movie_has_slate": True,
                "published_files": [{"type": "PublishedFile", "id": publish["id"]}],
            }
            task = tasks.get(shot["id"])
            if task:
                data["sg_task"] = {"type": "Task", "id": task["id"]}
            if self.user:
                data["user"] = self.user
            version = self.sg.create("Version", self._only_known("Version", data))
            try:
                self.sg.update("PublishedFile", publish["id"],
                               {"version": {"type": "Version", "id": version["id"]}})
            except Exception as exc:
                self._log("warning", "plate %s not linked to its Version: %s" % (pattern, exc))
        r.version = version

        made = "created" if r.created else "matched"
        if r.cut_change:
            made += " (re-cut %d-%d -> %d-%d)" % r.cut_change
        if version.get("sg_uploaded_movie"):
            r.ok, r.message = True, "%s Shot, plate p%03d in place, Version has its MOV" % (
                made, number)
            return r

        review = self.config.get("review") or {}
        header = it.header or {}
        scope_field = self.config.get("scope_field")
        sequence = shot.get("sg_sequence") or {}
        job = review_job.make_job(
            extra=it.slate,
            version_id=version["id"], shot_id=shot["id"], shot=it.shot_code,
            version_code=code, plate=pattern, first=first, last=last,
            cut_in=r.cut[0] if r.cut[0] is not None else first,
            cut_out=r.cut[1] if r.cut[1] is not None else last,
            mov=mov,
            project=self.project_name, sequence=sequence.get("name") or it.sequence_code,
            scope=it.scope or (shot.get(scope_field) if scope_field else None),
            submitting_for=self.config.get("submitting_for"),
            artist=self.config.get("artist"),
            handles=(self.config.get("handles") or 0) if it.handles is None else it.handles,
            width=header.get("width"), height=header.get("height"),
            pixel_aspect=header.get("pixel_aspect") or 1.0,
            fps=review.get("fps") or header.get("fps") or 24,
            ocio_config=review.get("ocio_config"),
            read_colorspace=review.get("read_colorspace"),
            write_colorspace=review.get("write_colorspace"),
            status=it.shot_status,
            template_nk=review.get("template_nk") or None,
            burnins=review.get("burnins", True),
            core=self.config.get("core"),
        )
        r.job = review_job.write_job(job)
        r.ok, r.message = True, "%s Shot, plate p%03d in place, Version %s" % (
            made, number, code)
        return r

    def _mov_path(self, context, shot, item, number):
        """The review MOV path: the MOV template, or - when the template cannot
        be filled (a project code missing...) - the same layout under the
        project's Plates folder."""
        template = self.config.get("mov_template")
        if template is not None:
            try:
                fields = context.as_template_fields(template)
                fields["version"] = number
                return template.apply_fields(fields)
            except Exception as exc:
                self._log("warning", "fast ingest: MOV template not usable for %s (%s); "
                          "using the default layout" % (item.shot_code, exc))
        root = getattr(self.tk, "project_path", None) or os.path.dirname(
            os.path.dirname(item.sequence.pattern))
        sequence = (shot.get("sg_sequence") or {}).get("name") or item.sequence_code
        return os.path.join(root, "Projects", "Plates", sequence, item.shot_code,
                            "p%03d" % number, "ref",
                            "%s_reference_p%03d.mov" % (item.shot_code, number))

    # -- Cuts (best effort) -----------------------------------------------------------------
    def _cuts(self, done):
        """One Cut per Sequence. With an editorial cut list the CutItems keep
        its order, record frames and timecodes, and the Cut is a new revision
        named after the list; without one, sheet order and back-to-back."""
        by_sequence = {}
        for r in done:
            seq = r.shot.get("sg_sequence") or {}
            if seq.get("id") and r.cut and r.cut[0] is not None:
                by_sequence.setdefault(seq["id"], (seq, []))[1].append(r)
        stamp = time.strftime("%Y-%m-%d %H:%M")
        for seq_id, (seq, rows) in by_sequence.items():
            try:
                editorial = [r for r in rows if getattr(r.item, "cut", None) is not None
                             and r.item.cut.rec_in is not None]
                if editorial:
                    rows = sorted(editorial, key=lambda r: r.item.cut.order or 0) + \
                        [r for r in rows if r not in editorial]
                source = editorial[0].item.cut.source if editorial else None
                previous = self.sg.find("Cut", [["entity", "is", {"type": "Sequence", "id": seq_id}]],
                                        ["revision_number"])
                revision = max([c.get("revision_number") or 0 for c in previous] + [len(previous)]) + 1
                cut_data = {"project": self.project,
                            "code": "%s %s %s" % (seq.get("name") or seq_id,
                                                  source or "ingest", stamp),
                            "entity": {"type": "Sequence", "id": seq_id},
                            "revision_number": revision,
                            "description": "from %s" % source if source else "SlateX fast ingest"}
                if editorial:
                    cut_data["timecode_start_text"] = editorial[0].item.cut.rec_in_tc
                    cut_data["timecode_end_text"] = editorial[-1].item.cut.rec_out_tc
                    cut_data["fps"] = float(self.config.get("fps") or 24)
                if self.config.get("cut_type"):
                    cut_data["sg_cut_type"] = self.config["cut_type"]
                cut = self.sg.create("Cut", self._only_known("Cut", cut_data))
                requests, edit_in = [], 1
                for order, r in enumerate(rows, 1):
                    cut_in, cut_out = r.cut
                    length = cut_out - cut_in + 1
                    info = getattr(r.item, "cut", None)
                    data = {"project": self.project, "cut": {"type": "Cut", "id": cut["id"]},
                            "code": r.item.shot_code,
                            "shot": {"type": "Shot", "id": r.shot["id"]},
                            "cut_order": order, "cut_item_in": cut_in, "cut_item_out": cut_out,
                            "cut_item_duration": length,
                            "edit_in": edit_in, "edit_out": edit_in + length - 1}
                    if info is not None and info.rec_in is not None:
                        data.update(cut_order=info.order or order, edit_in=info.rec_in,
                                    edit_out=info.rec_out,
                                    timecode_cut_item_in_text=info.src_in_tc,
                                    timecode_cut_item_out_text=info.src_out_tc,
                                    timecode_edit_in_text=info.rec_in_tc,
                                    timecode_edit_out_text=info.rec_out_tc)
                    if r.version:
                        data["version"] = {"type": "Version", "id": r.version["id"]}
                    requests.append({"request_type": "create", "entity_type": "CutItem",
                                     "data": self._only_known("CutItem", dict(
                                         (k, v) for k, v in data.items() if v is not None))})
                    edit_in = max(edit_in, data["edit_out"]) + 1
                self.sg.batch(requests)
                for r in rows:
                    r.cut_name = cut_data["code"]
            except Exception as exc:
                self._log("warning", "fast ingest: Cut for %s not made: %s" % (
                    seq.get("name") or seq_id, exc))


def describe(item, options, where):
    """Dry-run line for a fast ingest."""
    if not item.ok:
        return "skipped: " + item.message
    what = "match Shot %s" % item.shot_code if item.status == plan.EXISTS \
        else "create Shot %s" % item.shot_code
    if item.status == plan.NEW_SHOT_AND_SEQUENCE:
        what += " + Sequence %s" % item.sequence_code
    what += ", plate in place (%d frames), Version, MOV with slate on %s" % (
        item.sequence.count, where)
    if item.shot_status:
        what += ", status %s" % item.shot_status
    handles = options.handles if item.handles is None else item.handles
    if handles:
        what += ", handles %d" % handles
    cut = getattr(item, "cut", None)
    if cut is not None and cut.cut_in is not None:
        what += ", cut %d-%d%s (%s)" % (cut.cut_in, cut.cut_out,
                                        " #%s" % cut.order if cut.order is not None else "",
                                        cut.method or cut.source)
    if item.scope:
        what += ", scope: %s" % (item.scope if len(item.scope) <= 40 else item.scope[:37] + "...")
    return what
