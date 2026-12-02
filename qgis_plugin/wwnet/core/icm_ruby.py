"""InfoWorks ICM 2024.5 UI Ruby import package for a WWNet model.

Writes TSV tables of a proposed sewer network (nodes, gravity sewers, rising mains, pumps and foul sub-catchments)
plus a Ruby script that the user runs inside ICM (Network > Run Ruby Script) on the open network. The script creates
the objects in a NEW SCENARIO and connects them to existing node ids. No ICM Exchange is needed. A probe script
checks the unconfirmed parts of the ICM Ruby API (enum spellings, units, sub-catchment boundaries) without ever
committing anything.

Pure standard library (sqlite3, struct, math, json); also shipped to the ArcGIS toolbox.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import struct

# ----------------------------------------------------------------------------------------------- constants
SYSTEM_TYPE = "foul"
DELIVERY_SUFFIX = "_DEL"
DELIVERY_OFFSET_M = 1.0
MIN_CONDUIT_LENGTH_M = 1.0
DEFAULT_KS_MM = 1.0
NOMINAL_AREA_HA = 0.01
SUFFIX_CHARS = "123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
LU_PREFIX = "LU-"
LAND_USE_CATCHMENTS = "wwn_land_use_catchments"
ICM_NODE_TYPE = {"ac": "Manhole", "drop_ac": "Manhole", "ms": "Manhole", "wet_well": "Manhole",
                 "io_end": "Manhole", "junction": "Break", "is_end": "Break", "outfall": "Outfall"}

NODE_COLUMNS = ["node_id", "node_type", "system_type", "ground_level", "flood_level", "flood_type", "chamber_floor",
                "chamber_area", "shaft_area", "x", "y", "user_text_1", "user_text_2", "user_text_3", "notes",
                "exists_ok"]
CONDUIT_COLUMNS = ["us_node_id", "link_suffix", "ds_node_id", "system_type", "us_invert", "ds_invert",
                   "conduit_length", "conduit_shape", "conduit_width", "conduit_height", "solution_model",
                   "us_headloss_type", "ds_headloss_type", "roughness_type", "bottom_roughness_CW",
                   "top_roughness_CW", "bottom_roughness_HW", "top_roughness_HW", "point_array", "user_text_1",
                   "user_text_2", "user_text_3", "notes", "exists_ok"]
PUMP_COLUMNS = ["us_node_id", "link_suffix", "ds_node_id", "system_type", "link_type", "switch_on_level",
                "switch_off_level", "discharge", "point_array", "user_text_1", "user_text_2", "user_text_3", "notes",
                "exists_ok"]
SUBCATCHMENT_COLUMNS = ["subcatchment_id", "node_id", "system_type", "total_area", "contributing_area",
                        "connectivity", "population", "wastewater_profile", "trade_flow", "trade_profile",
                        "additional_foul_flow", "x", "y", "boundary_array", "user_text_1", "user_text_2",
                        "user_text_3", "notes"]
TABLE_COLUMNS = {"nodes": NODE_COLUMNS, "conduits": CONDUIT_COLUMNS, "pumps": PUMP_COLUMNS,
                 "subcatchments": SUBCATCHMENT_COLUMNS}
FILE_NAMES = {"nodes": "nodes.tsv", "conduits": "conduits.tsv", "pumps": "pumps.tsv",
              "subcatchments": "subcatchments.tsv"}
# Numeric fields the import script converts with to_f x FACTORS[field] (the integer ones with to_i).
NUMERIC_FIELDS = ["ground_level", "flood_level", "chamber_floor", "chamber_area", "shaft_area", "x", "y", "us_invert",
                  "ds_invert", "conduit_length", "conduit_width", "conduit_height", "bottom_roughness_CW",
                  "top_roughness_CW", "bottom_roughness_HW", "top_roughness_HW", "switch_on_level",
                  "switch_off_level", "discharge", "total_area", "contributing_area", "connectivity", "population",
                  "trade_flow", "additional_foul_flow"]
INTEGER_FIELDS = ["wastewater_profile", "trade_profile"]
# Default unit factors: values in the TSV are WWNet units (flow L/s, lengths / levels m, widths mm, areas ha).
DEFAULT_FACTORS = [("discharge", 0.001), ("trade_flow", 0.001), ("additional_foul_flow", 0.001),
                   ("base_flow", 0.001), ("conduit_width", 1.0), ("conduit_height", 1.0), ("conduit_length", 1.0),
                   ("us_invert", 1.0), ("ds_invert", 1.0), ("ground_level", 1.0), ("chamber_floor", 1.0),
                   ("total_area", 1.0), ("contributing_area", 1.0), ("population", 1.0)]
# Every enum spelling the script writes: field -> [(WWNet / TSV value, ICM spelling)].
DEFAULT_ENUMS = [
    ("node_type", [("Manhole", "Manhole"), ("Break", "Break"), ("Outfall", "Outfall")]),
    ("flood_type", [("Sealed", "Sealed")]),
    ("system_type", [("foul", "foul")]),
    ("conduit_shape", [("CIRC", "CIRC")]),
    ("roughness_type", [("CW", "CW"), ("HW", "HW")]),
    ("solution_model", [("Full", "Full"), ("ForceMain", "ForceMain")]),
    ("us_headloss_type", [("Normal", "Normal"), ("None", "None")]),
    ("ds_headloss_type", [("Normal", "Normal"), ("None", "None")]),
    ("link_type", [("Fixpmp", "Fixpmp")]),
]


# ----------------------------------------------------------------------------------------------- geometry
_ENV_BYTES = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}


def _parse(buf, pos):
    """WKB geometry at pos -> (kind, value, new_pos); kinds point / line / polygon / multi."""
    e = "<" if buf[pos] == 1 else ">"
    ty = struct.unpack_from(e + "I", buf, pos + 1)[0]
    pos += 5
    base = ty % 1000
    zm = ty // 1000
    dims = 2 + (1 if zm in (1, 3) else 0) + (1 if zm in (2, 3) else 0)

    def pt(p):
        v = struct.unpack_from(e + f"{dims}d", buf, p)
        return (v[0], v[1]), p + 8 * dims

    def ring(p):
        n = struct.unpack_from(e + "I", buf, p)[0]
        p += 4
        out = []
        for _ in range(n):
            xy, p = pt(p)
            out.append(xy)
        return out, p

    if base == 1:
        xy, pos = pt(pos)
        return "point", xy, pos
    if base == 2:
        r, pos = ring(pos)
        return "line", r, pos
    if base == 3:
        n = struct.unpack_from(e + "I", buf, pos)[0]
        pos += 4
        rings = []
        for _ in range(n):
            r, pos = ring(pos)
            rings.append(r)
        return "polygon", rings, pos
    if base in (4, 5, 6, 7):
        n = struct.unpack_from(e + "I", buf, pos)[0]
        pos += 4
        parts = []
        for _ in range(n):
            k, v, pos = _parse(buf, pos)
            parts.append((k, v))
        return "multi", parts, pos
    raise ValueError("unsupported WKB type")


def decode_geom(blob):
    """GeoPackage blob -> ('point', (x, y)) | ('line', [(x, y), ..]) | ('polygons', [[ring, ..], ..]) | None."""
    if not blob or len(blob) < 8 or blob[:2] != b"GP":
        return None
    flags = blob[3]
    if flags & 0x10:
        return None
    pos = 8 + _ENV_BYTES.get((flags >> 1) & 7, 0)
    try:
        kind, val, _ = _parse(bytes(blob), pos)
    except (struct.error, ValueError, IndexError):
        return None
    if kind in ("point", "line"):
        return kind, val
    if kind == "polygon":
        return "polygons", [val]
    polys = [v for k, v in val if k == "polygon"]
    return ("polygons", polys) if polys else None


def _ring_area(ring):
    a = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:]):
        a += x0 * y1 - x1 * y0
    return abs(a) / 2.0


def _flat(points):
    return [float(v) for p in points for v in p]


def _line_length(pts):
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])) if pts else 0.0


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _pos(v):
    f = _num(v)
    return f if f is not None and f > 0 else None


def _r(v, n=3):
    f = _num(v)
    return None if f is None else round(f, n)


def _q(con, sql):
    try:
        cur = con.execute(sql)
    except sqlite3.Error:
        return []
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _ids(items, n=12):
    items = list(items)
    return ", ".join(map(str, items[:n])) + (" ..." if len(items) > n else "")


def _is_existing(row):
    return 1 if (row.get("status") or "").strip().lower() == "existing" else None


# ----------------------------------------------------------------------------------------------- rows
def rows_from_gpkg(gpkg_path, per_capita_lpd: float = 180.0) -> dict:
    """Rows (dicts keyed by ICM field names) for the import: {'nodes', 'conduits', 'pumps', 'subcatchments',
    'warnings', 'counts'}. Geometry columns are flat coordinate lists (point_array, boundary_array)."""
    per_capita = float(per_capita_lpd)
    if not per_capita > 0:
        raise ValueError("per capita flow must be positive")
    con = sqlite3.connect(str(gpkg_path))
    try:
        nodes = _q(con, "SELECT * FROM wwn_nodes ORDER BY node_id")
        conduits = _q(con, "SELECT * FROM wwn_conduits ORDER BY conduit_id")
        stations = _q(con, "SELECT * FROM wwn_pump_stations ORDER BY ps_id")
        pumps = _q(con, "SELECT * FROM wwn_pumps ORDER BY pump_id")
        rms = _q(con, "SELECT * FROM wwn_rising_mains ORDER BY rm_id")
        subs = _q(con, "SELECT * FROM wwn_subcatchments ORDER BY subcatchment_id")
        loads = _q(con, "SELECT * FROM wwn_node_loads ORDER BY load_id")
        polys = _q(con, f"SELECT * FROM {LAND_USE_CATCHMENTS} ORDER BY node_id")
        meta = {r["key"]: r["value"] for r in _q(con, "SELECT key, value FROM wwn_meta")}
    finally:
        con.close()
    warnings: list[str] = []
    per_conn = _pos(meta.get("adwf_per_connection_lpd")) or 630.0

    def line_of(row):
        g = decode_geom(row.get("geom"))
        return g[1] if g and g[0] == "line" else None

    node_xy, node_by_id, no_geom = {}, {}, []
    for n in nodes:
        node_by_id[n["node_id"]] = n
        g = decode_geom(n.get("geom"))
        if g and g[0] == "point":
            node_xy[n["node_id"]] = g[1]
        else:
            no_geom.append(n["node_id"])
    if no_geom:
        warnings.append(f"{len(no_geom)} node(s) have no point geometry (ICM needs x / y to create them): "
                        + _ids(no_geom))

    low = {}
    for c in conduits:
        for k, nid in (("us_invert", c["us_node_id"]), ("ds_invert", c["ds_node_id"])):
            v = _num(c.get(k))
            if v is not None:
                low[nid] = min(v, low.get(nid, v))

    out_nodes = []
    for n in nodes:
        nid = n["node_id"]
        p = node_xy.get(nid)
        d = _pos(n.get("chamber_diameter_mm"))
        area = _r(math.pi * (d / 1000.0) ** 2 / 4.0, 4) if d else None
        floor = _num(n.get("invert_level"))
        if floor is None:
            floor = low.get(nid)
        out_nodes.append({
            "node_id": nid, "node_type": ICM_NODE_TYPE.get(n.get("node_type"), "Manhole"),
            "system_type": SYSTEM_TYPE, "ground_level": _r(n.get("surface_level")),
            "flood_level": _r(n.get("flood_level")), "flood_type": None, "chamber_floor": _r(floor),
            "chamber_area": area, "shaft_area": area, "x": _r(p[0]) if p else None, "y": _r(p[1]) if p else None,
            "user_text_1": nid, "user_text_2": n.get("status"), "user_text_3": n.get("node_type"),
            "notes": n.get("notes"), "exists_ok": _is_existing(n)})
    out_by_id = {r["node_id"]: r for r in out_nodes}
    no_floor = [r["node_id"] for r in out_nodes if r["chamber_floor"] is None]
    if no_floor:
        warnings.append(f"{len(no_floor)} node(s) have no invert level (chamber_floor left blank): " + _ids(no_floor))

    per_us: dict = {}

    def next_suffix(us):
        k = per_us.get(us, 0)
        if k >= len(SUFFIX_CHARS):
            raise RuntimeError(f"More than {len(SUFFIX_CHARS)} links leave node {us}; ICM link suffixes are "
                               "single characters.")
        per_us[us] = k + 1
        return SUFFIX_CHARS[k]

    out_conduits, missing_node, missing_inv = [], [], []
    for c in conduits:
        us, ds = c["us_node_id"], c["ds_node_id"]
        for nid in (us, ds):
            if nid not in node_by_id:
                missing_node.append(f"{c['conduit_id']} -> {nid}")
        if c.get("us_invert") is None or c.get("ds_invert") is None:
            missing_inv.append(c["conduit_id"])
        line = line_of(c)
        if line is None and us in node_xy and ds in node_xy:
            line = [node_xy[us], node_xy[ds]]
        dia = _pos(c.get("internal_diameter_mm")) or _pos(c.get("dn"))
        length = _pos(c.get("length_m"))
        if length is None and line:
            length = _line_length(line) or None
        if length is not None and length < MIN_CONDUIT_LENGTH_M:
            length = MIN_CONDUIT_LENGTH_M
        ks = _pos(c.get("ks_mm")) or DEFAULT_KS_MM
        out_conduits.append({
            "us_node_id": us, "link_suffix": next_suffix(us), "ds_node_id": ds, "system_type": SYSTEM_TYPE,
            "us_invert": _r(c.get("us_invert")), "ds_invert": _r(c.get("ds_invert")),
            "conduit_length": _r(length, 2), "conduit_shape": "CIRC", "conduit_width": _r(dia, 1),
            "conduit_height": _r(dia, 1), "solution_model": "Full", "us_headloss_type": "Normal",
            "ds_headloss_type": "Normal", "roughness_type": "CW", "bottom_roughness_CW": ks,
            "top_roughness_CW": ks, "bottom_roughness_HW": None, "top_roughness_HW": None,
            "point_array": _flat(line) if line else None, "user_text_1": c["conduit_id"],
            "user_text_2": c.get("status"), "user_text_3": "gravity", "notes": c.get("notes"),
            "exists_ok": _is_existing(c)})
    if missing_node:
        warnings.append(f"{len(missing_node)} conduit end(s) reference a node that is not in the model (the node "
                        "must already exist in ICM): " + _ids(missing_node))
    if missing_inv:
        warnings.append(f"{len(missing_inv)} conduit(s) are missing an invert level: " + _ids(missing_inv))

    # ---- pump stations: wet well -> pump(s) -> <ps>_DEL (Break) -> rising main -> discharge node
    rm_by_id = {r["rm_id"]: r for r in rms}
    rm_by_ps = {}
    for r in rms:
        if r.get("ps_id"):
            rm_by_ps.setdefault(r["ps_id"], r)
    pumps_by_ps: dict = {}
    for p in pumps:
        pumps_by_ps.setdefault(p["ps_id"], []).append(p)
    out_pumps = []
    for st in stations:
        pid, ww = st["ps_id"], st.get("wet_well_node_id")
        rm = rm_by_id.get(st.get("rising_main_id")) or rm_by_ps.get(pid)
        if ww not in node_by_id:
            warnings.append(f"Pump station {pid}: wet well node {ww or '(none)'} is not in the model; the station "
                            "is NOT exported.")
            continue
        if rm is None:
            warnings.append(f"Pump station {pid}: no rising main; the station is NOT exported.")
            continue
        ds = rm.get("discharge_node_id") or st.get("discharge_node_id")
        if ds not in node_by_id:
            warnings.append(f"Pump station {pid}: rising main discharge node {ds or '(none)'} is not in the model; "
                            "the station is NOT exported.")
            continue
        wet = out_by_id[ww]
        existing = _is_existing(st)
        area = _pos(st.get("wet_well_area_m2"))
        if area:
            wet["chamber_area"] = wet["shaft_area"] = _r(area, 4)
        wx, wy = node_xy.get(ww, (None, None))
        did = pid + DELIVERY_SUFFIX
        dx = None if wx is None else wx + DELIVERY_OFFSET_M
        floor = wet["chamber_floor"]
        if did in node_by_id:
            warnings.append(f"Pump station {pid}: a node called {did} already exists in the model; it is used as "
                            "the delivery node.")
        else:
            out_nodes.append({
                "node_id": did, "node_type": "Break", "system_type": SYSTEM_TYPE, "ground_level": None,
                "flood_level": None, "flood_type": "Sealed", "chamber_floor": floor, "chamber_area": None,
                "shaft_area": None, "x": _r(dx), "y": _r(wy), "user_text_1": did, "user_text_2": st.get("status"),
                "user_text_3": "pump_delivery", "notes": f"Delivery node of pump station {pid}",
                "exists_ok": existing})
            out_by_id[did] = out_nodes[-1]
        # rising main
        try:
            prof = [(float(a), float(b)) for a, b in json.loads(rm.get("profile_json") or "null") or []]
        except (ValueError, TypeError):
            prof = None
        ds_floor = out_by_id[ds]["chamber_floor"]
        us_inv = prof[0][1] if prof else floor
        ds_inv = ds_floor
        if prof:
            ds_inv = prof[-1][1] if ds_floor is None else max(prof[-1][1], ds_floor)
        line = line_of(rm)
        if line and dx is not None:
            line = [(dx, wy)] + list(line[1:])
        elif line is None and dx is not None and ds in node_xy:
            line = [(dx, wy), node_xy[ds]]
        length = _pos(rm.get("length_m")) or (_line_length(line) if line else 0.0) or None
        if length is None and prof and prof[-1][0] > prof[0][0]:
            length = prof[-1][0] - prof[0][0]
        if length is not None and length < MIN_CONDUIT_LENGTH_M:
            length = MIN_CONDUIT_LENGTH_M
        dia = _pos(rm.get("internal_diameter_mm")) or _pos(rm.get("dn"))
        rtype, rval = (rm.get("roughness_type") or "ks").strip().lower(), _pos(rm.get("roughness"))
        if rtype == "hw_c" and rval is not None:
            rough = {"roughness_type": "HW", "bottom_roughness_HW": rval, "top_roughness_HW": rval,
                     "bottom_roughness_CW": None, "top_roughness_CW": None}
        else:
            ks = rval if (rtype == "ks" and rval is not None) else DEFAULT_KS_MM
            if rval is None:
                warnings.append(f"Rising main {rm['rm_id']}: no roughness; Colebrook-White ks {DEFAULT_KS_MM} mm "
                                "used.")
            rough = {"roughness_type": "CW", "bottom_roughness_CW": ks, "top_roughness_CW": ks,
                     "bottom_roughness_HW": None, "top_roughness_HW": None}
        if dia is None:
            warnings.append(f"Rising main {rm['rm_id']}: no diameter; conduit_width / conduit_height left blank.")
        row = {"us_node_id": did, "link_suffix": next_suffix(did), "ds_node_id": ds, "system_type": SYSTEM_TYPE,
               "us_invert": _r(us_inv), "ds_invert": _r(ds_inv), "conduit_length": _r(length, 2),
               "conduit_shape": "CIRC", "conduit_width": _r(dia, 1), "conduit_height": _r(dia, 1),
               "solution_model": "ForceMain", "us_headloss_type": "None", "ds_headloss_type": "None",
               "point_array": _flat(line) if line else None, "user_text_1": rm["rm_id"],
               "user_text_2": rm.get("status"), "user_text_3": "rising_main", "notes": rm.get("notes"),
               "exists_ok": _is_existing(rm)}
        row.update(rough)
        out_conduits.append(row)
        # pumps (duty only)
        start, stop = _num(st.get("start_level")), _num(st.get("stop_level"))
        rate = _pos(st.get("pump_rate_lps"))
        defs = pumps_by_ps.get(pid) or []
        if not defs:
            if rate is None:
                warnings.append(f"Pump station {pid}: no pumps and no pump rate; no pump exported.")
                continue
            defs = [{"pump_id": pid + "_P1", "role": "duty"}]
            warnings.append(f"Pump station {pid}: no pumps listed; one duty pump at the station rate exported.")
        if rate is None:
            warnings.append(f"Pump station {pid}: no pump rate; pump discharge left blank.")
        if start is None or stop is None:
            warnings.append(f"Pump station {pid}: start / stop level missing; switch levels left blank.")
        wp = [(wx, wy), (dx, wy)] if wx is not None else None
        for p in defs:
            role = (p.get("role") or "duty").strip().lower()
            if role == "standby":
                continue
            if role != "duty":
                warnings.append(f"Pump {p['pump_id']}: role '{role}' is not exported (duty pumps only).")
                continue
            out_pumps.append({
                "us_node_id": ww, "link_suffix": next_suffix(ww), "ds_node_id": did, "system_type": SYSTEM_TYPE,
                "link_type": "Fixpmp", "switch_on_level": _r(start), "switch_off_level": _r(stop),
                "discharge": rate, "point_array": _flat(wp) if wp else None, "user_text_1": p["pump_id"],
                "user_text_2": st.get("status"), "user_text_3": pid, "notes": p.get("notes"),
                "exists_ok": existing})

    # ---- sub-catchments: one per node with land-use rows / manual ADWF / node loads
    poly_by_node = {p["node_id"]: p for p in polys}
    acc: dict = {}

    def node_acc(nid):
        return acc.setdefault(nid, {"area": 0.0, "res": 0.0, "trade": 0.0, "aff": 0.0, "src": []})

    skipped = []
    for s in subs:
        nid = s.get("outlet_node_id")
        adwf = _num(s.get("adwf_lps"))
        if adwf is None or adwf <= 0:
            if str(s["subcatchment_id"]).startswith(LU_PREFIX):
                skipped.append(s["subcatchment_id"])
            continue
        if nid not in node_by_id:
            warnings.append(f"Sub-catchment {s['subcatchment_id']}: outlet node {nid} is not in the model; "
                            "its flow is NOT exported.")
            continue
        a = node_acc(nid)
        a["area"] += _num(s.get("net_area_ha")) or 0.0
        lu = (s.get("land_use") or "residential").lower()
        if not str(s["subcatchment_id"]).startswith(LU_PREFIX):
            a["aff"] += adwf
        elif lu == "residential":
            a["res"] += adwf
        else:
            a["trade"] += adwf
        a["src"].append(f"{s['subcatchment_id']} {lu} {adwf:.4g} L/s")
    if skipped:
        warnings.append(f"{len(skipped)} land-use sub-catchment row(s) have no adwf_lps; NOT exported: "
                        + _ids(skipped))
    for ld in loads:
        nid = ld["node_id"]
        adwf = _num(ld.get("adwf_lps"))
        if adwf is None and ld.get("connections") is not None:
            adwf = float(ld["connections"]) * per_conn / 86400.0
        if adwf is None or adwf <= 0:
            continue
        if nid not in node_by_id:
            warnings.append(f"Node load {ld['load_id']}: node {nid} is not in the model; NOT exported.")
            continue
        a = node_acc(nid)
        a["aff"] += adwf
        a["src"].append(f"node load {ld['load_id']} {adwf:.4g} L/s")
    out_subs = []
    for nid in sorted(acc):
        a = acc[nid]
        pop = a["res"] * 86400.0 / per_capita
        pc = poly_by_node.get(nid)
        bx = by = boundary = label = None
        if pc:
            label = pc.get("label")
            g = decode_geom(pc.get("geom"))
            if g and g[0] == "polygons":
                ring = max((poly[0] for poly in g[1] if poly and poly[0]), key=_ring_area, default=None)
                if ring:
                    pts = list(ring[:-1]) if len(ring) > 1 and ring[0] == ring[-1] else list(ring)
                    if len(pts) >= 3:
                        boundary = _flat(pts)
                        bx = (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2.0
                        by = (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2.0
            if _num(pc.get("label_x")) is not None and _num(pc.get("label_y")) is not None:
                bx, by = float(pc["label_x"]), float(pc["label_y"])
        if bx is None and nid in node_xy:
            bx, by = node_xy[nid]
        out_subs.append({
            "subcatchment_id": nid, "node_id": nid, "system_type": SYSTEM_TYPE,
            "total_area": _r(a["area"] if a["area"] > 0 else NOMINAL_AREA_HA, 4), "contributing_area": 0.0,
            "connectivity": 100.0, "population": _r(pop, 2) if pop > 0 else None,
            "wastewater_profile": 1 if (pop > 0 or a["aff"] > 0) else None,
            "trade_flow": _r(a["trade"], 5) if a["trade"] > 0 else None,
            "trade_profile": 1 if a["trade"] > 0 else None,
            "additional_foul_flow": _r(a["aff"], 5) if a["aff"] > 0 else None,
            "x": _r(bx), "y": _r(by), "boundary_array": boundary, "user_text_1": label,
            "user_text_2": "WWNet loads", "user_text_3": None, "notes": "; ".join(a["src"]) or None})
    return {"nodes": out_nodes, "conduits": out_conduits, "pumps": out_pumps, "subcatchments": out_subs,
            "warnings": warnings,
            "counts": {"nodes": len(out_nodes), "conduits": len(out_conduits), "pumps": len(out_pumps),
                       "subcatchments": len(out_subs)}}


# ----------------------------------------------------------------------------------------------- TSV
def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        s = f"{v:.6f}".rstrip("0").rstrip(".")
        return "0" if s in ("-0", "") else s
    if isinstance(v, (list, tuple)):
        return " ".join(_fmt(float(x)) for x in v)
    return str(v).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def tsv_text(columns, rows) -> str:
    lines = ["\t".join(columns)]
    for r in rows:
        lines.append("\t".join(_fmt(r.get(c)) for c in columns))
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------------------------- Ruby text
def _rb(s) -> str:
    """Ruby single-quoted string literal."""
    return "'" + str(s).replace("\\", "\\\\").replace("'", "\\'") + "'"


_IMPORT_RB = r"""# WWNet -> InfoWorks ICM import script (generated; ICM 2024.5 UI Ruby, Ruby 2.4 compatible).
# Run it inside ICM: Network > Run Ruby Script, with the network open and editable.
# It creates the proposed objects in the scenario named below, in ONE transaction (all or nothing), connecting to
# existing node ids. Nodes that already exist in ICM and are marked exists_ok are never modified.
# If a value or spelling is wrong, fix it in the constants block below (FACTORS / ENUMS) and run again.

Object.send(:remove_const, :WWNetImport) if Object.const_defined?(:WWNetImport)

module WWNetImport
  # ------------------------------------------------------------------ constants (edit here)
  SCENARIO = @@SCENARIO@@        # blank = stay in the current scenario
  SCENARIO_NOTES = 'WWNet concept plan'
  # Multiply TSV values (WWNet units: L/s, m, mm, ha) by these to get ICM's native values (use_user_units = false).
  FACTORS = {
@@FACTORS@@
  }
  # field => { WWNet value => ICM spelling }. Fix a wrong spelling here, in one place.
  ENUMS = {
@@ENUMS@@
  }
  FILES = {
@@FILES@@
  }
  NUMERIC = %w[@@NUMERIC@@]
  INTEGER = %w[@@INTEGER@@]
  ARRAYS = %w[point_array boundary_array]
  # kind => [ICM table, id fields, soft (non-fatal, logged) fields]
  KINDS = {
    'nodes'         => ['hw_node', %w[node_id], []],
    'conduits'      => ['hw_conduit', %w[us_node_id link_suffix ds_node_id], %w[point_array]],
    'pumps'         => ['hw_pump', %w[us_node_id link_suffix ds_node_id], %w[point_array]],
    'subcatchments' => ['hw_subcatchment', %w[subcatchment_id], %w[boundary_array x y]]
  }
  ORDER = %w[nodes conduits pumps subcatchments]

  class Failure < StandardError; end

  # ------------------------------------------------------------------ helpers
  @log = []
  @soft = Hash.new(0)
  @soft_first = {}

  def self.log(text)
    @log << text.to_s
    puts text.to_s
  end

  def self.say(text)
    log(text)
    begin
      WSApplication.message_box(text, 'OK', nil, false)
    rescue StandardError
      nil
    end
  end

  def self.script_dir
    d = nil
    begin
      d = File.dirname(WSApplication.script_file.to_s)
    rescue StandardError
      d = nil
    end
    if d.nil? || d.empty? || d == '.'
      begin
        d = __dir__
      rescue StandardError
        d = nil
      end
    end
    d = Dir.pwd if d.nil? || d.empty?
    d
  end

  def self.factor(name)
    FACTORS.fetch(name, 1.0)
  end

  def self.read_tsv(path)
    rows = []
    header = nil
    File.open(path, 'r:bom|utf-8') do |f|
      f.each_line do |line|
        line = line.chomp
        next if line.strip.empty?
        cells = line.split("\t", -1)
        if header.nil?
          header = cells
        else
          rec = {}
          header.each_with_index { |h, i| rec[h] = cells[i].to_s }
          rows << rec
        end
      end
    end
    rows
  end

  def self.ident(kind, rec)
    case kind
    when 'nodes' then rec['node_id']
    when 'subcatchments' then rec['subcatchment_id']
    else "#{rec['us_node_id']}.#{rec['link_suffix']}"
    end
  end

  def self.convert(name, raw)
    if ARRAYS.include?(name)
      raw.split(' ').map { |s| s.to_f }
    elsif INTEGER.include?(name)
      raw.to_i
    elsif NUMERIC.include?(name)
      raw.to_f * factor(name)
    elsif ENUMS.key?(name)
      ENUMS[name].fetch(raw, raw)
    else
      raw
    end
  end

  def self.assign(ro, table, soft, name, raw)
    value = convert(name, raw)
    if soft.include?(name)
      begin
        ro[name] = value
      rescue StandardError => e
        key = "#{table}.#{name}"
        @soft[key] += 1
        @soft_first[key] ||= e.message
      end
    else
      begin
        ro[name] = value
      rescue StandardError => e
        raise "field #{name} = #{raw[0, 40].inspect}: #{e.message}"
      end
    end
  end

  def self.process(net, kind, rows, stats)
    table, id_fields, soft = KINDS[kind]
    rows.each do |rec|
      id = ident(kind, rec)
      begin
        ro = net.row_object(table, id)
        is_new = ro.nil?
        if !is_new && rec['exists_ok'] == '1'
          stats['skipped'] += 1
          next
        end
        if is_new
          ro = net.new_row_object(table)
          id_fields.each { |f| ro[f] = rec[f] }
        end
        rec.each do |name, raw|
          next if raw.nil? || raw.empty? || name == 'exists_ok' || id_fields.include?(name)
          assign(ro, table, soft, name, raw)
        end
        ro.write
        stats[is_new ? 'created' : 'updated'] += 1
      rescue StandardError => e
        raise Failure, "#{table} #{id}: #{e.message}"
      end
    end
  end

  def self.select_scenario(net)
    return 'the current scenario' if SCENARIO.empty?
    begin
      net.current_scenario = SCENARIO
      "existing scenario #{SCENARIO}"
    rescue StandardError
      net.add_scenario(SCENARIO, nil, SCENARIO_NOTES)
      net.current_scenario = SCENARIO
      "new scenario #{SCENARIO}"
    end
  end

  def self.validate_text(net)
    v = net.validate(SCENARIO.empty? ? nil : SCENARIO)
    parts = []
    %w[error_count warning_count].each do |m|
      parts << "#{m.sub('_count', 's')}: #{v.send(m)}" if v.respond_to?(m)
    end
    parts << "#{v.length} validation messages" if parts.empty? && v.respond_to?(:length)
    parts.empty? ? 'validation ran (open the validation results in ICM)' : parts.join(', ')
  rescue StandardError => e
    "validation not run (#{e.message})"
  end

  # ------------------------------------------------------------------ main
  def self.run
    dir = script_dir
    started = false
    committed = false
    failure = nil
    prev_units = nil
    scenario_note = ''
    validation = ''
    stats = {}
    ORDER.each { |k| stats[k] = { 'created' => 0, 'updated' => 0, 'skipped' => 0 } }
    net = nil
    log("WWNet import started #{Time.now}")
    begin
      net = WSApplication.current_network
      if net.nil?
        say('No network is open in ICM. Open the network you want to add the proposed sewers to, then run this script again.')
        return false
      end
      ro_flag = begin
        net.respond_to?(:read_only?) ? net.read_only? : false
      rescue StandardError
        false
      end
      if ro_flag
        say('The open network is read-only, so nothing can be imported. Open it for editing (not a read-only version) and run the script again.')
        return false
      end
      data = {}
      ORDER.each { |k| data[k] = read_tsv(File.join(dir, FILES[k])) }
      begin
        prev_units = WSApplication.use_user_units
      rescue StandardError
        prev_units = nil
      end
      WSApplication.use_user_units = false if WSApplication.respond_to?(:use_user_units=)
      scenario_note = select_scenario(net)
      log("Scenario: #{scenario_note}")
      net.transaction_begin
      started = true
      ORDER.each do |k|
        process(net, k, data[k], stats[k])
        log("#{k}: #{stats[k]['created']} created, #{stats[k]['updated']} updated, #{stats[k]['skipped']} skipped")
      end
      net.transaction_commit
      committed = true
      started = false
      validation = validate_text(net)
    rescue StandardError => e
      failure = e.message
      if started
        begin
          net.transaction_rollback
        rescue StandardError => e2
          log("Rollback failed: #{e2.message}")
        end
        started = false
      end
    ensure
      begin
        WSApplication.use_user_units = prev_units if !prev_units.nil? && WSApplication.respond_to?(:use_user_units=)
      rescue StandardError
        nil
      end
    end
    lines = []
    if failure
      lines << 'IMPORT FAILED - nothing was committed (transaction rolled back).'
      lines << "Reason: #{failure}"
    elsif committed
      lines << "Import committed to #{scenario_note}."
      ORDER.each do |k|
        s = stats[k]
        lines << "  #{k}: #{s['created']} created, #{s['updated']} updated, #{s['skipped']} skipped (already in ICM)"
      end
      lines << "Validation: #{validation}"
    end
    unless @soft.empty?
      lines << 'Soft failures (geometry fields ICM would not accept; objects were still created):'
      @soft.each { |k, n| lines << "  #{k}: #{n} object(s), first error: #{@soft_first[k]}" }
    end
    lines << 'Factors used: ' + FACTORS.map { |k, v| "#{k}=#{v}" }.join(', ')
    lines.each { |l| @log << l }
    begin
      File.open(File.join(dir, 'import_log.txt'), 'w') { |f| f.puts(@log.join("\n")) }
      lines << "Log: #{File.join(dir, 'import_log.txt')}"
    rescue StandardError => e
      lines << "(could not write import_log.txt: #{e.message})"
    end
    say(lines.join("\n"))
    committed
  end
end

WWNetImport.run
"""

_PROBE_RB = r"""# WWNet ICM probe script (generated; ICM 2024.5 UI Ruby). READ ME FIRST.
# It tests, inside a transaction that is ALWAYS rolled back, which spellings and units this ICM accepts, so the
# import script can be trusted. Nothing is saved to your network. It writes probe_log.txt next to this script.

Object.send(:remove_const, :WWNetProbe) if Object.const_defined?(:WWNetProbe)

module WWNetProbe
  SUFFIXES = ('1'..'9').to_a + ('A'..'Z').to_a
  @log = []
  @n = 0

  def self.log(text)
    @log << text.to_s
    puts text.to_s
  end

  def self.script_dir
    d = begin
      File.dirname(WSApplication.script_file.to_s)
    rescue StandardError
      nil
    end
    d = Dir.pwd if d.nil? || d.empty? || d == '.'
    d
  end

  def self.sfx
    @n += 1
    SUFFIXES[@n]
  end

  def self.try(label)
    result = yield
    log("[OK]    #{label} => #{result.inspect}")
  rescue StandardError => e
    log("[ERROR] #{label} => #{e.class}: #{e.message}")
  end

  def self.units(flag)
    WSApplication.use_user_units = flag if WSApplication.respond_to?(:use_user_units=)
  end

  def self.write_obj(net, table, fields)
    ro = net.new_row_object(table)
    fields.each { |k, v| ro[k] = v }
    ro.write
    ro
  end

  def self.readback(label, net, table, id, field)
    [true, false].each do |flag|
      try("#{label} read back, use_user_units=#{flag}") do
        units(flag)
        net.row_object(table, id)[field]
      end
    end
  end

  def self.probe(net)
    try('ICM version') { WSApplication.version }
    try('current scenario') { net.current_scenario }
    try('use_user_units now') { WSApplication.use_user_units }
    # ---- node_type spellings
    ['Manhole', 'manhole', 'MANHOLE', 'Break', 'break', 'Outfall', 'outfall'].each_with_index do |sp, i|
      try("node_type '#{sp}'") do
        write_obj(net, 'hw_node', 'node_id' => "WWNET_PROBE_N#{i}", 'node_type' => sp, 'x' => 100.0 + i, 'y' => 200.0)
        net.row_object('hw_node', "WWNET_PROBE_N#{i}")['node_type']
      end
    end
    %w[WWNET_PROBE_A WWNET_PROBE_B].each_with_index do |id, i|
      try("create node #{id} (system_type foul, ground_level 12.5, chamber_floor 10)") do
        write_obj(net, 'hw_node', 'node_id' => id, 'node_type' => 'Manhole', 'system_type' => 'foul',
                  'x' => 100.0 + 50 * i, 'y' => 300.0, 'ground_level' => 12.5, 'chamber_floor' => 10.0)
        net.row_object('hw_node', id)['system_type']
      end
    end
    try('system_type Foul (capital)') do
      write_obj(net, 'hw_node', 'node_id' => 'WWNET_PROBE_SYS', 'node_type' => 'Manhole', 'system_type' => 'Foul',
                'x' => 1.0, 'y' => 1.0)
      net.row_object('hw_node', 'WWNET_PROBE_SYS')['system_type']
    end
    try('flood_type Sealed') do
      write_obj(net, 'hw_node', 'node_id' => 'WWNET_PROBE_FL', 'node_type' => 'Break', 'flood_type' => 'Sealed',
                'x' => 2.0, 'y' => 2.0)
      net.row_object('hw_node', 'WWNET_PROBE_FL')['flood_type']
    end
    readback('node ground_level (wrote 12.5)', net, 'hw_node', 'WWNET_PROBE_A', 'ground_level')
    # ---- conduits
    linkbase = { 'us_node_id' => 'WWNET_PROBE_A', 'ds_node_id' => 'WWNET_PROBE_B', 'system_type' => 'foul',
                 'us_invert' => 10.0, 'ds_invert' => 9.5, 'conduit_length' => 50.0, 'conduit_width' => 225.0,
                 'conduit_height' => 225.0 }
    [['conduit_shape', %w[CIRC circ Circular]], ['roughness_type', %w[CW cw HW]],
     ['solution_model', %w[Full ForceMain Pressure]], ['us_headloss_type', %w[Normal None]]].each do |field, spellings|
      spellings.each do |sp|
        s = sfx
        try("conduit #{field} '#{sp}'") do
          write_obj(net, 'hw_conduit', linkbase.merge('link_suffix' => s, field => sp))
          net.row_object('hw_conduit', "WWNET_PROBE_A.#{s}")[field]
        end
      end
    end
    s_hw = sfx
    try('conduit roughness_type HW with bottom_roughness_HW 120') do
      write_obj(net, 'hw_conduit', linkbase.merge('link_suffix' => s_hw, 'roughness_type' => 'HW',
                'bottom_roughness_HW' => 120.0, 'top_roughness_HW' => 120.0))
      net.row_object('hw_conduit', "WWNET_PROBE_A.#{s_hw}")['bottom_roughness_HW']
    end
    s_cw = sfx
    try('conduit roughness_type CW with bottom_roughness_CW 1.5') do
      write_obj(net, 'hw_conduit', linkbase.merge('link_suffix' => s_cw, 'roughness_type' => 'CW',
                'bottom_roughness_CW' => 1.5, 'top_roughness_CW' => 1.5))
      net.row_object('hw_conduit', "WWNET_PROBE_A.#{s_cw}")['bottom_roughness_CW']
    end
    s_pa = sfx
    try('conduit point_array flat [x1,y1,x2,y2,...]') do
      write_obj(net, 'hw_conduit', linkbase.merge('link_suffix' => s_pa,
                'point_array' => [100.0, 300.0, 120.0, 310.0, 150.0, 300.0]))
      net.row_object('hw_conduit', "WWNET_PROBE_A.#{s_pa}")['point_array']
    end
    readback('conduit_width (wrote 225)', net, 'hw_conduit', "WWNET_PROBE_A.#{s_cw}", 'conduit_width')
    readback('conduit_length (wrote 50)', net, 'hw_conduit', "WWNET_PROBE_A.#{s_cw}", 'conduit_length')
    # ---- pumps
    pump_ids = []
    %w[Fixpmp fixpmp Rotpmp].each do |sp|
      s = sfx
      pump_ids << "WWNET_PROBE_A.#{s}"
      try("pump link_type '#{sp}' (discharge 0.01, switch levels 11 / 10.5)") do
        write_obj(net, 'hw_pump', 'us_node_id' => 'WWNET_PROBE_A', 'link_suffix' => s, 'ds_node_id' => 'WWNET_PROBE_B',
                  'system_type' => 'foul', 'link_type' => sp, 'discharge' => 0.01, 'switch_on_level' => 11.0,
                  'switch_off_level' => 10.5)
        net.row_object('hw_pump', "WWNET_PROBE_A.#{s}")['link_type']
      end
    end
    readback('pump discharge (wrote 0.01)', net, 'hw_pump', pump_ids[0], 'discharge')
    # ---- sub-catchments
    sc = { 'node_id' => 'WWNET_PROBE_A', 'system_type' => 'foul', 'total_area' => 1.0, 'contributing_area' => 0.0,
           'connectivity' => 100.0, 'population' => 100.0, 'wastewater_profile' => 1, 'trade_flow' => 0.01,
           'trade_profile' => 1, 'additional_foul_flow' => 0.01 }
    try('sub-catchment (total_area 1, population 100, trade_flow 0.01, additional_foul_flow 0.01)') do
      write_obj(net, 'hw_subcatchment', sc.merge('subcatchment_id' => 'WWNET_PROBE_S1'))
      net.row_object('hw_subcatchment', 'WWNET_PROBE_S1')['total_area']
    end
    readback('sub-catchment total_area (wrote 1.0)', net, 'hw_subcatchment', 'WWNET_PROBE_S1', 'total_area')
    readback('sub-catchment trade_flow (wrote 0.01)', net, 'hw_subcatchment', 'WWNET_PROBE_S1', 'trade_flow')
    readback('sub-catchment additional_foul_flow (wrote 0.01)', net, 'hw_subcatchment', 'WWNET_PROBE_S1',
             'additional_foul_flow')
    try('sub-catchment x / y') do
      ro = net.row_object('hw_subcatchment', 'WWNET_PROBE_S1')
      ro['x'] = 110.0
      ro['y'] = 305.0
      ro.write
      [ro['x'], ro['y']]
    end
    try('sub-catchment boundary_array flat [x1,y1,x2,y2,...]') do
      ro = net.row_object('hw_subcatchment', 'WWNET_PROBE_S1')
      ro['boundary_array'] = [100.0, 300.0, 120.0, 300.0, 120.0, 320.0, 100.0, 320.0]
      ro.write
      ro['boundary_array']
    end
    try('sub-catchment boundary_array as [[x,y],...] pairs') do
      write_obj(net, 'hw_subcatchment', sc.merge('subcatchment_id' => 'WWNET_PROBE_S2',
                'boundary_array' => [[100.0, 300.0], [120.0, 300.0], [120.0, 320.0], [100.0, 320.0]]))
      net.row_object('hw_subcatchment', 'WWNET_PROBE_S2')['boundary_array']
    end
    units(true)
  end

  def self.run
    dir = script_dir
    net = WSApplication.current_network
    if net.nil?
      puts 'No network is open in ICM. Open a network and run the probe again.'
      return
    end
    answer = begin
      WSApplication.message_box("This probe tests how ICM accepts the values the WWNet import will write.\n\nIt creates test objects (WWNET_PROBE_*) in a transaction that is ALWAYS rolled back, so nothing is saved to your network.\n\nRun the probe now?", 'YesNo', nil, false)
    rescue StandardError
      'Yes'
    end
    unless answer.to_s.downcase.start_with?('y')
      puts 'Probe cancelled.'
      return
    end
    log("WWNet ICM probe #{Time.now}")
    prev = begin
      WSApplication.use_user_units
    rescue StandardError
      nil
    end
    began = false
    begin
      net.transaction_begin
      began = true
      probe(net)
    rescue StandardError => e
      log("[ERROR] probe stopped: #{e.class}: #{e.message}")
    ensure
      begin
        if began
          net.transaction_rollback
          log('Transaction rolled back (nothing was saved).')
        end
      rescue StandardError => e
        log("Rollback problem: #{e.message}")
      end
      begin
        WSApplication.use_user_units = prev if !prev.nil? && WSApplication.respond_to?(:use_user_units=)
      rescue StandardError
        nil
      end
    end
    path = File.join(dir, 'probe_log.txt')
    begin
      File.open(path, 'w') { |f| f.puts(@log.join("\n")) }
    rescue StandardError => e
      path = "(could not write the log: #{e.message})"
    end
    text = "Probe finished. Nothing was saved to your network.\nLog: #{path}\n\nPlease paste the contents of probe_log.txt back to the person who gave you this script."
    begin
      WSApplication.message_box(text, 'OK', nil, false)
    rescue StandardError
      puts text
    end
  end
end

WWNetProbe.run
"""


def script_text(scenario: str = "Concept", files: dict | None = None) -> str:
    """The Ruby import script (reads the TSV files named in `files` from the script's folder)."""
    files = dict(FILE_NAMES, **(files or {}))
    fac = ",\n".join(f"    {_rb(k)} => {v!r}" for k, v in DEFAULT_FACTORS)
    enums = ",\n".join(f"    {_rb(f)} => {{ " + ", ".join(f"{_rb(a)} => {_rb(b)}" for a, b in pairs) + " }"
                       for f, pairs in DEFAULT_ENUMS)
    fl = ",\n".join(f"    {_rb(k)} => {_rb(files[k])}" for k in ("nodes", "conduits", "pumps", "subcatchments"))
    return (_IMPORT_RB.replace("@@SCENARIO@@", _rb(scenario or "")).replace("@@FACTORS@@", fac)
            .replace("@@ENUMS@@", enums).replace("@@FILES@@", fl)
            .replace("@@NUMERIC@@", " ".join(NUMERIC_FIELDS)).replace("@@INTEGER@@", " ".join(INTEGER_FIELDS)))


def probe_text() -> str:
    """The Ruby probe script (always rolls back)."""
    return _PROBE_RB


def readme_text(stem: str, scenario: str, counts: dict, warnings: list) -> str:
    w = "\n".join(f"  - {x}" for x in warnings) or "  (none)"
    return f"""WWNet -> InfoWorks ICM import package for {stem}
=====================================================

This folder holds a proposed sewer network as tab-separated tables plus Ruby scripts that run inside ICM
(Network > Run Ruby Script). ICM Exchange is not needed. Keep all files in this folder together.

Contents
  nodes.tsv ({counts.get('nodes', 0)}), conduits.tsv ({counts.get('conduits', 0)}), pumps.tsv ({counts.get('pumps', 0)}),
  subcatchments.tsv ({counts.get('subcatchments', 0)}), import_to_icm.rb, wwnet_icm_probe.rb

Step by step (do one step at a time)
  1. Open the ICM network you want to add the proposal to. It must be editable (not a read-only version).
  2. Run wwnet_icm_probe.rb first (Network > Run Ruby Script). It asks Yes / No, creates test objects in a
     transaction that is always rolled back (nothing is saved) and writes probe_log.txt beside the script.
     Send probe_log.txt back; it confirms the enum spellings, units and sub-catchment boundary format.
  3. Open import_to_icm.rb in a text editor and check the constants block at the top: SCENARIO ("{scenario}";
     blank = use the current scenario), FACTORS (unit conversions: flows L/s -> m3/s are 0.001) and ENUMS
     (the ICM spelling of each type). Change them if the probe log shows different values.
  4. Run import_to_icm.rb. It switches to (or creates) the scenario, then creates nodes, sewers, pumps and
     sub-catchments in one transaction. Any error rolls everything back and names the object. A summary box
     appears at the end and import_log.txt is written beside the script.
  5. Check the scenario list, the new objects (user_text_1 holds the WWNet id), the validation results and the
     sub-catchment boundaries (if ICM refuses boundary_array the sub-catchments are still created and
     import_log.txt says so).

Values to check
  - Units: the script sets use_user_units = false and applies FACTORS to ICM's native units. Pump discharge,
    trade flow and additional foul flow are multiplied by 0.001 (L/s -> m3/s); pipe widths are assumed to be mm
    and areas ha. Compare a pump discharge and a pipe diameter in ICM with the values in the TSV files.
  - Existing nodes (status existing) are never modified; if the id is missing in ICM they are created.
  - Population = residential ADWF x 86400 / per capita flow; use the same per capita flow in ICM's Waste Water event.

Warnings from the export
{w}
"""


# ----------------------------------------------------------------------------------------------- package
def write_package(gpkg_path, out_dir, scenario: str = "Concept", stem: str | None = None,
                  per_capita_lpd: float = 180.0) -> dict:
    """Write <out_dir>/<stem>_ICM_ruby/ with the TSV tables and scripts. -> {folder, files, counts, warnings}."""
    stem = stem or os.path.splitext(os.path.basename(str(gpkg_path)))[0]
    data = rows_from_gpkg(gpkg_path, per_capita_lpd)
    folder = os.path.join(str(out_dir), f"{stem}_ICM_ruby")
    os.makedirs(folder, exist_ok=True)
    files = []

    def put(name, text):
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        files.append(path)

    for kind, cols in TABLE_COLUMNS.items():
        put(FILE_NAMES[kind], tsv_text(cols, data[kind]))
    put("import_to_icm.rb", script_text(scenario, FILE_NAMES))
    put("wwnet_icm_probe.rb", probe_text())
    put("README.txt", readme_text(stem, scenario, data["counts"], data["warnings"]))
    return {"folder": folder, "files": files, "counts": data["counts"], "warnings": data["warnings"]}
