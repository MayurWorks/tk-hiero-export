# MIT License
#
# Copyright (c) 2026 SlateX
#
# Fast ingest: everything an ingest leaves in ShotGrid, without a Hiero
# export. For each plate (an ingest_plan.PlanItem):
#
#   Sequence + Shot     matched or created (batched): cut in/out, head/tail
#                       from the frames and the handles, status, task
#                       template; an existing Shot's cut is never overwritten
#   folders             one create_filesystem_structure call for all Shots
#   plate               copied into the project as the plate template says
#                       (Plates/<Sequence>/<Shot>/<Shot>.####.exr), frames
#                       in parallel, through a staging folder, sizes checked;
#                       or, with no plate template, used where it is
#   publish             "Plate" PublishedFile on the copied (or in place) files
#   Version             linked to the Shot, the plate and the Shot's task,
#                       movie path set, "movie has slate" on
#   review MOV job      a job file next to the MOV; review_dispatch has it
#                       rendered in the background by render_review.py
#                       (Netflix slate as the frame before the plate,
#                       burn-ins on the plate) and uploaded to the Version
#   Cut                 one Cut per Sequence with a CutItem per Shot
#
# ShotGrid, tk and sgtk are passed in: no Hiero and no Qt in here.

import copy
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

try:
    from . import ingest_plan as plan
    from . import plate_publish as pp
    from . import review_job
except ImportError:  # unit tests load the files directly
    import ingest_plan as plan
    import plate_publish as pp
    import review_job

STATUS_FIELD = "sg_status_list"
DESCRIPTION_FIELD = "description"
SHOT_FIELDS = ["code", "sg_sequence", "sg_cut_in", "sg_cut_out", "sg_head_in", "sg_tail_out",
               STATUS_FIELD, "sg_format_width", "sg_format_height", "sg_frame_rate", "sg_cut_order"]
# always on every entity: never filtered out
CORE_FIELDS = ("project", "code", "id", "type", "entity", "name")


def version_from_path(path):
    """Plate version in the file name (``_p003`` / ``_v003``), or None."""
    name = pp._FRAME_TOKEN.sub("", os.path.basename(path.replace("\\", "/")))
    match = pp._VERSION_TOKEN.search(os.path.splitext(name)[0])
    return int(match.group(0)[2:]) if match else None


# -- plates in the project ------------------------------------------------------------
OLD_FOLDER = "_old"           # replaced plates go to <plate folder>/_old/<stamp>/
STAGING_PREFIX = ".sx_incoming_"


def frames_on_disk(pattern):
    """(printf pattern, sorted frame numbers) of the sequence at ``pattern``."""
    printf, padding = pp.to_printf_pattern(pattern)
    if printf is None:
        return pattern, []
    return printf, pp.scan_sequence(printf, padding)[2]


def plate_destination(template, sequence_code, shot_code, fields=None):
    """The printf pattern a plate is copied to (``template`` is the tk plate
    template, e.g. Plates/{Sequence}/{Shot}/{Shot}.{SEQ}.exr), or None."""
    if template is None:
        return None
    values = dict(fields or {})
    values.setdefault("Sequence", sequence_code)
    values.setdefault("Shot", shot_code)
    values["SEQ"] = "FORMAT: %d"
    try:
        return pp.to_printf_pattern(template.apply_fields(values))[0]
    except Exception:
        return None


def _same_place(a, b):
    return os.path.realpath(os.path.dirname(a)) == os.path.realpath(os.path.dirname(b)) \
        and os.path.basename(a) == os.path.basename(b)


def plate_state(source, destination, frames, offset=0):
    """What is at ``destination`` for the plate ``source`` (printf patterns):
    ("source", []) the plate already is there; ("absent", []) nothing there;
    ("same", frames) the same frames (numbers and sizes); ("different",
    frames) another plate, which a copy would mix with."""
    if offset == 0 and _same_place(source, destination):
        return "source", []
    found = frames_on_disk(destination)[1]
    if not found:
        return "absent", []
    if found == [f + offset for f in frames]:
        try:
            if all(os.path.getsize(source % f) == os.path.getsize(destination % (f + offset))
                   for f in frames):
                return "same", found
        except OSError:
            pass
    return "different", found


def move_aside(destination, frames, stamp=None):
    """Move the plate frames at ``destination`` into <its folder>/_old/<stamp>/.
    Returns that folder."""
    stamp = stamp or time.strftime("%Y%m%d_%H%M%S")
    folder = os.path.join(os.path.dirname(destination), OLD_FOLDER, stamp)
    os.makedirs(folder, exist_ok=True)
    for f in frames:
        path = destination % f
        os.rename(path, os.path.join(folder, os.path.basename(path)))
    return folder


def copy_frames(source, destination, frames, offset=0, workers=8, progress=None):
    """Copy ``frames`` of ``source`` to ``destination`` (printf patterns; frame
    f becomes f + offset). Frames go to a staging folder first and only move
    into place once every one copied with the right size, so a failed copy
    never leaves half a plate. Returns the bytes copied; raises on failure."""
    folder = os.path.dirname(destination)
    os.makedirs(folder, exist_ok=True)
    staging = os.path.join(folder, STAGING_PREFIX + "%s_%d" % (time.strftime("%Y%m%d_%H%M%S"), os.getpid()))
    os.makedirs(staging)
    done, lock = [0], threading.Lock()

    def one(frame):
        src = source % frame
        tmp = os.path.join(staging, os.path.basename(destination % (frame + offset)))
        shutil.copyfile(src, tmp)
        size = os.path.getsize(src)
        if os.path.getsize(tmp) != size:
            raise IOError("frame %d: copied %d of %d bytes" % (frame, os.path.getsize(tmp), size))
        with lock:
            done[0] += 1
            count = done[0]
        if progress is not None and (count % 10 == 0 or count == len(frames)):
            progress(count, len(frames))
        return size

    try:
        with ThreadPoolExecutor(max_workers=max(1, int(workers or 1))) as pool:
            total = sum(pool.map(one, frames))
        for frame in frames:
            name = os.path.basename(destination % (frame + offset))
            os.replace(os.path.join(staging, name), os.path.join(folder, name))
        os.rmdir(staging)
        return total
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _size_text(size):
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return ("%d %s" if unit == "bytes" else "%.1f %s") % (size, unit)
        size /= 1024.0


def display_pattern(pattern):
    """STRM_E3_0214.%04d.exr -> STRM_E3_0214.####.exr"""
    printf, padding = pp.to_printf_pattern(pattern)
    return printf.replace("%%0%dd" % padding, "#" * padding) if printf else pattern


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


DEFAULT_PARALLEL_SHOTS = 3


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
        self.plate = None         # the published plate (printf pattern)
        self.copied = None        # (frames, bytes, seconds) when copied
        self.replaced = None      # folder the previous plate was moved to
        self.mov_started = False  # the MOV job was handed to the renderer during the run
        self.timing = {}          # seconds per step (shot, version, copy, publish)

    def fail(self, message):
        self.ok, self.message = False, message
        return self


class FastIngest(object):
    """
    One run. ``config`` keys (all optional except plate_type and mov_template):
      plate_type        PublishedFileType code of the plate ("Plate")
      plate_template    tk template plates are copied to (shot_plate); None
                        leaves them in place
      replace_plates    move a different plate already there to _old/<stamp>
      start_frame       copy the frames renumbered to start here
      copy_workers      frames copied at once (8)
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
        self._sg_main, self._owner = sg, threading.current_thread()
        self._local = threading.local()
        self.tk, self.sgtk = tk, sgtk_module
        self.project = {"type": "Project", "id": project["id"]}
        self.project_name = project.get("name") or ""
        self.config = config
        self.user = user
        self.logger = logger
        self._templates = {}
        self._schema = {}
        self._status = None

    @property
    def sg(self):
        """The ShotGrid connection of the calling thread. A shotgun_api3
        connection must not be shared between threads; tk-core's
        ``tk.shotgun`` gives each thread its own."""
        if threading.current_thread() is self._owner:
            return self._sg_main
        sg = getattr(self._local, "sg", None)
        if sg is None:
            try:
                sg = self.tk.shotgun if hasattr(type(self.tk), "shotgun") else self._sg_main
            except Exception:
                sg = self._sg_main
            self._local.sg = sg = sg or self._sg_main
        return sg

    def parallel_shots(self, count):
        """How many shots are worked on at once (``parallel_shots``, 3)."""
        wanted = int(self.config.get("parallel_shots") or DEFAULT_PARALLEL_SHOTS)
        return max(1, min(wanted, count))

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
    def run(self, items, progress=None, status=None, on_shots=None, mov_sink=None):
        """[Result] in the order of ``items``.

        Order of work, everything that does not depend on something else
        runs at the same time:
          1. Sequences and Shots, in batches (every later step needs them);
             ``on_shots(results)`` is called then (the panel starts the Hiero
             export of the comp scripts at this point).
          2. ``parallel_shots`` shots at once, each: Version, then the review
             MOV job, handed to ``mov_sink(job_path)`` at once so it renders
             from the source frames WHILE the plate is copied; the copy; the
             plate PublishedFile, linked to the Version.
          3. The Cut.
        ``progress(result)`` is called as each shot finishes, ``status(result,
        text)`` while one is worked on. Never raises for one bad plate."""
        self._status = status
        results = [Result(i) for i in items]
        started = time.time()
        try:
            self._shots(results)
        except Exception as exc:
            self._log("exception", "fast ingest: Sequences/Shots step failed")
            for r in results:
                r.shot = None
                r.fail("failed: Shot: %s" % exc)
        if on_shots is not None:
            try:
                on_shots([r for r in results if r.shot is not None])
            except Exception:
                self._log("exception", "fast ingest: on_shots failed")
        live = self._folders([r for r in results if r.shot is not None])
        tasks = self._tasks([r.shot for r in live])
        existing = self._existing_versions(live)
        for entity_type in ("Version", "PublishedFile"):  # fill the schema cache before the threads
            self._known(entity_type)
        workers = self.parallel_shots(len(live))
        self._copy_workers = max(2, -(-int(self.config.get("copy_workers") or 8) // workers))

        def one(r):
            try:
                self._plate_and_version(r, tasks, existing, mov_sink)
            except Exception as exc:
                self._log("exception", "fast ingest failed for %s" % r.item.shot_code)
                r.fail("failed: %s" % exc)
            if progress:
                try:
                    progress(r)
                except Exception:
                    pass

        if workers > 1:
            self._log("info", "fast ingest: %d shot(s), %d at a time" % (len(live), workers))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="sx-ingest") as pool:
                list(pool.map(one, live))
        else:
            for r in live:
                one(r)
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
        fields = self._known_fields("Shot", SHOT_FIELDS + [DESCRIPTION_FIELD] +
                                    ([scope_field] if scope_field else []))
        self.scope_lost = None
        if scope_field and scope_field not in fields:
            # never silent: the sheet's scope would only reach the slate
            self.scope_lost = scope_field
            if any(r.item.scope for r in results):
                self._log("warning", "Scope of Work NOT saved to ShotGrid: Shot has no field %s. "
                          "Run nfa-shotgrid-project-creator/ensure_schema.py (or fix "
                          "review_scope_field), then ingest the sheet again." % scope_field)
            scope_field = None
        # the sheet's Description goes to the Shot's own field, unless that
        # field is where the scope goes (review_scope_field: description)
        desc_field = DESCRIPTION_FIELD if (DESCRIPTION_FIELD in fields and
                                           scope_field != DESCRIPTION_FIELD) else None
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
            first, last, offset = self._range(it)
            if editorial is not None and editorial.cut_in is not None:
                if offset:  # the cut moves with the renumbered frames
                    editorial = copy.copy(editorial)
                    editorial.cut_in += offset
                    editorial.cut_out += offset
                cut = editorial_cut_fields(first, last, editorial)
            else:
                editorial = None
                cut = cut_fields(first, last, item_handles)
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
                if getattr(it, "description", None) and desc_field:
                    data[desc_field] = it.description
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
            description = getattr(it, "description", None)
            if description and desc_field and shot.get(desc_field) != description:
                update[desc_field] = description  # a blank cell never clears it
                shot[desc_field] = description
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

    # -- frame numbers: a copied plate can be renumbered ------------------------------
    def copying(self):
        return self.config.get("plate_template") is not None

    def _range(self, item):
        """(first, last, offset) of the plate as it will be published."""
        start = self.config.get("start_frame")
        offset = start - item.sequence.first if self.copying() and start is not None else 0
        return item.sequence.first + offset, item.sequence.last + offset, offset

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

    def _plate_version(self, shot, pattern, replaced=False):
        """(version number, already registered?) for the plate at ``pattern``.
        A replaced plate gets the next number: its frames are new."""
        wanted = pp.to_printf_pattern(pattern)[0]
        plates = self._plates(shot)
        numbers = [r.get("version_number") or 0 for r in plates]
        if replaced:
            return (max(numbers) + 1 if numbers else 1), False
        for row in plates:
            local = ((row.get("path") or {}).get("local_path") or "").replace("\\", "/")
            if local and pp.to_printf_pattern(local)[0] == wanted:
                return row.get("version_number") or 1, True
        named = version_from_path(pattern)
        if named:
            return named, False
        return (max(numbers) + 1 if numbers else 1), False

    # -- copying the plate into the project ------------------------------------------
    def _destination(self, context, shot, item):
        """The plate's path: the template filled with the Sequence and Shot
        codes (the Plates branch is made by this copy, not by Toolkit's
        folder creation, so the path cache does not know it); the
        context's fields only when the template wants more than that."""
        template = self.config.get("plate_template")
        sequence = (shot.get("sg_sequence") or {}).get("name") or item.sequence_code
        destination = plate_destination(template, sequence, item.shot_code)
        if destination is None:
            try:
                destination = plate_destination(template, sequence, item.shot_code,
                                                context.as_template_fields(template))
            except Exception as exc:
                self._log("warning", "fast ingest: plate template for %s not filled: %s"
                          % (item.shot_code, exc))
        return destination

    def _say(self, r, text):
        r.message = text
        if self._status is not None:
            try:
                self._status(r, text)
            except Exception:
                pass

    def _plan_copy(self, r, context):
        """(source, frames, destination, state, frames already there) for the
        copy, or None (and r failed) when the plate cannot go in. Nothing is
        written."""
        it = r.item
        source, frames = frames_on_disk(it.sequence.pattern)
        if not frames:
            r.fail("failed: no frames on disk for %s" % it.sequence.pattern)
            return None
        destination = self._destination(context, r.shot, it)
        if destination is None:
            r.fail("failed: the plate template cannot be filled for %s" % it.shot_code)
            return None
        state, there = plate_state(source, destination, frames, self._range(it)[2])
        if state == "different" and not self.config.get("replace_plates"):
            r.fail("blocked: another plate is already at %s (%d frames) - tick Replace "
                   "plates to move it to %s/ and copy this one" % (
                       display_pattern(destination), len(there), OLD_FOLDER))
            return None
        return source, frames, destination, state, there

    def _copy_plate(self, r, context, plan_=None):
        """Put the plate where the plate template says. False (and r failed)
        when it cannot be."""
        plan_ = plan_ or self._plan_copy(r, context)
        if plan_ is None:
            return False
        source, frames, destination, state, there = plan_
        it = r.item
        r.plate = destination
        if state in ("source", "same"):
            return True
        if state == "different":
            r.replaced = move_aside(destination, there)
            self._log("info", "fast ingest: previous plate of %s moved to %s" % (
                it.shot_code, r.replaced))
        started = time.time()
        self._say(r, "copying plate: 0/%d frames" % len(frames))
        size = copy_frames(source, destination, frames, self._range(it)[2],
                           getattr(self, "_copy_workers", None) or self.config.get("copy_workers") or 8,
                           lambda n, total: self._say(r, "copying plate: %d/%d frames" % (n, total)))
        r.copied = (len(frames), size, time.time() - started)
        self._log("info", "fast ingest: %s copied to %s (%d frames, %s, %.0fs)" % (
            it.shot_code, destination, len(frames), _size_text(size), r.copied[2]))
        return True

    def _note_replaced(self, shot, pattern, number, folder):
        """The previous plate's PublishedFile says where its frames went."""
        for row in self._plates(shot):
            local = ((row.get("path") or {}).get("local_path") or "").replace("\\", "/")
            if row.get("version_number") != number and local and \
                    pp.to_printf_pattern(local)[0] == pattern:
                try:
                    self.sg.update("PublishedFile", row["id"], {
                        "description": "Replaced %s; its frames were moved to %s" % (
                            time.strftime("%Y-%m-%d"), folder)})
                except Exception as exc:
                    self._log("warning", "PublishedFile %s not annotated: %s" % (row["id"], exc))

    def _plate_and_version(self, r, tasks, existing, mov_sink=None):
        it, shot = r.item, r.shot
        clock = time.time()
        context = self.tk.context_from_entity("Shot", shot["id"])
        first, last, offset = self._range(it)

        # 1. where the plate goes; a blocked plate stops here, before any write
        copy_plan = None
        if self.copying():
            copy_plan = self._plan_copy(r, context)
            if copy_plan is None:
                return r
            source, _frames, pattern, state, _there = copy_plan
            source = pp.to_printf_pattern(source)[0] or source
            replacing = state == "different"
        else:
            pattern = source = pp.to_printf_pattern(it.sequence.pattern)[0] or it.sequence.pattern
            replacing = False
        r.plate = pattern
        number, _ = self._plate_version(shot, pattern, replaced=replacing)
        publish = None
        if not self.copying():
            # nothing to copy: register the plate first, so no Version is ever
            # made for a plate that cannot be registered
            publish = self._publish(r, context, pattern, number)
            if publish is None:
                return r

        # 2. the Version (the plate PublishedFile is linked once it exists)
        mov = self._mov_path(context, shot, it, number)
        code = os.path.splitext(os.path.basename(mov))[0]
        frames_data = {
            "sg_path_to_frames": pattern,
            "sg_first_frame": first,
            "sg_last_frame": last,
            "frame_count": last - first + 1,
            "frame_range": "%d-%d" % (first, last),
        }
        version = existing.get((shot["id"], code))
        if version is not None and replacing:
            # same Version, new plate: new frames, new MOV
            try:
                self.sg.update("Version", version["id"], self._only_known("Version", frames_data))
            except Exception as exc:
                self._log("warning", "Version %s not updated for the new plate: %s" % (code, exc))
            version = dict(version, sg_uploaded_movie=None)
        if version is None:
            data = {
                "project": self.project,
                "code": code,
                "entity": {"type": "Shot", "id": shot["id"]},
                "description": "Plate ingest" + ("" if self.copying() else " (in place)"),
                "sg_path_to_movie": mov,
                "sg_movie_has_slate": True,
            }
            task = tasks.get(shot["id"])
            if task:
                data["sg_task"] = {"type": "Task", "id": task["id"]}
            if self.user:
                data["user"] = self.user
            data.update(frames_data)
            version = self.sg.create("Version", self._only_known("Version", data))
        r.version = version
        r.timing["version"] = round(time.time() - clock, 1)

        # 3. the MOV, rendering from the source frames while the plate is
        # copied (the same frames; not when the copy renumbers them)
        needs_mov = not version.get("sg_uploaded_movie")
        if needs_mov and (offset == 0 or not self.copying()):
            self._write_mov_job(r, version, code, mov, source, first, last, mov_sink,
                                project_plate=pattern if source != pattern else None)

        # 4. the plate copy
        if self.copying():
            clock = time.time()
            try:
                copied = self._copy_plate(r, context, copy_plan)
            except Exception as exc:
                self._log("exception", "fast ingest: copy of %s failed" % it.shot_code)
                r.fail("failed: %s" % exc)
                copied = False
            if not copied:
                if r.job:
                    r.message += " (Version %s and its MOV were made from the source frames; " \
                                 "run the ingest again to copy the plate)" % code
                return r
            r.timing["copy"] = round(time.time() - clock, 1)

        # 5. the plate PublishedFile, linked both ways to the Version
        clock = time.time()
        if publish is None:
            publish = self._publish(r, context, pattern, number)
            if publish is None:
                return r
        try:
            self.sg.update("Version", version["id"], self._only_known("Version", {
                "published_files": [{"type": "PublishedFile", "id": publish["id"]}]}))
            self.sg.update("PublishedFile", publish["id"],
                           {"version": {"type": "Version", "id": version["id"]}})
        except Exception as exc:
            self._log("warning", "plate %s not linked to its Version: %s" % (pattern, exc))
        r.timing["publish"] = round(time.time() - clock, 1)

        # 6. a renumbered copy: the MOV is made from the copy, now it exists
        if needs_mov and not r.job:
            self._write_mov_job(r, version, code, mov, pattern, first, last, mov_sink)

        made = "created" if r.created else "matched"
        if r.cut_change:
            made += " (re-cut %d-%d -> %d-%d)" % r.cut_change
        plate = self._plate_text(r)
        lost = ""
        if it.scope and getattr(self, "scope_lost", None):
            lost = " - Scope of Work NOT saved (Shot has no field %s)" % self.scope_lost
        if not needs_mov:
            r.ok, r.message = True, "%s Shot, %s, Version %s has its MOV%s" % (made, plate, code, lost)
            return r
        r.ok, r.message = True, "%s Shot, %s, Version %s%s" % (made, plate, code, lost)
        return r

    def _publish(self, r, context, pattern, number):
        """The plate PublishedFile, or None (and r failed)."""
        publish = pp.register_plate_publish(
            self.sgtk, self.tk, self.sg, context, pattern, number,
            self.config["plate_type"], logger=self.logger)
        if not publish:
            r.fail("failed: plate not registered - missing, empty or no frames (see log)")
            return None
        if r.replaced:
            self._note_replaced(r.shot, pp.to_printf_pattern(pattern)[0], number, r.replaced)
        return publish

    def _write_mov_job(self, r, version, code, mov, plate, first, last, mov_sink, project_plate=None):
        """Write the review MOV job of ``r`` and hand it to ``mov_sink``.
        ``project_plate``: the plate's project path, read by the render if
        ``plate`` (the source) is gone by the time it starts."""
        it, shot = r.item, r.shot
        review = self.config.get("review") or {}
        header = it.header or {}
        scope_field = self.config.get("scope_field")
        sequence = shot.get("sg_sequence") or {}
        formats = [f for f in (review.get("formats") or ["HD"])]
        slate = dict(it.slate or {})
        # the item's scope is the latest word (an artist may have edited the
        # panel's Scope cell after loading the sheet)
        slate.pop("SCOPE", None)
        if it.scope:
            slate["SCOPE"] = it.scope
        if not slate.get("SHOT_DESCRIPTION") and shot.get(DESCRIPTION_FIELD) and \
                scope_field != DESCRIPTION_FIELD:
            slate["SHOT_DESCRIPTION"] = shot[DESCRIPTION_FIELD]  # production's text from ShotGrid
        job = review_job.make_job(
            extra=slate,
            version_id=version["id"], shot_id=shot["id"], shot=it.shot_code,
            version_code=code, plate=plate, first=first, last=last,
            cut_in=r.cut[0] if r.cut[0] is not None else first,
            cut_out=r.cut[1] if r.cut[1] is not None else last,
            mov=mov, mov_4k=mov_4k_path(mov) if "4K" in formats else None,
            formats=formats, codec=review.get("codec"), upload_proxy=review.get("upload_proxy"),
            vendor=review.get("vendor"), vendor_logo=review.get("vendor_logo"),
            media_color=review.get("media_color"), slate_nk=review.get("slate_nk"),
            show=review.get("show") or self.project_name,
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
        if project_plate:
            job["plate_project"] = project_plate
        r.job = review_job.write_job(job)
        if mov_sink is not None:
            try:
                r.mov_started = bool(mov_sink(r.job))
            except Exception as exc:
                self._log("warning", "MOV of %s not handed to the renderer: %s" % (it.shot_code, exc))
        return r.job

    def _plate_text(self, r):
        name = display_pattern(r.plate)
        if not self.copying():
            return "plate in place (%s)" % name
        if r.copied:
            frames, size, seconds = r.copied
            text = "plate copied to %s (%d frames, %s, %.0fs)" % (
                name, frames, _size_text(size), seconds)
            if r.replaced:
                text += ", previous plate moved to %s" % r.replaced
            return text
        return "plate already in the project (%s)" % name

    def _mov_path(self, context, shot, item, number):
        """The review MOV path: the MOV template, or - when the template cannot
        be filled (a project code missing...) - the same layout under the
        project's Plates folder."""
        template = self.config.get("mov_template")
        if template is not None:
            sequence = (shot.get("sg_sequence") or {}).get("name") or item.sequence_code
            names = {"Sequence": sequence, "Shot": item.shot_code, "version": number}
            try:
                return template.apply_fields(names)
            except Exception:
                pass
            try:
                fields = context.as_template_fields(template)
                fields.update((k, v) for k, v in names.items() if k not in fields)
                return template.apply_fields(fields)
            except Exception as exc:
                self._log("warning", "fast ingest: MOV template not usable for %s (%s); "
                          "using the default layout" % (item.shot_code, exc))
        root = getattr(self.tk, "project_path", None) or os.path.dirname(
            os.path.dirname(item.sequence.pattern))
        sequence = (shot.get("sg_sequence") or {}).get("name") or item.sequence_code
        return os.path.join(root, "Projects", "Plates", sequence, item.shot_code,
                            "mov", "HD", "%s.mov" % item.shot_code)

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


def mov_4k_path(mov):
    """The 4K MOV next to the HD one: mov/HD/X.mov -> mov/4K/X.mov."""
    folder, name = os.path.split(mov)
    if os.path.basename(folder) == "HD":
        return os.path.join(os.path.dirname(folder), "4K", name)
    stem, ext = os.path.splitext(mov)
    return stem + "_4K" + ext


def plate_plan(item, template, options):
    """What a copy would do with ``item``'s plate: (text, blocked?)."""
    if template is None or getattr(options, "in_place", False):
        return "plate in place (%d frames)" % item.sequence.count, False
    destination = plate_destination(template, item.sequence_code, item.shot_code)
    if destination is None:
        return "plate copied (the plate template could not be filled here)", False
    source, frames = frames_on_disk(item.sequence.pattern)
    start = getattr(options, "start_frame", None)
    offset = start - item.sequence.first if start is not None else 0
    state, there = plate_state(source, destination, frames, offset)
    name = display_pattern(destination)
    if state == "source":
        return "plate already at %s" % name, False
    if state == "same":
        return "plate already copied to %s" % name, False
    renumber = (", renumbered from %d" % item.sequence.first) if offset else ""
    if state == "different":
        if getattr(options, "replace_plates", False):
            return "plate copied to %s%s, previous plate (%d frames) moved to %s/" % (
                name, renumber, len(there), OLD_FOLDER), False
        return "another plate is already at %s (%d frames): tick Replace plates" % (
            name, len(there)), True
    return "plate copied to %s (%d frames%s)" % (name, len(frames), renumber), False


def describe(item, options, where, plate_template=None):
    """Dry-run line for a fast ingest."""
    if not item.ok:
        return "skipped: " + item.message
    what = "match Shot %s" % item.shot_code if item.status == plan.EXISTS \
        else "create Shot %s" % item.shot_code
    if item.status == plan.NEW_SHOT_AND_SEQUENCE:
        what += " + Sequence %s" % item.sequence_code
    what += ", %s, Version, MOV with slate on %s" % (
        plate_plan(item, plate_template, options)[0], where)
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
