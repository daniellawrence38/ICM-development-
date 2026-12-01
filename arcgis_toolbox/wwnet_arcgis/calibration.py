"""Pump run time calibration (phase 1; pure Python, no arcpy).

Over a dry day the wet well ends where it started, so the pumped volume equals the inflow volume:
measured inflow (L/s) = run hours per day x duty pump rate / 24, whatever the diurnal pattern (the pattern only
decides WHEN the pumps run). Per pump station this module

* builds the station catchments from the model (``catchments``): local catchment (every node whose gravity flow
  reaches the wet well), downstream station (the next wet well reached from the discharge node), modelled local
  ADWF L, total inflow T = L + upstream stations' T, modelled run hours 24 T / Q;
* compares measured daily run hours (``calibrate``): measured pumped flow M = hours x Q / 24, local measured
  LM = M - upstream measured, flow factor k = LM / L for the station's LOCAL catchment;
* reads the user's measured file and writes the template (``read_measured`` / ``set_measured`` for the model table, ``read_file`` / ``write_template`` for CSV / XLSX) and the result
  table ``wwn_ps_calibration`` (``write_result``).

The node ADWF is the one Export To ICM uses (``icm_export.build`` sub-catchment rows), so the numbers match the
export and the engine exactly."""
from __future__ import annotations

import csv
import sqlite3
from collections import deque
from datetime import datetime, timezone

from . import icm_export, pump_register, shared, xlsx

TABLE = "wwn_ps_calibration"
TITLE = "Pump station calibration"
SRS_DEFAULT = 7850
RATE_SOURCE_MODEL = "model (register design flow)"
RATE_SOURCE_MEASURED = "measured"
DEFAULT_OPTS = {"factor_min": 0.6, "factor_max": 1.5, "high_hours": 20.0}

# flags that stop a factor being applied to the model (node_factors) unless asked
RATE_FLAGS = ("NO_PUMP_RATE", "RATE_FROM_CURVE_UNKNOWN")
UNSAFE_FLAGS = ("FACTOR_OUT_OF_RANGE", "HIGH_RUN_HOURS")

DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
  fid INTEGER PRIMARY KEY AUTOINCREMENT, geom POINT,
  ps_id TEXT NOT NULL UNIQUE, downstream_ps TEXT, upstream_ps TEXT, local_nodes INTEGER,
  modelled_local_lps REAL, modelled_total_lps REAL, pump_rate_lps REAL, rate_source TEXT,
  modelled_hours REAL, measured_hours REAL, measured_days INTEGER, measured_lps REAL,
  upstream_measured_lps REAL, local_measured_lps REAL, factor REAL, band TEXT, flags TEXT, run_at TEXT)"""


def _repair():
    return shared.core("repair")


def _opts(opts) -> dict:
    out = dict(DEFAULT_OPTS)
    if opts:
        src = opts if isinstance(opts, dict) else vars(opts)
        out.update({k: v for k, v in src.items() if k in out and v is not None})
    return out


def _r(v, nd=4):
    return None if v is None else round(float(v), nd)


# ------------------------------------------------------------------ the model

def _read(gpkg_path: str):
    con = sqlite3.connect(f"file:{gpkg_path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        stations = [dict(zip(("ps_id", "wet_well", "discharge", "rm", "rate", "duty", "status"), r)) for r in
                    con.execute("SELECT ps_id, wet_well_node_id, discharge_node_id, rising_main_id, pump_rate_lps, "
                                "duty_config, status FROM wwn_pump_stations "
                                "WHERE status IS NULL OR status <> 'abandoned' ORDER BY ps_id")] \
            if "wwn_pump_stations" in tables else []
        mains = con.execute("SELECT rm_id, ps_id, discharge_node_id FROM wwn_rising_mains "
                            "WHERE status IS NULL OR status <> 'abandoned' ORDER BY rm_id").fetchall() \
            if "wwn_rising_mains" in tables else []
        conduits = con.execute("SELECT conduit_id, us_node_id, ds_node_id, notes FROM wwn_conduits "
                               "WHERE status IS NULL OR status <> 'abandoned' ORDER BY conduit_id").fetchall()
        curves = {r[0] for r in con.execute("SELECT DISTINCT ps_id FROM wwn_pumps WHERE curve_json IS NOT NULL "
                                            "AND curve_json NOT IN ('', '[]', 'null')")} \
            if "wwn_pumps" in tables else set()
    finally:
        con.close()
    return stations, mains, conduits, curves


def _bfs(start, adj) -> list:
    """Nodes reachable from `start` (inclusive) over `adj`, in breadth-first order."""
    seen, order, q = {start}, [], deque([start])
    while q:
        n = q.popleft()
        order.append(n)
        for m in adj.get(n, ()):
            if m not in seen:
                seen.add(m)
                q.append(m)
    return order


def catchments(gpkg_path: str) -> dict:
    """Station catchments of the model. Returns {'stations': {ps_id: row}, 'order': [ps_id (upstream first)],
    'not_pumped': {'count', 'adwf_lps', 'nodes'}, 'node_adwf': {node: L/s}, 'warnings': [str]}.
    A station row holds: ps_id, wet_well, discharge_node, downstream, upstream (list), local_nodes (list),
    local_lps (L), total_lps (T), rate_lps (Q), hours (H), flags."""
    stations, mains, conduits, curves = _read(gpkg_path)
    data = icm_export.build(gpkg_path)
    warnings = []
    node_adwf = {}
    for r in data.get("subcatchments", []):
        node_adwf[r["node_id"]] = node_adwf.get(r["node_id"], 0.0) + float(r["wwn_adwf_lps"] or 0.0)

    fwd, rev = {}, {}
    nodes_all = set(node_adwf)
    for _cid, us, ds, notes in conduits:
        nodes_all.update((us, ds))
        if icm_export.OVERFLOW_NOTE in (notes or ""):
            continue                                    # overflow pipes carry flow only when pumps fail
        fwd.setdefault(us, []).append(ds)
        rev.setdefault(ds, []).append(us)

    rm_by_id = {m[0]: m[2] for m in mains}
    rm_by_ps = {}
    for rm_id, ps, dn in mains:
        if ps and ps not in rm_by_ps:
            rm_by_ps[ps] = dn
    rows = {}
    for st in stations:
        pid = st["ps_id"]
        discharge = st["discharge"] or rm_by_id.get(st["rm"]) or rm_by_ps.get(pid)
        flags = []
        rate = st["rate"] if st["rate"] and st["rate"] > 0 else None
        if rate is None:
            flags.append("RATE_FROM_CURVE_UNKNOWN" if pid in curves else "NO_PUMP_RATE")
        if not st["wet_well"]:
            flags.append("NO_WET_WELL")
        if not discharge:
            flags.append("NO_DISCHARGE")
        rows[pid] = {"ps_id": pid, "wet_well": st["wet_well"], "discharge_node": discharge, "downstream": None,
                     "upstream": [], "local_nodes": [], "local_lps": 0.0, "total_lps": 0.0, "rate_lps": rate,
                     "hours": None, "flags": flags}

    # local catchments (first station by sorted ps_id keeps a shared node)
    owner = {}
    for pid in sorted(rows):
        ww = rows[pid]["wet_well"]
        if not ww:
            continue
        shared_nodes = []
        for n in _bfs(ww, rev):
            if n in owner:
                shared_nodes.append(n)
            else:
                owner[n] = pid
                rows[pid]["local_nodes"].append(n)
        if shared_nodes:
            others = sorted({owner[n] for n in shared_nodes})
            warnings.append(f"{pid}: {len(shared_nodes)} node(s) also drain to {', '.join(others)} (split flow); "
                            "kept in the first by station ID: " + ", ".join(sorted(shared_nodes)[:10])
                            + (" ..." if len(shared_nodes) > 10 else ""))
    for r in rows.values():
        r["local_lps"] = sum(node_adwf.get(n, 0.0) for n in r["local_nodes"])
    unpumped = [n for n in node_adwf if n not in owner]

    # downstream stations
    ww_of = {r["wet_well"]: pid for pid, r in rows.items() if r["wet_well"]}
    for pid, r in rows.items():
        start = r["discharge_node"]
        if not start:
            continue
        for n in _bfs(start, fwd):
            other = ww_of.get(n)
            if other is not None and other != pid:
                r["downstream"] = other
                rows[other]["upstream"].append(pid)
                break
    for r in rows.values():
        r["upstream"].sort()

    # topological order (upstream first); stations left over are in a cycle
    waiting = {pid: len(r["upstream"]) for pid, r in rows.items()}
    ready = deque(sorted(p for p, k in waiting.items() if k == 0))
    order = []
    while ready:
        pid = ready.popleft()
        order.append(pid)
        d = rows[pid]["downstream"]
        if d is not None:
            waiting[d] -= 1
            if waiting[d] == 0:
                ready.append(d)
    cyc = sorted(p for p in rows if p not in order)
    if cyc:
        warnings.append("Pump station cycle (stations pump into each other): " + ", ".join(cyc)
                        + ". Their upstream inflow is not summed; check the discharge nodes.")
        for p in cyc:
            rows[p]["flags"].append("CYCLE")
        order.extend(cyc)
    for pid in order:
        r = rows[pid]
        r["total_lps"] = r["local_lps"] + sum(rows[u]["total_lps"] for u in r["upstream"] if u not in cyc)
        q = r["rate_lps"]
        if q:
            r["hours"] = 24.0 * r["total_lps"] / q
            if r["total_lps"] > q:
                r["flags"].append("OVER_CAPACITY")
    return {"stations": rows, "order": order, "node_adwf": node_adwf, "warnings": warnings,
            "not_pumped": {"count": len(unpumped), "adwf_lps": sum(node_adwf[n] for n in unpumped),
                           "nodes": sorted(unpumped)},
            "node_total": len(nodes_all)}


# ------------------------------------------------------------------ calibration

def calibrate(cat: dict, measured: dict, opts=None) -> dict:
    """Compare measured daily run hours with the model. `measured` = {ps_id: {'hours', 'rate_lps' (optional,
    overrides the model's), 'days' (optional)}}. Returns {'rows': [...], 'summary': {...}, 'warnings': [...],
    'unmatched': [ps_id]}; a row's factor is None when it cannot be computed."""
    o = _opts(opts)
    st = cat["stations"]
    warnings = list(cat.get("warnings", []))
    unmatched = sorted(p for p in measured if p not in st)
    if unmatched:
        warnings.append("Measured station(s) not in the model: " + ", ".join(unmatched))

    meas = {}                                        # M per station with data and a rate
    info = {}
    for pid, r in st.items():
        m = measured.get(pid)
        rate, src = r["rate_lps"], RATE_SOURCE_MODEL
        if m and m.get("rate_lps"):
            rate, src = float(m["rate_lps"]), RATE_SOURCE_MEASURED
        info[pid] = {"rate": rate, "src": src if rate else "", "m": m}
        if m and m.get("hours") is not None and rate:
            meas[pid] = float(m["hours"]) * rate / 24.0

    rows = []
    for pid in cat["order"]:
        r = st[pid]
        m, rate, src = info[pid]["m"], info[pid]["rate"], info[pid]["src"]
        own_rate = bool(m and m.get("rate_lps"))
        flags = [f for f in r["flags"] if f != "OVER_CAPACITY" and not (own_rate and f in RATE_FLAGS)]
        if rate and r["total_lps"] > rate:
            flags.append("OVER_CAPACITY")
        hours = m.get("hours") if m else None
        row = {"ps_id": pid, "downstream_ps": r["downstream"], "upstream_ps": ", ".join(r["upstream"]),
               "local_nodes": len(r["local_nodes"]), "modelled_local_lps": _r(r["local_lps"]),
               "modelled_total_lps": _r(r["total_lps"]), "pump_rate_lps": _r(rate), "rate_source": src or None,
               "modelled_hours": _r(24.0 * r["total_lps"] / rate, 3) if rate else None,
               "measured_hours": hours, "measured_days": (m or {}).get("days"), "measured_lps": None,
               "upstream_measured_lps": None, "local_measured_lps": None, "factor": None, "flags": flags}
        if hours is None:
            flags.append("NO_DATA")
        elif rate:
            mt = meas[pid]
            row["measured_lps"] = _r(mt)
            up = 0.0
            for u in r["upstream"]:
                if u in meas:
                    up += meas[u]
                else:
                    up += st[u]["total_lps"]
                    if "UPSTREAM_MODELLED" not in flags:
                        flags.append("UPSTREAM_MODELLED")
            lm = mt - up
            row["upstream_measured_lps"] = _r(up)
            row["local_measured_lps"] = _r(lm)
            if hours >= o["high_hours"]:
                flags.append("HIGH_RUN_HOURS")
            if lm <= 0:
                flags.append("NEGATIVE_LOCAL")
            elif r["local_lps"] <= 0:
                flags.append("NO_LOCAL_LOAD")
            else:
                k = lm / r["local_lps"]
                row["factor"] = round(k, 4)
                if k < o["factor_min"] or k > o["factor_max"]:
                    flags.append("FACTOR_OUT_OF_RANGE")
        row["band"] = band(row)
        rows.append(row)

    done = [x for x in rows if x["factor"] is not None]
    lm = sum(x["local_measured_lps"] for x in done)
    lmod = sum(x["modelled_local_lps"] for x in done)
    summary = {"stations": len(rows), "with_data": sum(1 for x in rows if x["measured_hours"] is not None),
               "with_factor": len(done), "flagged": sum(1 for x in rows if x["flags"] and x["flags"] != ["NO_DATA"]),
               "modelled_local_lps": lmod, "measured_local_lps": lm,
               "overall_factor": (lm / lmod) if lmod > 0 else None, "unmatched": unmatched,
               "not_pumped_count": cat["not_pumped"]["count"], "not_pumped_lps": cat["not_pumped"]["adwf_lps"]}
    for x in rows:
        x["flags"] = ", ".join(x["flags"])
    return {"rows": rows, "summary": summary, "warnings": warnings, "unmatched": unmatched}


def band(row: dict) -> str:
    """Map class of a result row (for the layer's symbology)."""
    flags = row["flags"] if isinstance(row["flags"], list) else [f for f in (row["flags"] or "").split(", ") if f]
    if row.get("factor") is None:
        return "no data" if "NO_DATA" in flags else "not computed"
    if any(f in flags for f in ("NEGATIVE_LOCAL", "FACTOR_OUT_OF_RANGE", "HIGH_RUN_HOURS")):
        return "flagged"
    k = row["factor"]
    return "below 0.9" if k < 0.9 else "above 1.1" if k > 1.1 else "0.9 to 1.1"


def node_factors(cat: dict, result: dict, include_flagged: bool = False) -> dict:
    """{node_id: k} for nodes in calibrated local catchments (nodes elsewhere are absent = 1.0). Stations flagged
    FACTOR_OUT_OF_RANGE / HIGH_RUN_HOURS are left out unless `include_flagged`."""
    out = {}
    for row in result["rows"]:
        if row["factor"] is None:
            continue
        if not include_flagged and any(f in row["flags"] for f in UNSAFE_FLAGS):
            continue
        for n in cat["stations"][row["ps_id"]]["local_nodes"]:
            out[n] = row["factor"]
    return out


# ------------------------------------------------------------------ messages

def lines(cat: dict, result: dict | None = None, only: str | None = None) -> list:
    """[(is_warning, text)] one line per station, as 'S0037310: modelled 6.2 h/day (14.1 L/s in incl. 3.0 from
    S0030035), measured 7.4 h/day -> local 12.9 vs modelled 11.1 L/s, factor 1.16' (+ flags)."""
    st = cat["stations"]
    byid = {x["ps_id"]: x for x in result["rows"]} if result else {}
    out = []
    for pid in cat["order"]:
        if only and pid != only:
            continue
        r = st[pid]
        mh = f"{r['hours']:.1f} h/day" if r["hours"] is not None else "n/a h/day (no pump rate)"
        inc = "".join(f", {st[u]['total_lps']:.1f} from {u}" for u in r["upstream"])
        inc = " incl." + inc[1:] if inc else ""
        text = f"{pid}: modelled {mh} ({r['total_lps']:.1f} L/s in{inc})"
        flags = list(r["flags"])
        x = byid.get(pid)
        if x:
            flags = x["flags"].split(", ") if x["flags"] else []
            if x["measured_hours"] is None:
                text += ", no measured data"
            else:
                text += f", measured {x['measured_hours']:.1f} h/day"
                if x["local_measured_lps"] is not None:
                    text += f" -> local {x['local_measured_lps']:.1f} vs modelled {x['modelled_local_lps']:.1f} L/s"
                    text += f", factor {x['factor']:.2f}" if x["factor"] is not None else ", no factor"
                else:
                    text += ", no pump rate: no factor"
        if flags:
            text += " [" + ", ".join(flags) + "]"
        warn = bool([f for f in flags if f not in ("NO_DATA", "UPSTREAM_MODELLED")])
        out.append((warn and x is not None, text))
    return out


def summary_lines(result: dict) -> list:
    s = result["summary"]
    out = [f"{s['stations']} station(s): {s['with_data']} with measured data, {s['with_factor']} with a flow factor, "
           f"{s['flagged']} flagged."]
    if s["overall_factor"] is not None:
        out.append(f"Calibrated local catchments: measured {s['measured_local_lps']:.1f} L/s vs modelled "
                   f"{s['modelled_local_lps']:.1f} L/s, overall factor {s['overall_factor']:.2f}.")
    if s["unmatched"]:
        out.append("Measured IDs not in the model: " + ", ".join(s["unmatched"]))
    if s["not_pumped_count"]:
        out.append(f"Not pumped (no station downstream): {s['not_pumped_count']} loaded node(s), "
                   f"{s['not_pumped_lps']:.2f} L/s ADWF.")
    return out


# ------------------------------------------------------------------ measured input (the model table)

RUN_HOURS_TABLE = "wwn_ps_run_hours"
RUN_HOURS_TITLE = "Pump run hours (measured)"
RUN_HOURS_DDL = f"""CREATE TABLE IF NOT EXISTS {RUN_HOURS_TABLE} (
  ps_id TEXT PRIMARY KEY, run_hours_per_day REAL NOT NULL, pump_rate_lps REAL, notes TEXT, entered_at TEXT)"""


def read_measured(gpkg_path: str) -> dict:
    """{ps_id: {'hours', 'rate_lps', 'notes', 'entered_at'}} from wwn_ps_run_hours ({} when the table is absent)."""
    con = sqlite3.connect(f"file:{gpkg_path}?mode=ro", uri=True)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (RUN_HOURS_TABLE,)).fetchone():
            return {}
        return {r[0]: {"hours": r[1], "rate_lps": r[2], "notes": r[3], "entered_at": r[4]} for r in con.execute(
            f"SELECT ps_id, run_hours_per_day, pump_rate_lps, notes, entered_at FROM {RUN_HOURS_TABLE} "
            "ORDER BY ps_id")}
    finally:
        con.close()


def _ensure_run_hours(con):
    con.execute(RUN_HOURS_DDL)
    con.execute("INSERT OR IGNORE INTO gpkg_contents (table_name, data_type, identifier, description, srs_id) "
                "VALUES (?, 'attributes', ?, 'Measured typical dry-day pump run hours per station (Set Pump Run "
                "Hours); read by Calibrate Pump Run Times', NULL)", (RUN_HOURS_TABLE, RUN_HOURS_TITLE))


def set_measured(gpkg_path: str, ps_id: str, hours, rate_lps=None, notes=None) -> dict:
    """Add or replace the measured run hours of a station. ValueError for an unknown station, hours outside
    0 < h <= 24 or a rate <= 0."""
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        raise ValueError("Run hours per day must be a number.") from None
    if not 0 < hours <= 24:
        raise ValueError(f"Run hours per day must be above 0 and at most 24 (got {hours:g}).")
    if rate_lps is not None:
        rate_lps = float(rate_lps)
        if not rate_lps > 0:
            raise ValueError(f"The measured pump rate must be above 0 L/s (got {rate_lps:g}).")
    run_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    con = sqlite3.connect(gpkg_path, timeout=15)
    try:
        if not con.execute("SELECT 1 FROM wwn_pump_stations WHERE ps_id=?", (ps_id,)).fetchone():
            raise ValueError(f"Pump station {ps_id!r} is not in the model.")
        con.execute("BEGIN IMMEDIATE")
        _ensure_run_hours(con)
        con.execute(f"INSERT OR REPLACE INTO {RUN_HOURS_TABLE} (ps_id, run_hours_per_day, pump_rate_lps, notes, "
                    "entered_at) VALUES (?,?,?,?,?)", (ps_id, hours, rate_lps, (notes or None), run_at))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"hours": hours, "rate_lps": rate_lps, "notes": notes or None, "entered_at": run_at}


def clear_measured(gpkg_path: str, ps_id: str) -> bool:
    """Remove a station's entry; True when there was one."""
    con = sqlite3.connect(gpkg_path, timeout=15)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (RUN_HOURS_TABLE,)).fetchone():
            return False
        n = con.execute(f"DELETE FROM {RUN_HOURS_TABLE} WHERE ps_id=?", (ps_id,)).rowcount
        con.commit()
        return n > 0
    finally:
        con.close()


# ------------------------------------------------------------------ measured input (CSV / XLSX file)

_ALIASES = {"ps_id": ("ps_id", "psid", "station", "station_id", "pump_station", "ps"),
            "hours": ("run_hours_per_day", "run_hours", "hours_per_day", "hours", "run_hours_day"),
            "rate": ("pump_rate_lps", "rate_lps", "pump_rate", "rate"),
            "days": ("days", "n_days", "num_days")}


def _hdr(v) -> str:
    return "_".join(str(v or "").strip().lower().replace("/", " ").split())


def read_file(path: str) -> tuple:
    """(measured {ps_id: {'hours', 'rate_lps', 'days'}}, warnings). CSV or XLSX (first sheet); the header row has
    ps_id, run_hours_per_day and optional pump_rate_lps, days (case-insensitive). Rows without hours are skipped;
    text values with a leading ' are accepted."""
    warnings = []
    if str(path).lower().endswith((".xlsx", ".xlsm")):
        sheet = xlsx.sheet_names(path)[0]
        raw = [{xlsx.col_index(c) - 1: v for c, v in cells.items()} for _n, cells in xlsx.read_sheet(path, sheet)]
        width = max((max(d) for d in raw if d), default=-1) + 1
        table = [[d.get(i) for i in range(width)] for d in raw if d]
    else:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            table = [row for row in csv.reader(fh) if any(c.strip() for c in row)]
    if not table:
        raise ValueError(f"{path}: the file is empty.")
    head = [_hdr(c) for c in table[0]]
    col = {}
    for key, names in _ALIASES.items():
        for i, h in enumerate(head):
            if h in names:
                col[key] = i
                break
    if "ps_id" not in col or "hours" not in col:
        raise ValueError(f"{path}: the header row needs the columns ps_id and run_hours_per_day (found: "
                         f"{', '.join(c for c in head if c) or 'none'}).")
    out = {}
    for n, row in enumerate(table[1:], 2):
        def cell(key):
            i = col.get(key)
            return row[i] if i is not None and i < len(row) else None
        pid = pump_register._clean_text(str(cell("ps_id") or ""))
        if not pid:
            continue
        hours = pump_register._number(cell("hours"))
        if hours is None:
            if str(cell("hours") or "").strip():
                warnings.append(f"Row {n} ({pid}): run hours {cell('hours')!r} is not a number; skipped.")
            continue
        if hours < 0 or hours > 24:
            warnings.append(f"Row {n} ({pid}): run hours {hours:g} is outside 0 to 24 per day; skipped.")
            continue
        rate = pump_register._number(cell("rate"))
        days = pump_register._number(cell("days"))
        if pid in out:
            warnings.append(f"Row {n}: {pid} appears more than once; the last row is used.")
        out[pid] = {"hours": hours, "rate_lps": rate if rate and rate > 0 else None,
                    "days": int(days) if days is not None else None}
    return out, warnings


def match_ids(measured: dict, cat: dict) -> dict:
    """Measured ids re-keyed to the model's station ids (case-insensitive; the SAP sub-location suffix after a
    hyphen, 'S0037310-001', is dropped when that matches). Unmatched ids keep their own spelling."""
    upper = {p.upper(): p for p in cat["stations"]}
    out = {}
    for pid, m in measured.items():
        key = pid.upper()
        out[upper.get(key) or upper.get(key.split("-")[0]) or pid] = m
    return out


def write_template(path: str, cat: dict) -> int:
    """CSV for the user to fill: every station with its modelled hours (reference) and blank measured columns."""
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ps_id", "modelled_hours", "model_pump_rate_lps", "run_hours_per_day", "pump_rate_lps", "days"])
        for pid in sorted(cat["stations"]):
            r = cat["stations"][pid]
            w.writerow([pid, "" if r["hours"] is None else f"{r['hours']:.2f}",
                        "" if r["rate_lps"] is None else f"{r['rate_lps']:g}", "", "", ""])
            n += 1
    return n


# ------------------------------------------------------------------ the result table

COLUMNS = ("ps_id", "downstream_ps", "upstream_ps", "local_nodes", "modelled_local_lps", "modelled_total_lps",
           "pump_rate_lps", "rate_source", "modelled_hours", "measured_hours", "measured_days", "measured_lps",
           "upstream_measured_lps", "local_measured_lps", "factor", "band", "flags")


def write_result(gpkg_path: str, rows: list, run_at: str | None = None) -> int:
    """Rewrite `wwn_ps_calibration` (a point per station, geometry copied from wwn_pump_stations). One
    transaction; returns the rows written."""
    run_at = run_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    decode = _repair().decode_blob
    con = sqlite3.connect(gpkg_path, timeout=15)
    try:
        con.execute("BEGIN IMMEDIATE")
        geoms = dict(con.execute("SELECT ps_id, geom FROM wwn_pump_stations"))
        srs = con.execute("SELECT srs_id FROM gpkg_geometry_columns WHERE table_name='wwn_pump_stations'").fetchone()
        srs = srs[0] if srs else SRS_DEFAULT
        con.execute(DDL)
        con.execute("INSERT OR IGNORE INTO gpkg_contents (table_name, data_type, identifier, description, srs_id) "
                    "VALUES (?, 'features', ?, 'Pump run time calibration: modelled vs measured run hours and the "
                    "local catchment flow factor per pump station (Calibrate Pump Run Times; rewritten each run)', ?)",
                    (TABLE, TITLE, srs))
        con.execute("INSERT OR IGNORE INTO gpkg_geometry_columns (table_name, column_name, geometry_type_name, "
                    "srs_id, z, m) VALUES (?, 'geom', 'POINT', ?, 0, 0)", (TABLE, srs))
        con.execute(f"DELETE FROM {TABLE}")
        xs, ys = [], []
        cols = ", ".join(("geom",) + COLUMNS + ("run_at",))
        marks = ", ".join("?" * (len(COLUMNS) + 2))
        for r in rows:
            g = geoms.get(r["ps_id"])
            d = decode(g) if g else None
            if d and d[0] == "point":
                xs.append(d[1][0])
                ys.append(d[1][1])
            vals = [r["flags"] if k == "flags" else r.get(k) for k in COLUMNS]
            con.execute(f"INSERT INTO {TABLE} ({cols}) VALUES ({marks})", [g, *vals, run_at])
        box = (min(xs), min(ys), max(xs), max(ys)) if xs else (None, None, None, None)
        con.execute("UPDATE gpkg_contents SET min_x=?, min_y=?, max_x=?, max_y=?, "
                    "last_change=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE table_name=?", (*box, TABLE))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return len(rows)
