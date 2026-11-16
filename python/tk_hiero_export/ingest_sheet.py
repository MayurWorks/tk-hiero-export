# MIT License
#
# Copyright (c) 2026 SlateX
#
# Ingest from a shot sheet (.csv or .xlsx): one row per shot, with the plate's
# location and the details its slate shows. Columns are matched by name, any
# case, spaces / dashes / underscores ignored:
#
#   Shot             required   STRM_E1_0010
#   Plate            required   folder, one frame, or a %04d / #### pattern; also a
#                               Nuke Read's text ("X.####.exr 1001-1100"), a
#                               bracketed range (X.[1001-1100].exr) or a quoted path.
#                               Any header with path / exr / plate / folder /
#                               location / source in it counts ("EXR Path",
#                               "Image Sequence Path", "Plate Location").
#   Sequence                    EP_1 (default: worked out from the shot name). A
#                               loose spelling (EP3, ep_3, 3) is read as the
#                               existing / name-derived Sequence (EP_3).
#   Scope of Work               also written to the Shot (review_scope_field,
#                               sg_scope_of_work) and the slate's VFX Scope of Work
#   Description                 the Shot's own Description and the slate's Shot
#   (Shot Description)          Description; never mixed with the scope
#   Submitting For              e.g. "WIP", "Final", "Tech check"
#   Status, Task Template, Handles
#   Cut In, Cut Out, Cut Order   the editorial range (else from a cut list or
#                                the handles)
#   Episode, Scene, Shot Types, Shot Description, Submission Note (or
#   Notes), Vendor, Show, Media Color
#                               the Netflix slate's fields of the same name
#   anything else               an optional field on the slate ("Lens Info:
#                               35mm"), and a __TOKEN__ for a studio .nk
#                               ("Lens Info" -> __LENS_INFO__). The columns
#                               above never go on the slate as extras (a
#                               plate's source path is never printed).
#
# .xlsx is read with the standard library (first sheet, no openpyxl needed).
# Pure Python: no Hiero, no Qt, no ShotGrid.

import csv
import io
import os
import re
import zipfile
from xml.etree import ElementTree

# canonical key -> accepted column names (normalised)
ALIASES = {
    "shot": ("shot", "shotname", "shotcode", "shotid", "vfxshot", "shotno", "shotnumber"),
    "plate": ("plate", "platepath", "path", "source", "sourcepath", "folder", "platefolder"),
    "sequence": ("sequence", "seq", "sequencename", "sequencecode", "seqname", "seqcode"),
    "scope": ("scope", "scopeofwork", "scopeofworks", "sow", "vfxscopeofwork",
              "vfxdescription", "workdescription", "vfxwork", "vfxscope", "work"),
    "description": ("description", "shotdescription", "shotdesc"),
    "submitting_for": ("submittingfor", "submitfor", "submission", "submissiontype"),
    "status": ("status", "shotstatus"),
    "task_template": ("tasktemplate", "template"),
    "handles": ("handles", "handle"),
    "cut_in": ("cutin", "cutinframe", "cutstart"),
    "cut_out": ("cutout", "cutoutframe", "cutend"),
    "cut_order": ("cutorder", "editorder", "order"),
}
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def normalise(header):
    return re.sub(r"[^a-z0-9]", "", (header or "").lower())


def token_name(header):
    """Slate token for a column: "Lens Info" -> "LENS_INFO"."""
    return re.sub(r"[^A-Z0-9]+", "_", (header or "").upper()).strip("_")


# -- reading -------------------------------------------------------------------------
def read_sheet(path):
    """(headers, rows): rows are (sheet row number, {header: text}), empty
    rows dropped, numbers as the spreadsheet shows them."""
    if path.lower().endswith((".xlsx", ".xlsm")):
        table = _read_xlsx(path)
    else:
        table = _read_csv(path)
    table = [(n, [_text(c) for c in row]) for n, row in enumerate(table, 1)]
    while table and not any(table[0][1]):
        table.pop(0)
    if not table:
        return [], []
    headers = table[0][1]
    rows = []
    for number, values in table[1:]:
        if not any(values):
            continue
        values = values + [""] * (len(headers) - len(values))
        rows.append((number, dict((h, v) for h, v in zip(headers, values) if h)))
    return [h for h in headers if h], rows


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _read_csv(path):
    with io.open(path, encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(4096)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return [row for row in csv.reader(handle, dialect)]


def _col_index(ref):
    letters = re.match(r"[A-Z]+", ref).group(0)
    index = 0
    for char in letters:
        index = index * 26 + ord(char) - 64
    return index - 1


def _number(text):
    try:
        value = float(text)
    except ValueError:
        return text
    return int(value) if value.is_integer() else value


def _read_xlsx(path):
    with zipfile.ZipFile(path) as book:
        names = set(book.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"])))
        sheet = _first_sheet(book, names)
        root = ElementTree.fromstring(book.read(sheet))
        table = []
        for row in root.iter("{%s}row" % _NS["m"]):
            values = {}
            for cell in row.findall("m:c", _NS):
                kind = cell.get("t")
                v = cell.find("m:v", _NS)
                if kind == "inlineStr":
                    text = "".join(t.text or "" for t in cell.iter("{%s}t" % _NS["m"]))
                elif v is None:
                    continue
                elif kind == "s":
                    text = shared[int(v.text)]
                elif kind in ("str", "e"):
                    text = v.text or ""
                elif kind == "b":
                    text = "TRUE" if v.text == "1" else "FALSE"
                else:
                    text = _number(v.text or "")
                values[_col_index(cell.get("r"))] = text
            if values:
                width = max(values) + 1
                table.append([values.get(i, "") for i in range(width)])
            else:
                table.append([])
        return table


def _first_sheet(book, names):
    """Path of the workbook's first sheet."""
    try:
        workbook = ElementTree.fromstring(book.read("xl/workbook.xml"))
        first = workbook.find("m:sheets/m:sheet", _NS)
        rel_id = first.get("{%s}id" % _REL_NS)
        rels = ElementTree.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        for rel in rels:
            if rel.get("Id") == rel_id:
                target = rel.get("Target").lstrip("/")
                return target if target.startswith("xl/") else "xl/" + target
    except Exception:
        pass
    sheets = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    if not sheets:
        raise ValueError("no worksheet in %s" % os.path.basename(book.filename))
    return sheets[0]


# -- meaning -------------------------------------------------------------------------
# a header holding one of these words can be the plate column, when no header
# is exactly a plate name ("EXR Path", "Shot EXR Path", "Image Sequence Path").
# Strongest word first: "EXR Path" beats "Source Folder" beats "Shoot Location".
PLATE_WORDS = ("exr", "plate", "path", "folder", "dir", "source", "location")


def _looks_like_path(value):
    value = (value or "").strip().strip("\"'")
    return bool(value) and ("/" in value or "\\" in value or value.lower().endswith(".exr"))


def map_columns(headers, rows=None):
    """{canonical key: header} for the headers that mean something to the
    ingest. With ``rows`` (dicts header -> text), a plate column picked by a
    word in its header must hold paths: "Shoot Location: Rooftop" or
    "Director: J. Smith" is never taken for the plate path."""
    found = {}
    for header in headers:
        key = normalise(header)
        for canonical, names in ALIASES.items():
            if key in names and canonical not in found:
                found[canonical] = header
    if "plate" not in found:
        taken = set(found.values())
        best = None
        for index, header in enumerate(headers):
            key = normalise(header)
            words = [i for i, w in enumerate(PLATE_WORDS) if w in key]
            if header in taken or not words:
                continue
            if key.startswith("dir") and not key.startswith("directory"):
                continue  # Director, Direction
            if rows is not None:
                values = [r.get(header, "") for r in rows if (r.get(header) or "").strip()]
                if not values or sum(map(_looks_like_path, values)) * 2 < len(values):
                    continue  # mostly not paths
            rank = (min(words), index)
            if best is None or rank < best[0]:
                best = (rank, header)
        if best:
            found["plate"] = best[1]
    return found


_RANGE_SUFFIX = re.compile(r"\s+-?\d+\s*-\s*-?\d+\s*$")       # "X.####.exr 1001-1100"
_BRACKETS = re.compile(r"\[(\d+)\s*-\s*\d+\]")                  # "X.[1001-1100].exr"


def clean_plate_path(text):
    """A plate path as people paste it into a sheet -> one find_sequences
    understands: quotes, file:// and a Nuke Read's frame range removed, a
    bracketed range turned into ####."""
    path = (text or "").strip()
    while len(path) > 1 and path[0] == path[-1] and path[0] in "\"'":
        path = path[1:-1].strip()
    if path.lower().startswith("file://"):
        path = path[7:]
    if not os.path.exists(path):
        path = _RANGE_SUFFIX.sub("", path)
        path = _BRACKETS.sub(lambda m: "#" * max(len(m.group(1)), 1), path)
    return path


def row_details(row, columns):
    """(fields, slate): the canonical fields of one row, and every column as a
    slate token (TOKEN_NAME -> text)."""
    fields = dict((k, row.get(h, "").strip()) for k, h in columns.items())
    # the columns the ingest itself reads are not slate extras: the plate's
    # source path must never print on a client slate, and Shot / Sequence /
    # frames come from ShotGrid and the files (the Sequence as conformed)
    used = set(columns.values())
    slate = {}
    for header, value in row.items():
        if header not in used:
            slate[token_name(header)] = value
    if fields.get("scope"):
        slate["SCOPE"] = fields["scope"]
    if fields.get("description"):
        slate["SHOT_DESCRIPTION"] = fields["description"]
    if fields.get("submitting_for"):
        slate["SUBMITTING_FOR"] = fields["submitting_for"]
    return fields, slate


def pick_sequence(sequences, shot):
    """The plate sequence for ``shot`` among those found at its Plate path:
    the only one, else the one whose file name holds the shot name."""
    if len(sequences) == 1:
        return sequences[0], None
    if not sequences:
        return None, "no EXR sequence at the Plate path"
    named = [s for s in sequences if shot and shot.lower() in s.head.lower()]
    if len(named) == 1:
        return named[0], None
    return None, "%d EXR sequences at the Plate path; give the file or a pattern" % len(sequences)


def parse_handles(text):
    if not text:
        return None
    try:
        return max(0, int(float(text)))
    except ValueError:
        return None


class SheetRow(object):
    """One row: what the panel needs to build a plan item."""

    def __init__(self, number, fields, slate):
        self.number = number            # row number as the spreadsheet shows it
        self.fields = fields
        self.slate = slate
        self.sequence = None            # ingest_scan.PlateSequence
        self.error = None


def load(path, find_sequences):
    """
    Read a shot sheet. ``find_sequences`` is ingest_scan.find_sequences.
    Returns (rows, problems): SheetRows with their plate found, and text
    lines for rows that cannot be used (missing Shot / Plate, no sequence).
    """
    headers, raw = read_sheet(path)
    columns = map_columns(headers, [row for _number, row in raw])
    missing = [k for k in ("shot", "plate") if k not in columns]
    if missing:
        raise ValueError("the sheet needs a %s column (found: %s)" % (
            " and a ".join(k.title() for k in missing), ", ".join(headers) or "nothing"))
    rows, problems = [], []
    for number, row in raw:
        fields, slate = row_details(row, columns)
        item = SheetRow(number, fields, slate)
        if not fields.get("shot") or not fields.get("plate"):
            problems.append("row %d: no %s" % (number, "Shot" if not fields.get("shot") else "Plate"))
            continue
        plate = os.path.expanduser(clean_plate_path(fields["plate"]))
        sequences, _skipped = find_sequences([plate])
        item.sequence, item.error = pick_sequence(sequences, fields["shot"])
        if item.sequence is None:
            problems.append("row %d (%s): %s - %s" % (number, fields["shot"], item.error, plate))
            continue
        rows.append(item)
    return rows, problems
