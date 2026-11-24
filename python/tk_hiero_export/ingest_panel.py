# MIT License
#
# Copyright (c) 2026 SlateX
#
# "SlateX: Ingest EXR Plates" - the whole ingest in one Hiero panel. Pick EXR
# sequences (file browser, folder dialog or drag & drop); each is matched to a
# ShotGrid Shot and Sequence. Per row (or in bulk) set the Shot status and task
# template, pick run-wide adjustments, then one Ingest builds the timelines,
# tags the clips and runs the export preset - no viewer, no export dialog.
# This file is UI only: scanning, matching, tagging and running live in
# ingest_scan / ingest_plan / ingest_options / ingest_timeline / ingest.

import os
import threading
import time

from sgtk.platform.qt import QtCore, QtGui

try:
    from . import ingest, ingest_options, ingest_plan, ingest_scan, ingest_timeline
    from . import fast_ingest, review_dispatch, review_job
    from . import cutlist, ingest_report, ingest_service, rerender
except ImportError:  # pragma: no cover - tests load the modules flat
    import ingest, ingest_options, ingest_plan, ingest_scan, ingest_timeline
    import fast_ingest, review_dispatch, review_job
    import cutlist, ingest_report, ingest_service, rerender

COLUMNS = ["Use", "Sequence", "Shot", "Frames", "Size", "Match", "Status", "Task template",
           "Scope of work", "QC", "Cut", "Notes / result"]
(C_USE, C_SEQ, C_SHOT, C_FRAMES, C_SIZE, C_MATCH, C_STATUS, C_TEMPLATE, C_SCOPE, C_QC, C_CUT,
 C_NOTES) = range(12)
ITEM_ROLE = QtCore.Qt.UserRole + 1
KEEP = "(keep)"
DEFAULT = "(app default)"
PRESET = "(preset)"
POLL_MS = 1000
POLL_TIMEOUT_S = 15 * 60
MOV_WATCH_S = 3 * 60 * 60   # how long the panel keeps showing MOV progress
MOV_DONE = ("done", "failed")
SETTINGS_ORG, SETTINGS_APP = "SlateX", "tk-hiero-export-ingest"
SHEET_EXTENSIONS = (".csv", ".xlsx", ".xlsm")


def _nuke_from_executable():
    """The Nuke binary running this Hiero (Hiero is Nuke started with --hiero)."""
    import sys

    exe = os.path.realpath(sys.executable or "")
    name = os.path.basename(exe).lower()
    return exe if name.startswith("nuke") and os.access(exe, os.X_OK) else None


def _cut_text(item):
    cut = getattr(item, "cut", None)
    if cut is None or cut.cut_in is None:
        return ""
    order = "#%s " % cut.order if cut.order is not None else ""
    return "%s%d-%d (%s)" % (order, cut.cut_in, cut.cut_out, cut.method or cut.source or "")


def review_worker_log(job_path):
    return os.path.splitext(job_path)[0] + ".render.log"


class ChoiceDelegate(QtGui.QStyledItemDelegate):
    """Edits a cell with a dropdown. ``blank`` is shown for an empty value."""

    def __init__(self, choices, blank, parent=None):
        super(ChoiceDelegate, self).__init__(parent)
        self._choices = [blank] + list(choices)
        self._blank = blank

    def createEditor(self, parent, option, index):
        combo = QtGui.QComboBox(parent)
        combo.addItems(self._choices)
        return combo

    def setEditorData(self, editor, index):
        value = index.data() or self._blank
        editor.setCurrentIndex(max(0, editor.findText(value)))

    def setModelData(self, editor, model, index):
        value = editor.currentText()
        model.setData(index, "" if value == self._blank else value)


class Prefs(object):
    """Per-artist memory of the panel's last choices (QSettings)."""

    def __init__(self):
        self._qs = QtCore.QSettings(SETTINGS_ORG, SETTINGS_APP)

    def get(self, key, default=None, kind=str):
        value = self._qs.value(key, default)
        if value is None:
            return default
        if kind is bool:  # QSettings may hand back "true"/"false"
            return value in (True, "true", "True", 1, "1")
        try:
            return kind(value)
        except (TypeError, ValueError):
            return default

    def set(self, key, value):
        self._qs.setValue(key, value)


class IngestPanel(QtGui.QWidget):
    def __init__(self, app, parent=None):
        super(IngestPanel, self).__init__(parent)
        self._app = app
        self._prefs = Prefs()
        self._items = []
        self._results = {}           # id(item) -> result text
        self._todo = []
        self._planner = None
        self._running = False
        self._poll_started = None
        self._building = False
        self._choices = self._load_choices()
        self.setAcceptDrops(True)
        self.resize(1300, 720)

        split = QtGui.QSplitter()
        split.addWidget(self._build_browser())
        split.addWidget(self._build_plan_side())
        split.setStretchFactor(1, 3)
        lay = QtGui.QVBoxLayout(self)
        lay.addWidget(split)

        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self._poll_session)

    # -- layout -----------------------------------------------------------------
    def _build_browser(self):
        root = self._app.get_setting("ingest_browse_root") or os.path.expanduser("~")
        last = self._prefs.get("last_folder", "") or ""
        if last and not os.path.isdir(last):
            last = ""
        if last and not os.path.abspath(last).startswith(os.path.abspath(root)):
            root = "/"
        self._model = QtGui.QFileSystemModel(self)
        self._model.setRootPath(root)
        self._model.setNameFilters(["*.exr"])
        self._model.setNameFilterDisables(False)
        self._tree = QtGui.QTreeView()
        self._tree.setModel(self._model)
        self._tree.setRootIndex(self._model.index(root))
        self._tree.setSelectionMode(QtGui.QAbstractItemView.ExtendedSelection)
        for col in (1, 2, 3):
            self._tree.hideColumn(col)
        if last:  # reopen where the artist was last time
            index = self._model.index(last)
            self._tree.setCurrentIndex(index)
            self._tree.expand(index)
            self._tree.scrollTo(index)
        add_sel = QtGui.QPushButton("Add selected →")
        add_sel.clicked.connect(self._add_selected)
        add_dir = QtGui.QPushButton("Add folder...")
        add_dir.clicked.connect(self._add_folder)
        add_sheet = QtGui.QPushButton("Load shot sheet...")
        add_sheet.setToolTip(
            "A .csv or .xlsx with one row per shot: Shot and Plate columns, plus "
            "Sequence, Scope of Work, Submitting For, Status, Task Template, Handles "
            "and any slate columns (Episode, Vendor, Notes...).")
        add_sheet.clicked.connect(self._pick_sheet)
        add_cut = QtGui.QPushButton("Load cut list...")
        add_cut.setToolTip(
            "An editor's EDL, Premiere / Resolve XML, FCPX XML or OTIO: cut order, cut in/out "
            "(by the plate's timecode when it has one) and re-cuts for the shots in the table. "
            "Shots in the edit that are not in the table are looked for under "
            "ingest_plate_roots and the last folder you added.")
        add_cut.clicked.connect(self._pick_cut_list)
        row = QtGui.QHBoxLayout()
        row.addWidget(add_sel)
        row.addWidget(add_dir)
        row.addWidget(add_sheet)
        row.addWidget(add_cut)
        left = QtGui.QVBoxLayout()
        left.addWidget(QtGui.QLabel("EXR files / folders (drag & drop works too)"))
        left.addWidget(self._tree)
        left.addLayout(row)
        widget = QtGui.QWidget()
        widget.setLayout(left)
        return widget

    def _build_plan_side(self):
        self._table = QtGui.QTableWidget(0, len(COLUMNS))
        self._table.setHorizontalHeaderLabels(COLUMNS)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setSelectionBehavior(QtGui.QAbstractItemView.SelectRows)
        self._table.setSortingEnabled(True)
        self._table.setItemDelegateForColumn(
            C_STATUS, ChoiceDelegate(self._choices["statuses"], KEEP, self._table))
        self._table.setItemDelegateForColumn(
            C_TEMPLATE, ChoiceDelegate(self._choices["templates"], DEFAULT, self._table))
        self._table.itemChanged.connect(self._on_item_changed)

        right = QtGui.QVBoxLayout()
        right.addLayout(self._build_bulk_bar())
        right.addWidget(self._table)
        right.addLayout(self._build_options_bar())
        self._progress = QtGui.QProgressBar()
        self._progress.setTextVisible(True)
        self._progress.setValue(0)
        right.addWidget(self._progress)
        self._log = QtGui.QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumHeight(140)
        right.addWidget(self._log)
        right.addLayout(self._build_mov_bar())
        widget = QtGui.QWidget()
        widget.setLayout(right)
        return widget

    def _build_mov_bar(self):
        test = QtGui.QPushButton("Test MOV render")
        test.setToolTip("Renders a sample review MOV (slate + colour bars) with this "
                        "workstation's Nuke, without ShotGrid, and reports what happened.")
        test.clicked.connect(self.test_mov_render)
        retry = QtGui.QPushButton("Retry failed MOVs")
        retry.setToolTip("Renders and uploads again every MOV of this panel's last run that failed.")
        retry.clicked.connect(self.retry_failed_movs)
        again = QtGui.QPushButton("Re-render MOVs")
        again.setToolTip("Makes the review MOV again for the highlighted shots (or every ticked one) "
                         "from ShotGrid and the disk: the newest plate and the Shot's Scope of Work, "
                         "Description and status on the slate. The Version's MOV is replaced; "
                         "nothing else changes. Ingest again first to save a scope you edited here.")
        again.clicked.connect(self.rerender_movs)
        self._rerender_button = again
        show_log = QtGui.QPushButton("Open MOV log")
        show_log.clicked.connect(self.open_mov_log)
        show_report = QtGui.QPushButton("Open report")
        show_report.setToolTip("The last ingest's report: QC, cut, results and MOVs per shot.")
        show_report.clicked.connect(self.open_report)
        bar = QtGui.QHBoxLayout()
        bar.addWidget(QtGui.QLabel("Review MOVs:"))
        bar.addWidget(test)
        bar.addWidget(retry)
        bar.addWidget(again)
        bar.addWidget(show_log)
        bar.addWidget(show_report)
        bar.addStretch(1)
        return bar

    # -- review MOV tools -------------------------------------------------------------
    def test_mov_render(self):
        settings = self._dispatch_settings()
        if not settings.get("nuke"):
            self._say("Test MOV render: no Nuke executable found; set review_nuke")
            return
        folder = os.path.join(settings["log_folder"], "sx_review_selftest")
        if not os.path.isdir(folder):
            os.makedirs(folder)
        cmd = review_dispatch.Dispatch(settings).selftest_command(folder)
        self._say("Test MOV render: %s" % " ".join(cmd))
        app, say = self._app, []

        def work():
            import subprocess

            try:
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      universal_newlines=True,
                                      env=review_dispatch.review_worker.clean_env())
                lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
                ok = [line for line in lines if "SELFTEST OK" in line]
                warned = [line for line in lines if "SELFTEST warning" in line]
                say.append("\n".join([ok[-1]] + warned) if ok else
                           "Test MOV render FAILED (exit %s):\n%s" % (
                               proc.returncode, "\n".join(lines[-12:])))
                app.log_info("SX review self-test output:\n%s" % (proc.stdout or ""))
            except Exception as exc:
                say.append("Test MOV render could not start Nuke: %s" % exc)

        def report():
            if say:
                self._say(say.pop())
                timer.stop()

        timer = QtCore.QTimer(self)
        timer.setInterval(1000)
        timer.timeout.connect(report)
        timer.start()
        threading.Thread(target=work, name="sx-review-selftest", daemon=True).start()

    def _last_jobs(self):
        state = getattr(self, "_fast", None) or {}
        return list((state.get("jobs") or {}).values())

    def retry_failed_movs(self):
        failed = [p for p in self._last_jobs() if self._job_state(p) == "failed"]
        if not failed:
            self._say("no failed MOV in this panel's last run")
            return
        for path in failed:
            review_job.reset(path)
        dispatch = review_dispatch.Dispatch(self._dispatch_settings(), log=self._app.log_info)
        where, message = dispatch.run(failed, review_job.read_job)
        self._mov_log = getattr(dispatch, "last_log", None) or getattr(self, "_mov_log", None)
        self._say("retry: " + message)
        if getattr(self, "_fast_timer", None) is not None and not self._fast_timer.isActive():
            self._fast["started"] = time.time()
            self._fast_timer.start()

    def rerender_movs(self):
        """Review MOVs of the highlighted / ticked shots again (see rerender.py).
        ShotGrid and the disk are read in a thread; the panel stays live."""
        codes = sorted(set(it.shot_code for it in self._target_items() if it.shot_code))
        if not codes:
            self._say("Re-render MOVs: load or highlight the shots whose MOV to make again")
            return
        if getattr(self, "_rerendering", False):
            self._say("Re-render MOVs: still working on the last request")
            return
        try:
            _user, config = self._fast_config(ingest_options.RunOptions(in_place=True))
            dispatch = review_dispatch.Dispatch(self._dispatch_settings(), log=self._app.log_info)
        except Exception as exc:
            self._app.log_exception("Re-render MOVs could not start")
            self._say("Re-render MOVs could not start: %s" % exc)
            return
        app, out = self._app, []
        self._rerendering = True
        self._rerender_button.setEnabled(False)
        self._say("Re-render MOVs: looking at %d shot(s)..." % len(codes))

        def work():
            try:
                result = rerender.plan(app.sgtk.shotgun, app.context.project, config, shot_codes=codes)
                for code, why in result.skipped:
                    out.append("SKIP %s: %s" % (code, why))
                if result.jobs:
                    paths = rerender.write_jobs(result.jobs)
                    where, message = dispatch.run(paths, review_job.read_job)
                    out.append("Re-render MOVs: " + message)
                    self._mov_log = getattr(dispatch, "last_log", None) or getattr(self, "_mov_log", None)
                else:
                    out.append("Re-render MOVs: nothing to render")
            except Exception as exc:
                app.log_exception("Re-render MOVs failed")
                out.append("Re-render MOVs failed: %s" % exc)
            out.append(None)  # done

        def report():
            while out:
                line = out.pop(0)
                if line is None:
                    timer.stop()
                    self._rerendering = False
                    self._rerender_button.setEnabled(True)
                else:
                    self._say(line)

        timer = QtCore.QTimer(self)
        timer.setInterval(500)
        timer.timeout.connect(report)
        timer.start()
        threading.Thread(target=work, name="sx-rerender", daemon=True).start()

    def open_report(self):
        path = getattr(self, "_last_report", None)
        if not path:
            self._say("no ingest report yet in this session")
            return
        self._say("report: %s" % path)
        try:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))
        except Exception:
            pass

    def open_mov_log(self):
        path = getattr(self, "_mov_log", None)
        jobs = self._last_jobs()
        if jobs:
            self._say("per-shot Nuke output: <MOV folder>/<name>.job.render.log, e.g. %s"
                      % review_worker_log(jobs[0]))
        if not path:
            self._say("no MOV log yet in this session")
            return
        self._say("MOV log: %s" % path)
        try:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))
        except Exception:
            pass

    def _build_bulk_bar(self):
        self._select_all = QtGui.QCheckBox("Select all")
        self._select_all.setChecked(True)
        self._select_all.toggled.connect(self._set_all_enabled)
        self._bulk_status = QtGui.QComboBox()
        self._bulk_status.addItems([KEEP] + self._choices["statuses"])
        self._set_combo(self._bulk_status, self._default_status())
        self._bulk_template = QtGui.QComboBox()
        self._bulk_template.addItems([DEFAULT] + self._choices["templates"])
        self._set_combo(self._bulk_template, self._prefs.get("template", ""))
        apply_btn = QtGui.QPushButton("Apply to selected rows")
        apply_btn.setToolTip("Highlighted rows; all ticked rows when none is highlighted.")
        apply_btn.clicked.connect(self._apply_bulk)
        bar = QtGui.QHBoxLayout()
        bar.addWidget(self._select_all)
        bar.addStretch(1)
        bar.addWidget(QtGui.QLabel("Status"))
        bar.addWidget(self._bulk_status)
        bar.addWidget(QtGui.QLabel("Task template"))
        bar.addWidget(self._bulk_template)
        bar.addWidget(apply_btn)
        return bar

    def _build_options_bar(self):
        p = self._prefs
        self._handles_on = QtGui.QCheckBox("Handles")
        self._handles_on.setChecked(p.get("handles_on", False, bool))
        self._handles = QtGui.QSpinBox()
        self._handles.setRange(0, 1000)
        self._handles.setValue(p.get("handles", 0, int))
        self._start_on = QtGui.QCheckBox("Start frame")
        self._start_on.setChecked(p.get("start_on", False, bool))
        self._start = QtGui.QSpinBox()
        self._start.setRange(0, 10000000)
        self._start.setValue(p.get("start", 1001, int))
        self._cut_type = QtGui.QComboBox()
        self._cut_type.addItems([PRESET] + self._choices["cut_types"])
        self._set_combo(self._cut_type, p.get("cut_type", ""))
        self._fast_box = QtGui.QCheckBox("Fast ingest (MOVs in background)")
        self._fast_box.setToolTip(
            "No Hiero export: Shot, cut, handles, status, template, folders, plate copy "
            "(Plates/<Sequence>/<Shot>/<Shot>.####.exr), plate publish, Version and Cut are "
            "made by the panel, and the review MOVs (Netflix slate + plate) render in the "
            "background and upload to their Versions. Untick for the full Hiero export "
            "(same plate names).")
        self._fast_box.setChecked(p.get("fast", bool(self._app.get_setting("ingest_fast")), bool))
        self._keep = QtGui.QCheckBox("Keep plates where they are")
        self._keep.setToolTip(
            "Publish the EXRs where they are instead of copying them into the project. "
            "Only for plates already in their final location (fast ingest).")
        copy_default = self._app.get_setting("ingest_copy_plates")
        self._keep.setChecked(p.get("keep_in_place", copy_default is False, bool))
        self._replace = QtGui.QCheckBox("Replace existing plates")
        self._replace.setToolTip(
            "When another plate is already in the project for a shot, move it to "
            "<plate folder>/_old/<date_time>/ and copy the new one. Off: that shot stops.")
        self._replace.setChecked(False)  # never remembered: it moves files
        self._keep.setEnabled(self._fast_box.isChecked())  # in place is a fast-ingest choice
        self._fast_box.toggled.connect(self._keep.setEnabled)
        self._dry_run = QtGui.QCheckBox("Dry run (preview only)")
        self._dry_run.setChecked(p.get("dry_run", bool(self._app.get_setting("ingest_dry_run")), bool))
        self._auto = QtGui.QCheckBox("Ingest when plates are added")
        self._auto.setChecked(bool(self._app.get_setting("ingest_auto_start")))
        clear = QtGui.QPushButton("Clear list")
        clear.clicked.connect(self.clear)
        self._go = QtGui.QPushButton("Ingest")
        self._go.setDefault(True)
        self._go.clicked.connect(self.start)
        plates = QtGui.QHBoxLayout()  # how the plates are ingested
        for w in (self._fast_box, self._keep, self._replace):
            plates.addWidget(w)
        plates.addStretch(1)
        run = QtGui.QHBoxLayout()  # the run itself
        for w in (self._handles_on, self._handles, self._start_on, self._start,
                  QtGui.QLabel("Cut type"), self._cut_type, self._dry_run, self._auto):
            run.addWidget(w)
        run.addStretch(1)
        run.addWidget(clear)
        run.addWidget(self._go)
        bar = QtGui.QVBoxLayout()
        bar.addLayout(plates)
        bar.addLayout(run)
        return bar

    # -- choices & memory -------------------------------------------------------
    def _load_choices(self):
        try:
            return ingest.load_choices(self._app)
        except Exception as exc:
            self._app.log_warning("Ingest panel: could not read statuses/templates: %s" % exc)
            return {"statuses": [], "templates": [], "cut_types": []}

    def _default_status(self):
        return self._prefs.get("status", self._app.get_setting("ingest_default_shot_status") or "")

    @staticmethod
    def _set_combo(combo, value):
        index = combo.findText(value) if value else 0
        combo.setCurrentIndex(max(0, index))

    @staticmethod
    def _combo_value(combo):
        text = combo.currentText()
        return "" if text in (KEEP, DEFAULT, PRESET) else text

    def options(self):
        """The run-wide choices as ingest_options.RunOptions."""
        return ingest_options.RunOptions(
            handles=self._handles.value() if self._handles_on.isChecked() else None,
            start_frame=self._start.value() if self._start_on.isChecked() else None,
            cut_type=self._combo_value(self._cut_type) or None,
            dry_run=self._dry_run.isChecked(),
            in_place=self._fast_box.isChecked() and self._keep.isChecked(),
            fast=self._fast_box.isChecked(),
            replace_plates=self._replace.isChecked(),
        )

    def _remember(self):
        p = self._prefs
        p.set("status", self._combo_value(self._bulk_status))
        p.set("template", self._combo_value(self._bulk_template))
        p.set("handles_on", self._handles_on.isChecked())
        p.set("handles", self._handles.value())
        p.set("start_on", self._start_on.isChecked())
        p.set("start", self._start.value())
        p.set("cut_type", self._combo_value(self._cut_type))
        p.set("dry_run", self._dry_run.isChecked())
        p.set("fast", self._fast_box.isChecked())
        p.set("keep_in_place", self._keep.isChecked())

    # -- input ------------------------------------------------------------------
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        sheets = [p for p in paths if p.lower().endswith(SHEET_EXTENSIONS)]
        cuts = [p for p in paths if p.lower().endswith(cutlist.EXTENSIONS)]
        for sheet in sheets:
            self.load_sheet(sheet)
        self.add_paths([p for p in paths if p not in sheets and p not in cuts])
        for cut in cuts:
            self.load_cut_list(cut)

    def _add_selected(self):
        paths = [self._model.filePath(i) for i in self._tree.selectionModel().selectedRows(0)]
        if not paths:
            self._say("select EXR files or folders in the browser first")
            return
        self.add_paths(paths)

    def _add_folder(self):
        start = self._prefs.get("last_folder", "") or ""
        folder = QtGui.QFileDialog.getExistingDirectory(self, "Add folder of EXR plates", start)
        if folder:
            self.add_paths([folder])

    def clear(self):
        if self._running:
            self._say("an ingest is running; clear the list when it has finished")
            return
        self._items, self._results, self._todo = [], {}, []
        self._last_cut, self._last_unmatched = None, []
        self._table.setRowCount(0)
        self._progress.setRange(0, 1)
        self._progress.setValue(0)

    def _check_choices(self, items):
        """Statuses and task templates ShotGrid does not have stop the row
        (one bad value would fail the whole batch of new Shots)."""
        ingest_service.check_choices(items, self._choices)
        for it in items:
            if it.sheet_errors:
                it.status = ingest_plan.PROBLEM

    def _pick_sheet(self):
        start = self._prefs.get("last_sheet_folder", "") or self._prefs.get("last_folder", "") or ""
        path = QtGui.QFileDialog.getOpenFileName(
            self, "Load shot sheet", start, "Shot sheets (*.csv *.xlsx *.xlsm)")
        path = path[0] if isinstance(path, (tuple, list)) else path
        if path:
            self._prefs.set("last_sheet_folder", os.path.dirname(path))
            self.load_sheet(path)

    def load_sheet(self, path):
        """One row per shot from a .csv / .xlsx: the plate, the names, the
        status / template / handles / cut and the slate details."""
        try:
            planner = self._make_planner()
        except Exception as exc:
            self._say("cannot reach ShotGrid: %s" % exc)
            return
        try:
            items, problems = ingest_service.items_from_sheet(
                path, planner, [i.sequence.pattern for i in self._items],
                self._combo_value(self._bulk_status) or None,
                self._combo_value(self._bulk_template) or None)
        except Exception as exc:
            self._say("shot sheet %s not read: %s" % (os.path.basename(path), exc))
            return
        for line in problems:
            self._say("sheet: " + line)
        if not items:
            self._say("shot sheet %s: nothing new to add" % os.path.basename(path))
            return
        self._planner = planner
        self._items.extend(items)
        self._check_choices(items)
        planner.evaluate_all(self._items)
        self._refresh()
        self._say("shot sheet %s: %d shot(s) added%s" % (
            os.path.basename(path), len(items),
            ", %d row(s) skipped" % len(problems) if problems else ""))
        self._start_qc(items)
        if self._auto.isChecked():
            QtCore.QTimer.singleShot(0, self.start)

    def _pick_cut_list(self):
        start = self._prefs.get("last_cut_folder", "") or self._prefs.get("last_folder", "") or ""
        path = QtGui.QFileDialog.getOpenFileName(
            self, "Load cut list", start, "Cut lists (*.edl *.xml *.fcpxml *.otio)")
        path = path[0] if isinstance(path, (tuple, list)) else path
        if path:
            self._prefs.set("last_cut_folder", os.path.dirname(path))
            self.load_cut_list(path)

    def load_cut_list(self, path):
        """Put the table's shots on the editor's cut; add the edit's other
        shots when their plates are found."""
        try:
            planner = self._planner or self._make_planner()
        except Exception as exc:
            self._say("cannot reach ShotGrid: %s" % exc)
            return
        self._planner = planner
        roots = [r for r in (self._app.get_setting("ingest_plate_roots") or "").split(os.pathsep) if r]
        last = self._prefs.get("last_folder", "") or ""
        if last and os.path.isdir(last):
            roots.append(os.path.dirname(last.rstrip("/")) or last)
        fps = float(self._project_expect().get("fps") or self._app.get_setting("ingest_edit_fps") or 24)
        handles = self.options().handles or self._app.get_setting("ingest_default_handles") or 0
        try:
            cut, new_items, unmatched = ingest_service.apply_cut_list(
                path, self._items, planner, handles, roots, fps)
        except Exception as exc:
            self._say("cut list %s not read: %s" % (os.path.basename(path), exc))
            return
        status = self._combo_value(self._bulk_status) or None
        template = self._combo_value(self._bulk_template) or None
        for item in new_items:
            item.shot_status, item.task_template = status, template
        self._items.extend(new_items)
        planner.evaluate_all(self._items)
        self._refresh()
        on_cut = len([i for i in self._items if i.cut is not None])
        self._say("cut list %s (%s, %g fps, %d events): %d shot(s) on the cut, %d added from disk"
                  % (cut.name, cut.format, cut.fps, len(cut.events), on_cut, len(new_items)))
        for event in unmatched:
            self._say("  in the cut but no plate here: event %d %s (%d frames)" % (
                event.index, event.shot or event.name or "?", event.duration))
        self._last_cut = cut
        self._last_unmatched = unmatched
        self._start_qc(new_items)

    # -- plate QC ---------------------------------------------------------------------
    def _project_expect(self):
        if getattr(self, "_expect", None) is None:
            try:
                self._expect = ingest_service.project_expect(self._app.shotgun, self._app.context.project)
            except Exception:
                self._expect = {}
        return self._expect

    def _start_qc(self, items):
        """Plate QC in the background; the table fills in as it finishes."""
        if not items or self._app.get_setting("ingest_qc") is False:
            return
        expect = self._project_expect()
        settings = {"expected_first": self._app.get_setting("ingest_expected_first_frame")}
        # a sheet and a cut list dropped together start two QC runs: Ingest
        # waits for both
        self._qc_pending = getattr(self, "_qc_pending", 0) + 1
        self._qc_running = True
        state = {"done": False}

        def work():
            try:
                ingest_service.run_qc(items, expect, settings)
            finally:
                state["done"] = True

        def poll():
            if not state["done"]:
                return
            timer.stop()
            self._qc_pending = max(0, getattr(self, "_qc_pending", 1) - 1)
            self._qc_running = self._qc_pending > 0
            if self._planner:
                self._planner.evaluate_all(self._items)
            self._refresh()
            bad = [i for i in items if i.qc and i.qc.errors]
            warn = [i for i in items if i.qc and i.qc.warnings and not i.qc.errors]
            self._say("plate QC: %d plate(s), %d failed, %d with warnings" % (
                len(items), len(bad), len(warn)))

        timer = QtCore.QTimer(self)
        timer.setInterval(500)
        timer.timeout.connect(poll)
        timer.start()
        self._qc_timer = timer
        threading.Thread(target=work, name="sx-plate-qc", daemon=True).start()
        self._refresh()

    def add_paths(self, paths):
        if paths:
            first = paths[0]
            self._prefs.set("last_folder", first if os.path.isdir(first) else os.path.dirname(first))
        sequences, skipped = ingest_scan.find_sequences(paths)
        for s in skipped:
            self._say("skipped: %s" % s)
        if not sequences:
            self._say("no EXR sequences found")
            return
        known = set(i.sequence.pattern for i in self._items)
        sequences = [s for s in sequences if s.pattern not in known]
        if not sequences:
            return
        try:
            planner = self._make_planner()
        except Exception as exc:
            self._say("cannot reach ShotGrid: %s" % exc)
            return
        self._planner = planner
        new_items = planner.build(sequences)
        status = self._combo_value(self._bulk_status) or None
        template = self._combo_value(self._bulk_template) or None
        for item in new_items:
            item.shot_status, item.task_template = status, template
        self._items.extend(new_items)
        planner.evaluate_all(self._items)
        self._refresh()
        self._start_qc(new_items)
        if self._auto.isChecked():
            QtCore.QTimer.singleShot(0, self.start)

    def _make_planner(self):
        return ingest_service.make_planner(self._app.shotgun, self._app.context.project,
                                           self._app.get_setting)

    # -- table ------------------------------------------------------------------
    def _refresh(self):
        self._building = True
        self._table.setSortingEnabled(False)
        try:
            self._table.setRowCount(len(self._items))
            for r, it in enumerate(self._items):
                use = QtGui.QTableWidgetItem()
                use.setFlags(QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsEnabled
                             | QtCore.Qt.ItemIsSelectable)
                use.setCheckState(QtCore.Qt.Checked if it.enabled else QtCore.Qt.Unchecked)
                use.setData(ITEM_ROLE, r)
                h = it.header or {}
                size = "%sx%s" % (h["width"], h["height"]) if h else "?"
                frames = "%d-%d (%d)" % (it.sequence.first, it.sequence.last, it.sequence.count)
                if it.sequence.missing:
                    frames += " %d missing" % len(it.sequence.missing)
                cells = {
                    C_USE: use,
                    C_SEQ: QtGui.QTableWidgetItem(it.sequence_code or ""),
                    C_SHOT: QtGui.QTableWidgetItem(it.shot_code or ""),
                    C_FRAMES: QtGui.QTableWidgetItem(frames),
                    C_SIZE: QtGui.QTableWidgetItem(size),
                    C_MATCH: QtGui.QTableWidgetItem(it.status),
                    C_STATUS: QtGui.QTableWidgetItem(it.shot_status or ""),
                    C_TEMPLATE: QtGui.QTableWidgetItem(it.task_template or ""),
                    C_SCOPE: QtGui.QTableWidgetItem(it.scope or ""),
                    C_QC: QtGui.QTableWidgetItem(
                        "checking..." if it.qc is None and getattr(self, "_qc_running", False)
                        else it.qc_summary),
                    C_CUT: QtGui.QTableWidgetItem(_cut_text(it)),
                    C_NOTES: QtGui.QTableWidgetItem(self._results.get(id(it), it.message)),
                }
                editable = (C_SEQ, C_SHOT, C_STATUS, C_TEMPLATE, C_SCOPE)
                for c, cell in cells.items():
                    if c not in editable and c != C_USE:
                        cell.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable)
                    if c != C_USE and not it.ok:
                        cell.setForeground(QtGui.QBrush(QtGui.QColor("#d9534f")))
                    self._table.setItem(r, c, cell)
        finally:
            self._table.setSortingEnabled(True)
            self._building = False

    def _item_at(self, row):
        cell = self._table.item(row, C_USE)
        index = cell.data(ITEM_ROLE) if cell is not None else None
        return self._items[index] if index is not None and index < len(self._items) else None

    def _row_of(self, item):
        for row in range(self._table.rowCount()):
            if self._item_at(row) is item:
                return row
        return None

    def _on_item_changed(self, cell):
        if self._building or self._running or not self._planner:
            return
        it = self._item_at(cell.row())
        if it is None:
            return
        c = cell.column()
        if c == C_USE:
            it.enabled = cell.checkState() == QtCore.Qt.Checked
            return
        if c == C_SCOPE:
            it.scope = cell.text().strip() or None
            return
        if c in (C_STATUS, C_TEMPLATE):
            if c == C_STATUS:
                it.shot_status = cell.text() or None
            else:
                it.task_template = cell.text() or None
            self._check_choices([it])
            self._planner.evaluate_all(self._items)
            QtCore.QTimer.singleShot(0, self._refresh)
            return
        if c == C_SHOT:
            self._planner.evaluate(it, shot_code=cell.text())
        elif c == C_SEQ:
            # typed like a sheet: EP3 / ep_3 / 3 -> EP_3, never a new spelling
            shot = it.shot_code
            guessed = (self._planner.shots.get(shot) or {}).get("sequence") or \
                self._planner.sequence_for_shot(shot) or it.sequence_code
            sequence, _note = self._planner.conform_sequence(cell.text(), shot, guessed)
            self._planner.evaluate(it, sequence_code=sequence or "")
        else:
            return
        self._planner.evaluate_all(self._items)
        QtCore.QTimer.singleShot(0, self._refresh)  # not while Qt is still committing the edit

    def _set_all_enabled(self, checked):
        for it in self._items:
            it.enabled = checked
        self._refresh()

    def _target_items(self):
        """Highlighted rows, or every ticked row when nothing is highlighted."""
        rows = sorted(set(i.row() for i in self._table.selectionModel().selectedRows()))
        if rows:
            return [self._item_at(r) for r in rows if self._item_at(r) is not None]
        return [i for i in self._items if i.enabled]

    def _apply_bulk(self):
        targets = self._target_items()
        status = self._combo_value(self._bulk_status) or None
        template = self._combo_value(self._bulk_template) or None
        for it in targets:
            it.shot_status, it.task_template = status, template
        self._check_choices(targets)
        if self._planner:
            self._planner.evaluate_all(self._items)
        self._refresh()
        self._say("status %s, task template %s on %d row(s)" % (
            status or "kept", template or "app default", len(targets)))

    # -- running ----------------------------------------------------------------
    def start(self):
        if self._running:
            return
        if getattr(self, "_qc_running", False):
            self._say("plate QC is still running - Ingest again when the QC column is filled")
            return
        self._remember()
        options = self.options()
        todo = ingest_plan.Planner.runnable([i for i in self._items if i.enabled])
        if not todo:
            self._say("nothing ready to ingest (fix the red rows)")
            return
        todo = self._orphan_checks(todo)
        todo = self._in_place_checks(todo, options)
        todo, move = self._plate_checks(todo, options)
        if not todo:
            self._refresh()
            self._say("nothing ready to ingest (see the Notes column)")
            return
        if options.dry_run:
            self._preview(todo, options)
            return
        if options.fast:
            self._start_fast(todo, options)
            return
        if self._hybrid(options):
            self._start_hybrid(todo, options)
            return
        # the Hiero export's Shot updater writes Scope of Work / Description
        # (tag on the track item + this session's list, see ingest_options)
        texts = ingest_options.remember_shot_text(todo)
        if texts:
            self._say("Scope of Work / Description of %d shot(s) go to ShotGrid with the Hiero export" % texts)
        for it, destination, frames in move:  # Hiero export: Replace plates
            folder = fast_ingest.move_aside(destination, frames)
            self._say("%s: previous plate moved to %s" % (it.shot_code, folder))

        self._running = True
        self._go.setEnabled(False)
        self._todo = todo
        self._progress.setRange(0, len(todo))
        self._progress.setValue(0)
        for it in todo:
            self._results[id(it)] = "queued"
        try:
            sequences, failed = ingest_timeline.build_sequences(todo, self._say)
            for it, why in failed:
                self._results[id(it)] = "failed: timeline: %s" % why
            self._todo = [i for i in todo if i not in [f[0] for f in failed]]
            if not sequences:
                self._finish("no timeline could be built")
                return
            if not ingest.run_ingest(self._app, sequences, self._todo, options):
                for it in self._todo:
                    self._results[id(it)] = "failed: export did not start (see log)"
                self._finish("export did not start")
                return
        except Exception as exc:
            for it in self._todo:
                self._results[id(it)] = "failed: %s" % exc
            self._finish("ingest failed to start: %s" % exc)
            return
        self._refresh()
        self._poll_started = time.time()
        self._timer.start()
        self._say("ingest started for %d plate(s)" % len(self._todo))

    # -- fast ingest ----------------------------------------------------------------
    def _fast_config(self, options):
        app = self._app
        import sgtk

        user = None
        try:
            user = sgtk.util.get_current_user(app.sgtk)
        except Exception:
            pass
        core = os.path.dirname(os.path.dirname(os.path.abspath(sgtk.__file__)))
        return user, ingest_service.fast_config(app.get_setting, app.get_template, options,
                                                core, user, self._tk_templates())

    def _tk_templates(self):
        return getattr(self._app.sgtk, "templates", None)

    def _hybrid(self, options):
        """Fast ingest unticked and ingest_hiero_renders off: the Hiero export
        makes the Shots' cut data, comp scripts and Cut, the parallel engine
        the Versions, MOVs and plate copies - at the same time."""
        if options.fast:
            return False
        try:
            return not self._app.get_setting("ingest_hiero_renders")
        except Exception:
            return True

    def _plate_template(self, options):
        """The plate template copies go to (None in place); raises when unusable."""
        if options.fast or self._hybrid(options):
            return ingest_service.plate_template(self._app.get_template, options,
                                                 self._tk_templates())
        # the Hiero export copies to template_copy_path (the old p<version> one is swapped for shot_plate)
        return ingest_service.plate_template(self._app.get_template,
                                             ingest_options.RunOptions(in_place=False),
                                             self._tk_templates())

    def _plate_checks(self, todo, options):
        """Plates already in the project. Fast ingest: a different plate there
        stops the shot unless Replace plates. Hiero export (it overwrites and
        renumbers): any plate there stops the shot unless Replace plates, which
        moves it aside first; a plate that already is at its project path stops
        it (the copy would read and write the same files). Returns (runnable,
        [(item, destination, frames) to move aside])."""
        if options.in_place:
            return todo, []
        try:
            template = self._plate_template(options)
        except ValueError as exc:
            for it in todo:
                self._results[id(it)] = "blocked: %s" % exc
            self._say("cannot copy plates: %s" % exc)
            return [], []
        runnable, move = [], []
        engine_copies = options.fast or self._hybrid(options)
        for it in todo:
            if engine_copies:
                text, stop = fast_ingest.plate_plan(it, template, options)
                if stop:
                    self._results[id(it)] = "blocked: " + text
                else:
                    runnable.append(it)
                continue
            destination = fast_ingest.plate_destination(template, it.sequence_code, it.shot_code)
            source, frames = fast_ingest.frames_on_disk(it.sequence.pattern)
            there = fast_ingest.frames_on_disk(destination)[1] if destination else []
            if destination and fast_ingest.plate_state(source, destination, frames)[0] == "source":
                self._results[id(it)] = ("blocked: the plate already is at %s - use Fast ingest "
                                         "to publish it" % fast_ingest.display_pattern(destination))
            elif there and not options.replace_plates:
                self._results[id(it)] = (
                    "blocked: another plate is already at %s (%d frames): tick Replace plates"
                    % (fast_ingest.display_pattern(destination), len(there)))
            else:
                runnable.append(it)
                if there:
                    move.append((it, destination, there))
        return runnable, move

    def _dispatch_settings(self):
        app = self._app
        import sgtk

        home = os.path.expanduser("~")
        session = None
        try:
            session = sgtk.authentication.serialize_user(sgtk.get_authenticated_user())
        except Exception as exc:
            app.log_warning("Fast ingest: could not hand the ShotGrid login to the "
                            "MOV worker: %s" % exc)
        try:
            import nuke

            nuke_exe = getattr(nuke, "EXE_PATH", None)
            nuke_version = "%s.%s" % (nuke.NUKE_VERSION_MAJOR, nuke.NUKE_VERSION_MINOR)
        except Exception:
            nuke_exe, nuke_version = None, None
        try:
            log_folder = sgtk.LogManager().log_folder
        except Exception:
            log_folder = os.path.join(home, ".shotgun", "logs")
        nuke_exe = app.get_setting("review_nuke") or nuke_exe or _nuke_from_executable()
        return {
            "mode": app.get_setting("review_render_on"),
            "workers": app.get_setting("review_workers") or 4,
            "nuke": nuke_exe,
            "nuke_args": app.get_setting("review_nuke_args") or "-t",
            "python": review_dispatch.find_python(app.get_setting("review_python") or ""),
            "session": session,
            "log_folder": log_folder,
            "deadlinecommand": review_dispatch.find_deadlinecommand(),
            "sg_env": app.get_setting("review_deadline_sg_env") or None,
            "farm_nuke": app.get_setting("review_deadline_nuke") or nuke_exe,
            "nuke_version": nuke_version,
            "pool": app.get_setting("review_deadline_pool"),
            "group": app.get_setting("review_deadline_group"),
            "project": (app.context.project or {}).get("name"),
        }

    def _start_hybrid(self, todo, options):
        """Hiero export path, in parallel: the timelines are built here (main
        thread), the engine makes the Shots, then - at the same time - the
        Hiero export (Shot updater, comp scripts, Cut; started by _poll_fast
        on the main thread once the Shots exist, so it never creates a
        duplicate) and the engine's Versions, MOVs and plate copies."""
        ingest_options.remember_shot_text(todo)
        try:
            sequences, failed = ingest_timeline.build_sequences(todo, self._say)
        except Exception as exc:
            sequences, failed = [], [(it, str(exc)) for it in todo]
        for it, why in failed:
            self._results[id(it)] = "failed: timeline: %s" % why
        todo = [i for i in todo if i not in [f[0] for f in failed]]
        if not todo or not sequences:
            self._refresh()
            self._say("no timeline could be built")
            return
        self._start_fast(todo, options, hiero_sequences=sequences)

    def _start_hiero_scripts(self, state):
        """Main thread: the Hiero export without its MOV / plate-copy tasks."""
        state["hiero_started"] = True
        try:
            started = ingest.run_ingest(self._app, state["hiero"], self._todo, state["options"],
                                        scripts_only=True)
        except Exception as exc:
            self._app.log_exception("Hiero export did not start")
            started = False
            state["hiero_error"] = str(exc)
        self._say("Hiero export (Shots, comp scripts, Cut) %s; Versions, MOVs and plates run "
                  "alongside" % ("started" if started else "did NOT start - see the log"))

    def _start_fast(self, todo, options, hiero_sequences=None):
        """Shots, then several shots at once (Version, MOV, plate copy,
        PublishedFile) in a background thread (the panel stays live); each
        MOV job goes to Deadline or the local worker the moment it is written.
        With ``hiero_sequences`` the Hiero export of the comp scripts starts
        as soon as the Shots exist. _poll_fast shows the progress."""
        self._running = True
        self._go.setEnabled(False)
        self._todo = todo
        self._fast = {"done": False, "jobs": {}, "message": None, "started": time.time(),
                      "hiero": hiero_sequences, "options": options, "shots_ready": False,
                      "hiero_started": False}
        self._progress.setRange(0, len(todo))
        self._progress.setValue(0)
        for it in todo:
            self._results[id(it)] = "queued"
        try:
            user, config = self._fast_config(options)
            if hiero_sequences:
                config["create_cut"] = False  # the Hiero export makes the Cut, in timeline order
            dispatch = review_dispatch.Dispatch(self._dispatch_settings(), log=self._app.log_info)
            stream = dispatch.stream()
        except Exception as exc:
            self._app.log_exception("Fast ingest could not start")
            for it in todo:
                self._results[id(it)] = "failed: %s" % exc
            self._finish("fast ingest could not start: %s" % exc)
            return
        app = self._app
        state = self._fast

        def work():
            try:
                engine = fast_ingest.FastIngest(
                    app.sgtk.shotgun, app.sgtk, __import__("sgtk"), app.context.project,
                    config, user=user, logger=ingest.AppLogger(app))

                def progress(result):
                    self._results[id(result.item)] = ("ok: " if result.ok else "") + result.message
                    if result.job:  # its MOV may already be rendering: show it
                        state["jobs"][id(result.item)] = result.job

                def status(result, text):
                    self._results[id(result.item)] = text

                def shots_ready(_results):
                    state["shots_ready"] = True

                def mov_sink(job_path):
                    return stream.add(job_path)

                results = engine.run(todo, progress, status, on_shots=shots_ready, mov_sink=mov_sink)
                for r in results:
                    self._results[id(r.item)] = ("ok: " if r.ok else "") + r.message
                    if r.job:
                        state["jobs"][id(r.item)] = r.job
                where, message = stream.close()
                state["message"] = message
                self._mov_log = getattr(stream, "last_log", None) or getattr(dispatch, "last_log", None)
                app.log_info("Fast ingest: %s" % message)
                try:
                    folder = os.path.join(dispatch.s.get("log_folder") or os.path.expanduser("~"),
                                          "sx_ingest_reports", ingest_service.stamp())
                    report = ingest_report.build(
                        "Ingest %s" % ((app.context.project or {}).get("name") or ""),
                        list(self._items), results, None, (), getattr(self, "_last_unmatched", []),
                        getattr(self, "_last_cut", None), False, message)
                    self._last_report = ingest_report.write(report, folder)
                    app.log_info("Fast ingest report: %s" % self._last_report)
                except Exception as exc:
                    app.log_warning("Fast ingest report not written: %s" % exc)
            except Exception as exc:
                app.log_exception("Fast ingest failed")
                state["message"] = "fast ingest failed: %s" % exc
                for it in todo:
                    if self._results.get(id(it)) in (None, "queued"):
                        self._results[id(it)] = "failed: %s" % exc
            finally:
                state["done"] = True

        self._fast_timer = QtCore.QTimer(self)
        self._fast_timer.setInterval(2000)
        self._fast_timer.timeout.connect(self._poll_fast)
        self._fast_timer.start()
        threading.Thread(target=work, name="sx-fast-ingest", daemon=True).start()
        self._refresh()
        self._say("fast ingest started for %d plate(s)" % len(todo))

    def _poll_fast(self):
        state = self._fast
        if state.get("hiero") and state.get("shots_ready") and not state.get("hiero_started"):
            self._start_hiero_scripts(state)
        finished_rows = 0
        for it in self._todo:
            text = self._results.get(id(it), "")
            job_path = state["jobs"].get(id(it))
            if job_path:
                try:
                    job = review_job.read_job(job_path)
                    mov = {"done": "uploaded to ShotGrid", "queued": "queued",
                           "starting": "starting Nuke", "rendering": "rendering",
                           "uploading": "uploading"}.get(job.get("state"), job.get("state"))
                    if job.get("state") == "failed":
                        mov = "FAILED: %s (log: %s)" % (job.get("error") or "?",
                                                         review_worker_log(job_path))
                    text = text.split(" | MOV")[0] + " | MOV " + mov
                    self._results[id(it)] = text
                except (IOError, OSError, ValueError):
                    pass
            if text and text != "queued":
                finished_rows += 1
            row = self._row_of(it)
            if row is not None and self._table.item(row, C_NOTES) is not None:
                self._building = True
                self._table.item(row, C_NOTES).setText(text)
                self._building = False
        self._progress.setValue(finished_rows)
        if not state["done"]:
            return
        if state.get("message") and not state.get("said"):
            state["said"] = True
            self._running = False
            self._go.setEnabled(True)
            self._say(state["message"])
        pending = [p for p in state["jobs"].values() if self._job_state(p) not in MOV_DONE]
        if not pending or time.time() - state["started"] > MOV_WATCH_S:
            self._fast_timer.stop()
            self._finish("fast ingest done" + ("" if not state["jobs"] else
                         "; MOVs: %d done" % sum(1 for p in state["jobs"].values()
                                                 if self._job_state(p) == "done")))

    @staticmethod
    def _job_state(path):
        try:
            return review_job.read_job(path).get("state")
        except (IOError, OSError, ValueError):
            return None

    def _orphan_checks(self, todo):
        """Block plates whose shot code belongs to a deleted Shot that still
        owns folders: the export would fail on folder creation."""
        blocked = ingest_options.orphaned_folder_conflicts(
            self._app.shotgun, self._app.context.project, todo)
        for it, why, shot_ids in blocked:
            self._results[id(it)] = "blocked: " + why
            self._say("BLOCKED %s: %s. To free the folders, in Hiero's Script Editor:\n%s"
                      % (it.shot_code, why, self._unregister_snippet(shot_ids)))
        ids = set(id(b[0]) for b in blocked)
        return [i for i in todo if id(i) not in ids]

    def _unregister_snippet(self, shot_ids):
        """Script Editor lines that unregister the deleted Shots' folders."""
        tk = self._app.sgtk
        paths = []
        for shot_id in shot_ids:
            try:
                paths += tk.paths_from_entity("Shot", shot_id)
            except Exception:
                pass
        lines = ["  import sgtk",
                 "  cmd = sgtk.get_command('unregister_folders', "
                 "sgtk.platform.current_engine().sgtk)"]
        if paths:
            lines += ["  cmd.execute({'path': %r})" % p for p in sorted(set(paths))]
        else:
            lines += ["  cmd.execute({'entity': {'type': 'Shot', 'id': %d}})" % n
                      for n in shot_ids]
        return "\n".join(lines)

    def _in_place_checks(self, todo, options):
        """In place: drop plates whose frame numbers the export would change,
        and warn about plates outside project storage. Returns what can run.
        (A copied plate is renumbered while it is copied.)"""
        if not options.in_place:
            return todo
        # fast ingest has no Hiero export: only the panel's own start frame
        # can renumber the shot
        properties = {}
        blocked = dict((id(i), why) for i, why in
                       ingest_options.renumber_conflicts(properties, todo, options))
        for it in todo:
            if id(it) in blocked:
                self._results[id(it)] = "blocked: " + blocked[id(it)]
        runnable = [i for i in todo if id(i) not in blocked]
        roots = list((getattr(self._app.sgtk, "roots", None) or {}).values())
        for path in ingest_options.outside_storage([i.sequence.pattern for i in runnable], roots):
            self._say("WARNING: %s is outside project storage; it becomes the plate's "
                      "final path, so it must never move" % path)
        return runnable

    def _preview(self, todo, options):
        for it in self._items:
            self._results.pop(id(it), None)
        where, template = None, None
        if options.fast:
            where = review_dispatch.Dispatch(self._dispatch_settings()).where()[0] \
                or "nowhere (see settings)"
        try:
            template = self._plate_template(options) if not options.in_place else None
        except ValueError:
            template = None
        for it in todo:
            if options.fast:
                line = fast_ingest.describe(it, options, where, template)
            else:
                line = ingest_options.describe(it, options)
                destination = fast_ingest.plate_destination(template, it.sequence_code, it.shot_code)
                if destination:
                    line += "; plate copied to %s" % fast_ingest.display_pattern(destination)
            self._results[id(it)] = "dry run: " + line
        new_shots = sum(1 for i in todo if i.status != ingest_plan.EXISTS)
        new_seqs = len(set(i.sequence_code for i in todo
                           if i.status == ingest_plan.NEW_SHOT_AND_SEQUENCE))
        self._refresh()
        self._say("dry run: %d shot(s) to create, %d to match, %d sequence(s) to create - "
                  "nothing was changed" % (new_shots, len(todo) - new_shots, new_seqs))

    def _poll_session(self):
        session = getattr(self._app, "ingest_session", None)
        results = dict(session.results) if session else {}
        done_count = 0
        for it in self._todo:
            if it.shot_code in results:
                status, detail = results[it.shot_code]
                self._results[id(it)] = status + (": " + detail if detail else "")
                done_count += 1
                row = self._row_of(it)
                if row is not None:
                    self._building = True
                    self._table.item(row, C_NOTES).setText(self._results[id(it)])
                    self._building = False
        self._progress.setValue(done_count)
        if session is None:  # ingest_gate_mode "off": the export runs untracked
            for it in self._todo:
                self._results[id(it)] = "started (gate off: no per-shot tracking)"
            self._finish("export started; check Hiero's export queue")
            return
        finished = session.finalized
        if finished or time.time() - self._poll_started > POLL_TIMEOUT_S:
            for it in self._todo:
                if it.shot_code not in results:
                    self._results[id(it)] = "failed: no result from the export (see log)"
            self._finish("done")

    def _finish(self, message):
        self._timer.stop()
        self._running = False
        self._go.setEnabled(True)
        self._refresh()
        self._say(message)

    def _say(self, text):
        self._log.appendPlainText(str(text))
