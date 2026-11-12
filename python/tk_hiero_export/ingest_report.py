# MIT License
#
# Copyright (c) 2026 SlateX
#
# The ingest report: what came in, what QC found, where each shot sits in the
# cut, what was created and where its review MOV is. A JSON file for tools and
# a self-contained HTML page for people (no external files, opens anywhere).
# Pure Python.

import datetime
import html
import json
import os

try:
    from . import review_job
except ImportError:
    import review_job


def _qc(item):
    qc = getattr(item, "qc", None)
    if qc is None:
        return {"summary": "", "errors": [], "warnings": [], "notes": [], "stats": {}}
    return {"summary": qc.summary(), "errors": qc.errors, "warnings": qc.warnings,
            "notes": qc.notes, "stats": qc.stats}


def _cut(item):
    cut = getattr(item, "cut", None)
    return cut.as_dict() if cut is not None else None


def row_for(item, result=None, blocked=None):
    seq = item.sequence
    row = {
        "shot": item.shot_code, "sequence": item.sequence_code,
        "plate": seq.hash_pattern if hasattr(seq, "hash_pattern") else seq.pattern,
        "first": seq.first, "last": seq.last, "frames": seq.count,
        "size": "%sx%s" % (item.header["width"], item.header["height"]) if item.header else None,
        "match": item.status, "status": item.shot_status, "task_template": item.task_template,
        "scope": item.scope, "source": item.source,
        "errors": list(item.errors), "notes": list(item.notes),
        "qc": _qc(item), "cut": _cut(item),
        "cut_errors": list(getattr(item, "cut_errors", [])),
        "cut_notes": list(getattr(item, "cut_notes", [])),
        "result": None, "ok": None, "job": None, "mov_state": None,
    }
    if blocked:
        row.update(result="blocked: " + blocked, ok=False)
    elif result is not None:
        row.update(result=result.message, ok=result.ok, job=result.job,
                   cut_change=getattr(result, "cut_change", None),
                   cut_name=getattr(result, "cut_name", None),
                   version=(result.version or {}).get("code") if result.version else None)
        if result.job:
            try:
                row["mov_state"] = review_job.read_job(result.job).get("state")
            except (IOError, OSError, ValueError):
                row["mov_state"] = "?"
    elif not item.ok:
        row.update(result="not ingested: " + item.message, ok=False)
    elif getattr(item, "plan_text", None):
        row["result"] = item.plan_text
    return row


def build(title, items, results=None, blocked=None, problems=(), unmatched=(), cut=None,
          dry_run=False, dispatch_message=None, warnings=(), source_files=()):
    """The report as a dict."""
    by_item = dict((id(r.item), r) for r in results or ())
    blocked = blocked or {}
    rows = [row_for(i, by_item.get(id(i)), blocked.get(id(i))) for i in items]
    done = [r for r in rows if r["ok"]]
    return {
        "title": title,
        "created": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dry_run": dry_run,
        "source_files": [os.path.basename(p) for p in source_files],
        "summary": {
            "plates": len(rows),
            "ingested": len(done),
            "failed": len([r for r in rows if r["ok"] is False]),
            "qc_errors": sum(len(r["qc"]["errors"]) for r in rows),
            "qc_warnings": sum(len(r["qc"]["warnings"]) for r in rows),
            "recut": len([r for r in rows if r.get("cut_change")]),
            "movs": len([r for r in rows if r["job"]]),
        },
        "cut_list": {"name": cut.name, "format": cut.format, "fps": cut.fps,
                     "events": len(cut.events)} if cut is not None else None,
        "unmatched_events": [{"event": e.index, "shot": e.shot, "name": e.name,
                              "duration": e.duration, "record_in": e.tc(e.rec_in)} for e in unmatched],
        "problems": list(problems),
        "warnings": list(warnings),
        "movs": dispatch_message,
        "rows": rows,
    }


def write(report, folder, stem="ingest_report"):
    """Writes <stem>.json and <stem>.html into ``folder``. Returns the HTML path."""
    if not os.path.isdir(folder):
        os.makedirs(folder)
    with open(os.path.join(folder, stem + ".json"), "w") as handle:
        json.dump(report, handle, indent=1, sort_keys=True, default=str)
    path = os.path.join(folder, stem + ".html")
    with open(path, "w") as handle:
        handle.write(to_html(report))
    return path


_CSS = """
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--text:#e6edf3;--muted:#8b949e;--ok:#3fb950;
--warn:#d29922;--err:#f85149;--accent:#f2a541}
@media (prefers-color-scheme: light){:root{--bg:#f6f8fa;--card:#fff;--line:#d0d7de;--text:#1f2328;
--muted:#59636e;--ok:#1a7f37;--warn:#9a6700;--err:#cf222e;--accent:#bc4c00}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 -apple-system,Segoe UI,Inter,Roboto,sans-serif;padding:24px 16px}
main{max-width:1280px;margin:0 auto}h1{font-size:22px;margin:0 0 4px}
.sub{color:var(--muted);margin-bottom:18px}
.tiles{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:18px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;min-width:120px}
.tile b{display:block;font-size:22px}.tile span{color:var(--muted);font-size:12px}
.box{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:14px}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;background:var(--card)}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:600;white-space:nowrap}
td.mono,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
.pill{display:inline-block;border-radius:999px;padding:1px 8px;font-size:12px;border:1px solid}
.ok{color:var(--ok)}.warn{color:var(--warn)}.err{color:var(--err)}.muted{color:var(--muted)}
ul{margin:4px 0 0 18px;padding:0}li{margin:1px 0}
"""


def _e(value):
    return html.escape("" if value is None else str(value))


def _list(values, cls):
    if not values:
        return ""
    return "<ul>%s</ul>" % "".join('<li class="%s">%s</li>' % (cls, _e(v)) for v in values)


def to_html(report):
    s = report["summary"]
    tiles = [("plates", s["plates"], ""), ("ingested", s["ingested"], "ok"),
             ("failed / blocked", s["failed"], "err" if s["failed"] else ""),
             ("QC errors", s["qc_errors"], "err" if s["qc_errors"] else ""),
             ("QC warnings", s["qc_warnings"], "warn" if s["qc_warnings"] else ""),
             ("re-cut shots", s["recut"], "warn" if s["recut"] else ""),
             ("review MOVs", s["movs"], "")]
    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width, initial-scale=1'>",
           "<title>Ingest report</title><style>%s</style></head><body><main>" % _CSS,
           "<h1>%s%s</h1>" % (_e(report["title"]), " &middot; dry run" if report["dry_run"] else ""),
           "<div class='sub'>%s &middot; %s</div>" % (
               _e(report["created"]), _e(", ".join(report["source_files"]) or "")),
           "<div class='tiles'>%s</div>" % "".join(
               "<div class='tile'><b class='%s'>%s</b><span>%s</span></div>" % (c, v, _e(k))
               for k, v, c in tiles)]
    if report.get("cut_list"):
        c = report["cut_list"]
        out.append("<div class='box'>Cut list <b>%s</b> (%s, %s fps, %d events)</div>" % (
            _e(c["name"]), _e(c["format"]), _e(c["fps"]), c["events"]))
    if report.get("movs"):
        out.append("<div class='box'>Review MOVs: %s</div>" % _e(report["movs"]))
    if report["problems"] or report["warnings"]:
        out.append("<div class='box'><b>Not used / warnings</b>%s%s</div>" % (
            _list(report["problems"], "err"), _list(report["warnings"], "warn")))
    if report["unmatched_events"]:
        out.append("<div class='box'><b>In the cut, but no plate here</b><ul>%s</ul></div>" % "".join(
            "<li>event %s &middot; %s &middot; %s frames &middot; %s</li>" % (
                e["event"], _e(e["shot"] or e["name"] or "?"), e["duration"], _e(e["record_in"]))
            for e in report["unmatched_events"]))
    out.append("<div class='wrap'><table><tr><th>Shot</th><th>Plate</th><th>Frames</th>"
               "<th>QC</th><th>Cut</th><th>Result</th><th>MOV</th></tr>")
    for r in report["rows"]:
        qc = r["qc"]
        qc_cls = "err" if qc["errors"] else "warn" if qc["warnings"] else "ok"
        qc_label = "FAIL" if qc["errors"] else qc["summary"]
        cut = r["cut"]
        cut_cell = "<span class='muted'>-</span>"
        if cut:
            cut_cell = "%s-%s <span class='muted'>#%s &middot; %s</span>" % (
                _e(cut["cut_in"]), _e(cut["cut_out"]), _e(cut["order"]), _e(cut["method"]))
            if r.get("cut_change"):
                cut_cell += "<br><span class='warn'>re-cut from %s-%s</span>" % tuple(r["cut_change"][:2])
        cut_cell += _list(r["cut_errors"], "err") + _list(r["cut_notes"], "muted")
        res_cls = "ok" if r["ok"] else "err" if r["ok"] is False else "muted"
        out.append(
            "<tr><td><b>%s</b><br><span class='muted'>%s</span></td><td class='mono'>%s</td>"
            "<td>%s-%s<br><span class='muted'>%s</span></td><td><span class='%s'>%s</span>%s%s%s</td>"
            "<td>%s</td><td class='%s'>%s</td><td>%s</td></tr>" % (
                _e(r["shot"]), _e(r["sequence"]), _e(r["plate"]), r["first"], r["last"], _e(r["size"]),
                qc_cls, _e(qc_label or "-"), _list(qc["errors"], "err"),
                _list(qc["warnings"], "warn"), _list(qc["notes"], "muted"),
                cut_cell, res_cls, _e(r["result"] or ("planned" if report["dry_run"] else "")),
                _e(r["mov_state"] or "")))
    out.append("</table></div></main></body></html>")
    return "".join(out)
