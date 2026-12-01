"""Import ICM Validation: ICM's validation messages (``<stem>_ICM_validation.csv``, written by the ICM Exchange
Ruby script next to the exchange tables) become rows of the model's Issues layer (``wwn_issues``, source 'icm').

No arcpy: the CSV and the exchange tables are read with the standard library and the positions come from the
GeoPackage (EPSG:7850) with sqlite3. ICM object ids are mapped back to the model:

* node            -> its ``wwn_nodes`` point;
* pump delivery node ``<ps_id>_DEL`` (not in wwn_nodes) -> the pump station's wet well node (else its point);
* conduit link ``<us_node>.<suffix>`` (``hw_conduit.tsv``) -> the middle of the WWNet conduit / rising main line,
  else the middle of its end nodes;
* pump link (``hw_pump.tsv``) -> the middle of its end nodes (the wet well when the delivery node has no point);
* sub-catchment -> its node (``subcatchment_id`` = ``node_id`` in the export);
* anything else -> a node with that id, else unresolved (stored without a point and listed).
"""
from __future__ import annotations

import csv
import math
import os
import re
import sqlite3
from datetime import datetime, timezone

from . import icm_export, shared

SOURCE = "icm"
SRS = 7850
REQUIRED_COLUMNS = ("type", "code", "object_type", "object_id", "field", "message")
CSV_SUFFIX = "_ICM_validation.csv"
_DELIVERY = re.compile("^(.+)" + re.escape(icm_export.DELIVERY_SUFFIX) + r"(?:_\d+)?$")


def _repair():
    return shared.core("repair")


# ------------------------------------------------------------------ the validation file

def read_validation_csv(path: str) -> list:
    """Rows of the ICM validation CSV as dicts with the REQUIRED_COLUMNS (blank cells = ''); raises ValueError
    naming the missing columns (or an empty file)."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header is None:
            raise ValueError(f"{os.path.basename(path)} is empty (no header line).")
        names = [h.strip().lower() for h in header]
        missing = [c for c in REQUIRED_COLUMNS if c not in names]
        if missing:
            raise ValueError(f"{os.path.basename(path)} lacks the column(s) {', '.join(missing)} (expected "
                             f"{','.join(REQUIRED_COLUMNS)}).")
        idx = {c: names.index(c) for c in REQUIRED_COLUMNS}
        rows = []
        for cells in reader:
            if not any(c.strip() for c in cells):
                continue
            rows.append({c: (cells[i].strip() if i < len(cells) else "") for c, i in idx.items()})
    return rows


def severity(icm_type: str) -> str:
    """ICM message type -> the Issues layer's error / warning / info."""
    t = (icm_type or "").strip().lower()
    return "error" if t == "error" else "warning" if t == "warning" else "info"


# ------------------------------------------------------------------ exchange folder tables

def _read_tsv(path: str) -> list:
    """Rows of a hw_*.tsv as dicts keyed by the field name (the ':kind' of the header cell dropped)."""
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        lines = fh.read().split("\n")
    if not lines or not lines[0]:
        return []
    names = [h.split(":", 1)[0] for h in lines[0].rstrip("\r").split("\t")]
    out = []
    for ln in lines[1:]:
        if not ln.strip("\r"):
            continue
        cells = ln.rstrip("\r").split("\t")
        out.append({n: (cells[i] if i < len(cells) else "") for i, n in enumerate(names)})
    return out


def link_index(exchange_folder: str) -> tuple:
    """({ICM link id: link dict}, [warnings]) from hw_conduit.tsv / hw_pump.tsv. A link dict has kind ('conduit' /
    'pump'), wwn_id (user_text_1), rising_main (bool), us, ds (node ids). Missing files mean no links."""
    links, warnings = {}, []
    for fname, kind in (("hw_conduit.tsv", "conduit"), ("hw_pump.tsv", "pump")):
        path = os.path.join(exchange_folder, fname)
        if not os.path.isfile(path):
            warnings.append(f"{fname} not found next to the validation file: ICM {kind} ids cannot be mapped to "
                            "the model.")
            continue
        for r in _read_tsv(path):
            lid = f"{r.get('us_node_id', '')}.{r.get('link_suffix', '')}"
            links[lid] = {"kind": kind, "wwn_id": r.get("user_text_1", ""), "us": r.get("us_node_id", ""),
                          "ds": r.get("ds_node_id", ""),
                          "rising_main": kind == "conduit" and r.get("user_text_2", "") == "rising_main"}
    return links, warnings


# ------------------------------------------------------------------ positions

def _mid_line(pts):
    """Point half way along a polyline (by length)."""
    if len(pts) == 1:
        return pts[0]
    seg = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])]
    half = sum(seg) / 2.0
    for (a, b), s in zip(zip(pts, pts[1:]), seg):
        if s > 0 and half <= s:
            f = half / s
            return (a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1]))
        half -= s
    return pts[-1]


def _mid(a, b):
    return ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)


class _Model:
    """Point lookups against the GeoPackage (read once)."""

    def __init__(self, gpkg_path: str):
        con = sqlite3.connect(f"file:{gpkg_path}?mode=ro", uri=True, timeout=15)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.nodes = {}
            for nid, blob in con.execute("SELECT node_id, geom FROM wwn_nodes"):
                pts = icm_export._gpkg_points(blob, 1)
                if pts:
                    self.nodes[nid] = pts[0]
            self.conduits = self._lines(con, "wwn_conduits", "conduit_id")
            self.mains = self._lines(con, "wwn_rising_mains", "rm_id") if "wwn_rising_mains" in tables else {}
            self.stations = {}
            if "wwn_pump_stations" in tables:
                for pid, ww, blob in con.execute("SELECT ps_id, wet_well_node_id, geom FROM wwn_pump_stations"):
                    pts = icm_export._gpkg_points(blob, 1)
                    self.stations[pid] = (ww, pts[0] if pts else None)
        finally:
            con.close()

    @staticmethod
    def _lines(con, table, key):
        out = {}
        for k, blob in con.execute(f"SELECT {key}, geom FROM {table}"):
            pts = icm_export._gpkg_points(blob, 2)
            if pts and len(pts) > 1:
                out[k] = pts
        return out

    def node_point(self, nid: str):
        """Point of a node id: wwn_nodes, or for a pump delivery node <ps>_DEL the wet well / station point."""
        if nid in self.nodes:
            return self.nodes[nid]
        m = _DELIVERY.match(nid or "")
        if m and m.group(1) in self.stations:
            ww, pt = self.stations[m.group(1)]
            return self.nodes.get(ww) or pt
        return None


def _norm_type(object_type: str) -> str:
    t = (object_type or "").strip().lower()
    if t.startswith("hw_"):
        t = t[3:]
    t = t.replace(" ", "").replace("_", "")
    for key in ("subcatchment", "conduit", "pump", "node"):
        if t.startswith(key):
            return key
    return t


def _place(model: _Model, links: dict, sub_nodes: dict, otype: str, oid: str):
    """(point or None, WWNet id or '') of one validation row."""
    kind = _norm_type(otype)
    link = links.get(oid)
    if link is not None and kind not in ("node", "subcatchment"):
        wid = link["wwn_id"]
        pt = None
        if link["kind"] == "conduit":
            line = (model.mains.get(wid) or model.conduits.get(wid)) if link["rising_main"] \
                else (model.conduits.get(wid) or model.mains.get(wid))
            if line:
                pt = _mid_line(line)
        a, b = model.node_point(link["us"]), model.node_point(link["ds"])
        if pt is None:
            pt = _mid(a, b) if a and b else (a or b)
        return pt, wid
    if kind == "subcatchment":
        pt = model.node_point(sub_nodes.get(oid, oid))
        if pt:
            return pt, ""
    pt = model.node_point(oid)
    return (pt, "") if pt else (None, "")


def resolve(rows: list, gpkg_path: str, exchange_folder: str) -> tuple:
    """(issues, unresolved): one issue dict per validation row (severity, code, object_type, object_id, message,
    x, y; x / y None when the object is not found); `unresolved` = the issues without a point."""
    model = _Model(gpkg_path)
    links, _ = link_index(exchange_folder)
    sub_nodes = {r.get("subcatchment_id", ""): r.get("node_id", "")
                 for r in _read_tsv(os.path.join(exchange_folder, "hw_subcatchment.tsv"))}
    issues, unresolved = [], []
    for r in rows:
        pt, wid = _place(model, links, sub_nodes, r["object_type"], r["object_id"])
        msg = r["message"] + (f" (field {r['field']})" if r["field"] else "") + (f" [WWNet {wid}]" if wid else "")
        issue = {"severity": severity(r["type"]), "code": r["code"], "object_type": r["object_type"],
                 "object_id": r["object_id"], "message": msg,
                 "x": pt[0] if pt else None, "y": pt[1] if pt else None}
        issues.append(issue)
        if pt is None:
            unresolved.append(issue)
    return issues, unresolved


# ------------------------------------------------------------------ the Issues layer

def store(gpkg_path: str, issues: list, run_at: str | None = None) -> int:
    """Replace the 'icm' rows of wwn_issues (other sources untouched) in one transaction; returns the row count."""
    run_at = run_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    point = _repair().point_blob
    con = sqlite3.connect(gpkg_path, timeout=15)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM wwn_issues WHERE source=?", (SOURCE,))
        for i in issues:
            g = point((i["x"], i["y"]), SRS) if i.get("x") is not None and i.get("y") is not None else None
            con.execute("INSERT INTO wwn_issues (run_at, severity, code, object_type, object_id, clause, message, "
                        "source, geom) VALUES (?,?,?,?,?,NULL,?,?,?)",
                        (run_at, i["severity"], i["code"], i["object_type"], i["object_id"], i["message"],
                         SOURCE, g))
        con.execute("UPDATE gpkg_contents SET last_change=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                    "WHERE table_name='wwn_issues'")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return len(issues)
