"""Concept scheme planning: write the planned network as a WWNet GeoPackage (pure Python; no qgis / arcpy).

``write`` turns the routed and designed lattice tree into the model JSON accepted by ``wwnet_native.write_model``
(intermediate access chambers on pipes longer than the DS 50 Table 4.4 maximum AC spacing, pump stations with pumps
and rising mains, proposed land use sub-catchments), then adds review layers: ``wwn_land_use`` (zone loading),
``wwn_land_use_catchments`` (visual polygon per access chamber), ``wwn_plan_catchments`` (visual polygon per outlet /
pump station), ``wwn_plan_grid`` (the candidate lattice with feasibility labels), ``wwn_plan_runs`` (the run record)
and the plan issues. Finally the engine's DS 50 design check runs on the written file.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime, timezone

from . import demand, gpkg_tables, native as _native, plan_types, repair

SRS = 7850
LAND_USE_TABLE = "wwn_land_use"
CATCHMENT_TABLE = "wwn_land_use_catchments"
PLAN_CATCHMENT_TABLE = "wwn_plan_catchments"
GRID_TABLE = "wwn_plan_grid"
RUNS_TABLE = "wwn_plan_runs"
TABLES = (LAND_USE_TABLE, CATCHMENT_TABLE, PLAN_CATCHMENT_TABLE, GRID_TABLE, RUNS_TABLE)

# same columns as arcgis_toolbox/wwnet_arcgis/demand_import.py (LAND_USE_DDL / CATCHMENT_DDL)
LAND_USE_COLUMNS = ("polygon_id TEXT, zone TEXT, zone_class TEXT, rcode_source TEXT, ds50_rcode TEXT, "
                    "area_ha REAL, loaded_ha REAL, adwf_lps REAL, nodes TEXT, flags TEXT, run_at TEXT")
CATCHMENT_COLUMNS = ("node_id TEXT NOT NULL UNIQUE, area_ha REAL, loaded_ha REAL, adwf_lps REAL, parts INTEGER, "
                     "label_x REAL, label_y REAL, run_at TEXT, label TEXT, rcode TEXT, zone TEXT, catchment_id TEXT")
PLAN_CATCHMENT_COLUMNS = ("catchment_id TEXT, kind TEXT, node_id TEXT, area_ha REAL, loaded_ha REAL, adwf_lps REAL, "
                          "gsdf_lps REAL, duty_lps REAL, n_nodes INTEGER, discharge_to TEXT, label TEXT, run_at TEXT")
GRID_COLUMNS = ("grid_node INTEGER, x REAL, y REAL, ground REAL, lo REAL, feasible INTEGER, source TEXT, "
                "used INTEGER, node_id TEXT, loaded_gsdf_lps REAL, depth REAL")
RUNS_COLUMNS = ("run_at TEXT, params_json TEXT, totals_json TEXT, nodes INTEGER, pipes INTEGER, length_m REAL, "
                "pump_stations INTEGER, rising_main_m REAL, adwf_lps REAL, gsdf_lps REAL, unserved_gsdf_lps REAL, "
                "max_depth_m REAL, excavation REAL")

LAND_USE_TITLES = {"commercial": "Commercial", "hotel_motel": "Hotel / motel", "perth_cba": "Perth CBA",
                   "industrial": "Industrial", "residential": "Residential"}
DEPTH_BANDS = (("<= 3 m", None, 3.0), ("3 - 4.5 m", 3.0, 4.5), ("4.5 - 6 m", 4.5, 6.0), ("> 6 m", 6.0, None))
FEASIBLE_MARGIN_M = 0.15
CATCHMENT_REACH = 1.5            # catchment cells belong to a tree node within this many grid spacings


# ------------------------------------------------------------------ helpers

def ac_spacing(rs: dict, dn: float) -> float:
    """DS 50 Table 4.4 maximum AC spacing (m) for a DN; DNs above the table use the largest DN row."""
    rows = sorted(rs["grades"], key=lambda g: g["dn"])
    best = rows[0]
    for g in rows:
        if g["dn"] <= dn:
            best = g
    return float(best["max_ac_spacing_m"])


def _interp(profile, s: float, fallback=None):
    """Linear interpolation of [(chainage, z)] at chainage s."""
    if not profile:
        return fallback
    if s <= profile[0][0]:
        return profile[0][1]
    for (s0, z0), (s1, z1) in zip(profile, profile[1:]):
        if s <= s1:
            return z0 if s1 <= s0 else z0 + (z1 - z0) * (s - s0) / (s1 - s0)
    return profile[-1][1]


def _fmt_id(prefix: str, n: int, width: int) -> str:
    return f"{prefix}{n:0{width}d}"


def _round(v, nd=4):
    return None if v is None else round(float(v), nd)


def _load_text(rows) -> tuple:
    """(label, rcode, zone) of one node's land use rows (dicts of demand.calculate)."""
    parts, rc, zn = [], {}, {}
    for r in rows:
        a = float(r.get("net_area_ha") or 0.0)
        m = re.search(r"zone ([^;]*)", r.get("notes") or "")
        z = m.group(1).strip() if m else None
        if z:
            zn[z] = zn.get(z, 0.0) + a
        if r.get("land_use") == "residential" and r.get("rcode"):
            parts.append((a, r["rcode"]))
            rc[r["rcode"]] = rc.get(r["rcode"], 0.0) + a
        else:
            lu = r.get("land_use")
            parts.append((a, LAND_USE_TITLES.get(lu, str(lu).title() if lu else None)))
    top = lambda d: max(d.items(), key=lambda kv: (kv[1], kv[0]))[0] if d else None  # noqa: E731
    return demand.load_label(parts), top(rc), top(zn)


def _suffix(row: dict, idx: int) -> str:
    sid = str(row["subcatchment_id"])
    pre = f"{demand.ID_PREFIX}{idx}-"
    return sid[len(pre):] if sid.startswith(pre) else sid.rsplit("-", 1)[-1]


# ------------------------------------------------------------------ the model

def _build_model(params, inputs, grid, loads, layout, design, rs, say) -> tuple:
    """(model dict, ids dict) - see write()."""
    parent = layout.parent
    outlet_by_id = {o.outlet_id: o for o in inputs.outlets}
    outlet_idx = dict(grid.outlet_nodes)
    idx_outlet = {i: oid for oid, i in outlet_idx.items()}
    for n in grid.nodes:
        if n.outlet_id:
            idx_outlet.setdefault(n.idx, n.outlet_id)

    want = set(parent)
    for s in layout.sources.values():
        want.add(s.node)
        if s.kind == "ps" and s.discharge_node is not None:
            want.add(s.discharge_node)
    for p in design.pipes.values():
        want.add(p.us)
        want.add(p.ds)
    tree = sorted((n for n in want if n not in idx_outlet), key=lambda n: (-grid.nodes[n].y, grid.nodes[n].x, n))
    outlets_used = sorted(n for n in want if n in idx_outlet)

    # pipes -> pieces (a pipe longer than the maximum AC spacing is split with intermediate ACs)
    pieces = []
    for us in sorted(design.pipes):
        p = design.pipes[us]
        k = max(1, math.ceil(p.length / ac_spacing(rs, p.dn) - 1e-9))
        pieces.append((p, k))
    n_inter = sum(k - 1 for _p, k in pieces)
    width = max(4, len(str(len(tree) + n_inter)))
    ids = {}
    for number, n in enumerate(tree, 1):
        ids[n] = _fmt_id(params.node_prefix, number, width)
    for n in outlets_used:
        ids[n] = idx_outlet[n]
    counter = len(tree)

    nodes, conduits = [], []
    ps_nodes = {s.node for s in layout.sources.values() if s.kind == "ps"}
    for n in outlets_used:
        g, nd = grid.nodes[n], design.nodes.get(n)
        o = outlet_by_id.get(idx_outlet[n])
        inv = o.invert if o is not None and o.invert is not None else (nd.invert if nd else None)
        existing = bool(o.existing) if o is not None else False
        nodes.append({"node_id": ids[n], "geom": [g.x, g.y], "node_type": "outfall", "surface_level": _round(g.z),
                      "invert_level": _round(inv), "status": "existing" if existing else "proposed",
                      "data_source": "design",
                      "notes": "Concept outlet" + (" (existing node)" if existing else "")})
    out_pipe = {p.us: p for p in design.pipes.values()}
    in_pipes: dict = {}
    for p in design.pipes.values():
        in_pipes.setdefault(p.ds, []).append(p)
    for n in tree:
        g, nd = grid.nodes[n], design.nodes.get(n)
        if nd is not None:
            inv, depth = nd.invert, nd.depth
        elif n in out_pipe:
            inv = out_pipe[n].us_invert
            depth = g.z - inv
        elif in_pipes.get(n):
            inv = min(q.ds_invert for q in in_pipes[n])
            depth = g.z - inv
        else:
            inv = depth = None
        wet = n in ps_nodes
        nodes.append({"node_id": ids[n], "geom": [g.x, g.y], "node_type": "wet_well" if wet else "ac",
                      "surface_level": _round(g.z), "invert_level": _round(inv), "status": "proposed",
                      "data_source": "design",
                      "notes": "Concept pump station wet well" if wet else
                      "Concept access chamber" + ("" if depth is None else f", depth {depth:.2f} m")})

    for p, k in pieces:
        if p.us not in ids or p.ds not in ids:
            continue
        a, b = grid.nodes[p.us], grid.nodes[p.ds]
        try:
            prof = grid.profile(p.us, p.ds)
        except KeyError:
            prof = [(0.0, a.z), (math.hypot(b.x - a.x, b.y - a.y), b.z)]
        plen = prof[-1][0] if prof else 0.0
        # each piece keeps the pipe's grade; an intermediate AC takes the Table 4.8 fall (the design's ds_invert
        # already includes it), so the last piece ends exactly at the design ds_invert
        acf = (p.us_invert - p.ds_invert - p.grade * p.length) / (k - 1) if k > 1 else 0.0
        piece_us = [p.us_invert - p.grade * p.length * i / k - i * acf for i in range(k)]
        piece_ds = [p.us_invert - p.grade * p.length * (i + 1) / k - i * acf for i in range(k)]
        piece_ds[-1] = p.ds_invert
        names, pts, grounds, inverts = [ids[p.us]], [(a.x, a.y)], [a.z], [p.us_invert]
        for i in range(1, k):
            f = i / k
            counter += 1
            nid = _fmt_id(params.node_prefix, counter, width)
            x, y = a.x + (b.x - a.x) * f, a.y + (b.y - a.y) * f
            z = _interp(prof, plen * f, a.z + (b.z - a.z) * f)
            inv = piece_us[i]
            names.append(nid)
            pts.append((x, y))
            grounds.append(z)
            inverts.append(inv)
            nodes.append({"node_id": nid, "geom": [x, y], "node_type": "ac", "surface_level": _round(z),
                          "invert_level": _round(inv), "status": "proposed", "data_source": "design",
                          "notes": f"Concept intermediate access chamber (maximum AC spacing), depth {z - inv:.2f} m"})
        names.append(ids[p.ds])
        pts.append((b.x, b.y))
        grounds.append(b.z)
        inverts.append(p.ds_invert)
        grade_in = (1.0 / p.grade) if p.grade and p.grade > 0 else None
        for i in range(k):
            d0, d1 = grounds[i] - piece_us[i], grounds[i + 1] - piece_ds[i]
            note = (f"Concept: {'1 in %.0f' % grade_in if grade_in else 'flat'}, depth {d0:.2f}-{d1:.2f} m, "
                    f"flow {p.flow_lps:.1f} L/s" + (f" (pumped {p.pumped_lps:.1f})" if p.pumped_lps else ""))
            if p.flags:
                note += f"; {', '.join(map(str, p.flags))}"
            conduits.append({"conduit_id": f"{names[i]}.1", "geom": [list(pts[i]), list(pts[i + 1])],
                             "us_node_id": names[i], "ds_node_id": names[i + 1], "dn": int(p.dn),
                             "us_invert": _round(piece_us[i]), "ds_invert": _round(piece_ds[i]),
                             "length_m": _round(p.length / k, 3), "ks_mm": float(rs["hydraulics"]["ks_mm"]),
                             "material": "pvc", "location": "other", "sewer_type": "reticulation",
                             "status": "proposed", "data_source": "design", "notes": note})

    pump_stations, pumps, mains = [], [], []
    for sid, src in layout.sources.items():
        psd = design.pump_stations.get(sid)
        if src.kind != "ps" or psd is None or src.node not in ids:
            continue
        g = grid.nodes[src.node]
        dis = ids.get(psd.discharge_node)
        rm_id = f"RM_{sid}"
        notes = (f"Concept: {src.reason or psd.reason or 'pump station'}, static head {psd.static_head_m:.1f} m + "
                 f"friction {psd.friction_head_m:.1f} m, rising main DN{psd.rm_dn} at {psd.rm_velocity_mps:.2f} m/s")
        if psd.flags:
            notes += f"; {', '.join(map(str, psd.flags))}"
        pump_stations.append({"ps_id": sid, "geom": [g.x, g.y], "wet_well_node_id": ids[src.node],
                              "discharge_node_id": dis, "rising_main_id": rm_id,
                              "pump_rate_lps": _round(psd.duty_lps, 3), "duty_config": "duty/standby",
                              "wet_well_area_m2": _round(psd.wet_well_area_m2, 3),
                              "start_level": _round(psd.start_level), "stop_level": _round(psd.stop_level),
                              "status": "proposed", "data_source": "design", "notes": notes})
        pumps.append({"pump_id": f"{sid}_P1", "ps_id": sid, "role": "duty"})
        pumps.append({"pump_id": f"{sid}_P2", "ps_id": sid, "role": "standby"})
        path = list(psd.rm_path or src.rm_path or [src.node, psd.discharge_node])
        mains.append({"rm_id": rm_id, "geom": [[grid.nodes[n].x, grid.nodes[n].y] for n in path],
                      "ps_id": sid, "discharge_node_id": dis, "dn": int(psd.rm_dn), "material": "pe",
                      "roughness_type": "hw_c", "roughness": float(params.rm_hw_c),
                      "length_m": _round(psd.rm_length_m, 2), "status": "proposed", "data_source": "design",
                      "notes": f"Concept rising main, {psd.rm_velocity_mps:.2f} m/s at {psd.duty_lps:.1f} L/s"})

    # proposed land use at served nodes
    served = {n for n in parent if n not in set(layout.unserved)}
    subs, unserved_rows = [], 0
    for idx in sorted(loads.by_node):
        rows = loads.by_node[idx].rows
        if idx in served and idx in ids:
            for r in rows:
                note = str(r.get("notes") or "").replace("Existing demand (land use)",
                                                        "Proposed land use (concept plan)")
                sub = {"subcatchment_id": f"{demand.ID_PREFIX}{ids[idx]}-{_suffix(r, idx)}",
                       "outlet_node_id": ids[idx], "net_area_ha": _round(r.get("net_area_ha"), 6),
                       "land_use": r.get("land_use") or "residential", "ground": r.get("ground") or params.ground,
                       "adwf_lps": _round(r.get("adwf_lps"), 6), "status": "proposed", "notes": note[:1000]}
                if r.get("rcode"):
                    sub["rcode"] = r["rcode"]
                if r.get("region"):
                    sub["region"] = r["region"]
                subs.append(sub)
        else:
            unserved_rows += len(rows)
    model = {"nodes": nodes, "conduits": conduits, "pump_stations": pump_stations, "pumps": pumps,
             "rising_mains": mains, "subcatchments": subs}
    return model, {"ids": ids, "tree": tree, "n_inter": n_inter, "unserved_rows": unserved_rows,
                   "idx_outlet": idx_outlet}


# ------------------------------------------------------------------ catchment polygons (visual)

def _study_area(inputs) -> list:
    polys = [demand.Rings(p) for p in (inputs.boundary or ())]
    if not any(polys):
        polys = [demand.Rings(z.get("rings")) for z in inputs.zones]
    return [p for p in polys if p]


def catchment_cells(inputs, params, grid, tree_nodes) -> tuple:
    """({(i, j): grid node idx}, cell size m): cells of the study area (minus Exclude polygons) owned by the nearest
    tree node within 1.5 grid spacings."""
    polys = _study_area(inputs)
    if not polys or not tree_nodes:
        return {}, float(params.catchment_cell_m)
    c = float(params.catchment_cell_m)
    est = sum(p.area() for p in polys)
    while est / (c * c) > plan_types.MAX_CATCHMENT_CELLS:
        c *= 2.0
    sindex = demand.SewerIndex([(n, [(grid.nodes[n].x, grid.nodes[n].y)] * 2) for n in tree_nodes],
                               cell=max(25.0, float(grid.spacing)))
    owner = demand._grid_owners(polys, sindex, {n: n for n in tree_nodes}, c, CATCHMENT_REACH * float(grid.spacing))
    excl = [demand.Rings(e.get("rings")) for e in (inputs.exclude or ())]
    excl = [e for e in excl if e]
    if excl:
        owner = {cell: n for cell, n in owner.items()
                 if not any(e.contains((cell[0] + 0.5) * c, (cell[1] + 0.5) * c) for e in excl)}
    return owner, c


def _group(owner: dict, key) -> dict:
    out: dict = {}
    for cell, n in owner.items():
        k = key(n)
        if k is not None:
            out.setdefault(k, []).append(cell)
    return out


def _centre_cell(cells):
    n = len(cells)
    mx = sum(i + 0.5 for i, _j in cells) / n
    my = sum(j + 0.5 for _i, j in cells) / n
    return min(cells, key=lambda q: ((q[0] + 0.5 - mx) ** 2 + (q[1] + 0.5 - my) ** 2, q))


# ------------------------------------------------------------------ tables

def _remap_nodes_text(text, idmap: dict):
    if not text:
        return text
    out = []
    for part in str(text).split("; "):
        m = re.match(r"^(\d+) (.*)$", part)
        if m:
            i = int(m.group(1))
            part = f"{idmap[i]} {m.group(2)}" if i in idmap else f"unserved #{i} {m.group(2)}"
        out.append(part)
    return "; ".join(out)


def _write_tables(con, ctx: dict) -> dict:
    gt = gpkg_tables
    run_at, ids, grid, layout, design, loads = (ctx["run_at"], ctx["ids"], ctx["grid"], ctx["layout"],
                                                 ctx["design"], ctx["loads"])
    params = ctx["params"]
    cells, c = ctx["cells"], ctx["cell"]
    mp = demand.multipolygon_blob
    stats: dict = {}

    # wwn_land_use (review layer of the zone loading)
    gt.drop_table(con, LAND_USE_TABLE)
    gt.create_feature_table(con, LAND_USE_TABLE, "MULTIPOLYGON", LAND_USE_COLUMNS, "Land use loading", SRS,
                            "Proposed land use: zone polygons and their DS 50 loading (concept plan)")
    for r in getattr(loads.demand, "polygons", None) or ():
        g = mp(r.get("polygons"), SRS)
        con.execute(f"INSERT INTO {LAND_USE_TABLE} (geom, polygon_id, zone, zone_class, rcode_source, ds50_rcode, "
                    "area_ha, loaded_ha, adwf_lps, nodes, flags, run_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (g, r.get("polygon_id"), r.get("zone"), r.get("zone_class"), r.get("rcode_source"),
                     r.get("ds50_rcode"), _round(r.get("area_ha")), _round(r.get("loaded_ha")),
                     _round(r.get("adwf_lps"), 5), _remap_nodes_text(r.get("nodes"), ids), r.get("flags"), run_at))
    gt.update_extent(con, LAND_USE_TABLE)

    # per-AC sub-catchments
    by_node = _group(cells, lambda n: n)
    gt.drop_table(con, CATCHMENT_TABLE)
    gt.create_feature_table(con, CATCHMENT_TABLE, "MULTIPOLYGON", CATCHMENT_COLUMNS, "Land use sub-catchments", SRS,
                            "Proposed land use: one polygon per access chamber (visual; concept plan)")
    n_ac = 0
    for n in sorted(by_node, key=lambda k: ids[k]):
        cl = by_node[n]
        polygons = demand.trace_cells(cl, c)
        g = mp(polygons, SRS)
        if g is None:
            continue
        nl = loads.by_node.get(n)
        label, rcode, zone = _load_text(nl.rows) if nl else (None, None, None)
        bi, bj = _centre_cell(cl)
        con.execute(f"INSERT INTO {CATCHMENT_TABLE} (geom, node_id, area_ha, loaded_ha, adwf_lps, parts, label_x, "
                    "label_y, run_at, label, rcode, zone, catchment_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (g, ids[n], round(len(cl) * c * c / 1e4, 4), _round(nl.area_ha if nl else 0.0),
                     _round(nl.adwf_lps if nl else 0.0, 5), len(polygons), (bi + 0.5) * c, (bj + 0.5) * c,
                     run_at, label, rcode, zone, layout.source_of.get(n)))
        n_ac += 1
    gt.update_extent(con, CATCHMENT_TABLE)
    stats["ac_catchments"] = n_ac

    # pump station / outlet catchments
    by_src = _group(cells, lambda n: layout.source_of.get(n))
    gt.drop_table(con, PLAN_CATCHMENT_TABLE)
    gt.create_feature_table(con, PLAN_CATCHMENT_TABLE, "MULTIPOLYGON", PLAN_CATCHMENT_COLUMNS,
                            "Outlet and pump station catchments", SRS,
                            "Concept plan: the area draining by gravity to each outlet / pump station (visual)")
    n_src = 0
    for sid, src in layout.sources.items():
        nodes = [n for n, s in layout.source_of.items() if s == sid]
        loaded = [loads.by_node[n] for n in nodes if n in loads.by_node]
        cl = by_src.get(sid, [])
        g = mp(demand.trace_cells(cl, c), SRS) if cl else None
        if g is None and not nodes:
            continue
        psd = design.pump_stations.get(sid) if src.kind == "ps" else None
        gsdf = sum(x.gsdf_lps for x in loaded)
        if src.kind == "ps":
            dis = ids.get(psd.discharge_node if psd else src.discharge_node)
            label = f"{sid} {psd.duty_lps:.1f} L/s" if psd else sid
        else:
            dis, label = None, sid
        con.execute(f"INSERT INTO {PLAN_CATCHMENT_TABLE} (geom, catchment_id, kind, node_id, area_ha, loaded_ha, "
                    "adwf_lps, gsdf_lps, duty_lps, n_nodes, discharge_to, label, run_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (g, sid, "pump_station" if src.kind == "ps" else "outlet", ids.get(src.node),
                     round(len(cl) * c * c / 1e4, 4), _round(sum(x.area_ha for x in loaded)),
                     _round(sum(x.adwf_lps for x in loaded), 5), _round(gsdf, 5),
                     _round(psd.duty_lps, 3) if psd else None, len(nodes), dis, label, run_at))
        n_src += 1
    gt.update_extent(con, PLAN_CATCHMENT_TABLE)
    stats["source_catchments"] = n_src

    # the lattice
    gt.drop_table(con, GRID_TABLE)
    gt.create_feature_table(con, GRID_TABLE, "POINT", GRID_COLUMNS, "Concept grid", SRS,
                            "Concept plan candidate lattice: gravity feasibility and use")
    margin = params.min_cover_m + FEASIBLE_MARGIN_M
    rows = []
    for n in grid.nodes:
        lo = layout.lo.get(n.idx)
        nd = design.nodes.get(n.idx)
        nl = loads.by_node.get(n.idx)
        rows.append((repair.point_blob((n.x, n.y), SRS), n.idx, n.x, n.y, _round(n.z, 3), _round(lo, 3),
                     None if lo is None else int(lo <= n.z - margin), layout.source_of.get(n.idx),
                     int(n.idx in layout.parent), ids.get(n.idx), _round(nl.gsdf_lps if nl else 0.0, 5),
                     _round(nd.depth, 3) if nd else None))
    con.executemany(f"INSERT INTO {GRID_TABLE} (geom, grid_node, x, y, ground, lo, feasible, source, used, "
                    "node_id, loaded_gsdf_lps, depth) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    gt.update_extent(con, GRID_TABLE)
    stats["grid_rows"] = len(rows)
    return stats


def _store_issues(con, issues, ids: dict, run_at: str) -> int:
    con.execute("DELETE FROM wwn_issues WHERE source=?", (plan_types.ISSUE_SOURCE,))
    n = 0
    for i in issues or ():
        oid = i.get("object_id")
        if i.get("object_type") == "node" and oid is not None:
            try:
                oid = ids.get(int(oid), oid)
            except (TypeError, ValueError):
                pass
        g = (repair.point_blob((i["x"], i["y"]), SRS)
             if i.get("x") is not None and i.get("y") is not None else None)
        con.execute("INSERT INTO wwn_issues (run_at, severity, code, object_type, object_id, clause, message, "
                    "source, geom) VALUES (?,?,?,?,?,NULL,?,?,?)",
                    (run_at, i.get("severity"), i.get("code"), i.get("object_type"),
                     None if oid is None else str(oid), i.get("message"), plan_types.ISSUE_SOURCE, g))
        n += 1
    con.execute(f"UPDATE gpkg_contents SET last_change={gpkg_tables._NOW} WHERE table_name='wwn_issues'")
    gpkg_tables.update_extent(con, "wwn_issues")
    return n


# ------------------------------------------------------------------ write

def write(out_gpkg: str, inputs, params, grid, loads, layout, design, rs, issues=(), overwrite: bool = True,
          log=None, timings=None) -> dict:
    """Write the concept network as a WWNet GeoPackage and return an info dict (see ``summary_lines``)."""
    say = log or (lambda _t: None)
    timings = timings if timings is not None else {}
    nat = _native.require("write_model", "design")
    run_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    t0 = time.perf_counter()
    model, m = _build_model(params, inputs, grid, loads, layout, design, rs, say)
    ids = m["ids"]
    nat.write_model(out_gpkg, json.dumps(model), overwrite)
    timings["write_model"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    tree_nodes = [n for n in m["tree"] if n in layout.parent]
    cells, cell = catchment_cells(inputs, params, grid, tree_nodes)
    timings["catchments"] = time.perf_counter() - t0
    say(f"Catchment polygons: {len(cells):,} cells of {cell:g} m")

    # totals
    adwf = sum(nl.adwf_lps for nl in loads.by_node.values())
    gsdf = sum(nl.gsdf_lps for nl in loads.by_node.values())
    served = set(layout.parent) - set(layout.unserved)
    unserved_gsdf = sum(nl.gsdf_lps for n, nl in loads.by_node.items() if n not in served)
    pipes = list(design.pipes.values())
    length = sum(p.length for p in pipes)
    by_dn: dict = {}
    for p in pipes:
        by_dn[int(p.dn)] = by_dn.get(int(p.dn), 0.0) + p.length
    bands = {}
    for label, lo, hi in DEPTH_BANDS:
        sel = [p for p in pipes if (lo is None or max(p.us_depth, p.ds_depth) > lo)
               and (hi is None or max(p.us_depth, p.ds_depth) <= hi)]
        bands[label] = {"pipes": len(sel), "length_m": sum(p.length for p in sel)}
    ps_list = []
    for sid, src in layout.sources.items():
        psd = design.pump_stations.get(sid)
        if src.kind == "ps" and psd is not None:
            ps_list.append({"sid": sid, "reason": src.reason or psd.reason, "duty_lps": psd.duty_lps,
                            "rm_dn": psd.rm_dn, "rm_length_m": psd.rm_length_m, "rm_velocity_mps": psd.rm_velocity_mps,
                            "static_head_m": psd.static_head_m, "friction_head_m": psd.friction_head_m})
    # sewer depths only: a wet well floor is deeper by design (its depth is in the pump station notes)
    wet_wells = {s.node for s in layout.sources.values() if s.kind == "ps"}
    max_depth = max([max(p.us_depth, p.ds_depth) for p in pipes]
                    + [nd.depth for n, nd in design.nodes.items() if n not in wet_wells] or [0.0])
    max_ww = max([design.nodes[n].depth for n in wet_wells if n in design.nodes] or [0.0])
    rm_m = sum(r["length_m"] or 0.0 for r in model["rising_mains"])
    info = {
        "run_at": run_at, "nodes": len(model["nodes"]), "tree_nodes": len(m["tree"]),
        "intermediate_acs": m["n_inter"], "conduits": len(model["conduits"]), "pipes": len(pipes),
        "pump_stations": len(model["pump_stations"]), "rising_mains": len(model["rising_mains"]),
        "outlets": sum(1 for s in layout.sources.values() if s.kind == "outlet"),
        "length_m": length, "length_by_dn": dict(sorted(by_dn.items())), "depth_bands": bands,
        "pump_station_list": ps_list, "rising_main_m": rm_m, "adwf_lps": adwf, "gsdf_lps": gsdf,
        "unserved_gsdf_lps": unserved_gsdf, "unserved_nodes": len(layout.unserved),
        "unserved_land_use_rows": m["unserved_rows"], "proposed_land_use_rows": len(model["subcatchments"]),
        "excavation": design.excavation, "max_depth_m": max_depth, "max_wet_well_depth_m": max_ww,
        "id_map_sizes": {"nodes": len(ids), "conduits": len(model["conduits"])}, "node_ids": dict(ids),
        "catchment_cell_m": cell,
    }

    t0 = time.perf_counter()
    con = sqlite3.connect(out_gpkg, timeout=30)
    try:
        con.execute("BEGIN IMMEDIATE")
        ctx = {"run_at": run_at, "ids": ids, "grid": grid, "layout": layout, "design": design, "loads": loads,
               "params": params, "cells": cells, "cell": cell}
        info.update(_write_tables(con, ctx))
        info["issues"] = _store_issues(con, issues, ids, run_at)
        gpkg_tables.drop_table(con, RUNS_TABLE)
        gpkg_tables.create_attribute_table(con, RUNS_TABLE, RUNS_COLUMNS, "Concept plan runs",
                                           "Concept plan: parameters and totals of each run")
        totals = {k: info[k] for k in ("nodes", "conduits", "pump_stations", "rising_mains", "length_m",
                                       "length_by_dn", "adwf_lps", "gsdf_lps", "unserved_gsdf_lps", "excavation",
                                       "max_depth_m")}
        con.execute(f"INSERT INTO {RUNS_TABLE} (run_at, params_json, totals_json, nodes, pipes, length_m, "
                    "pump_stations, rising_main_m, adwf_lps, gsdf_lps, unserved_gsdf_lps, max_depth_m, excavation) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_at, json.dumps(asdict(params), default=str), json.dumps(totals, default=str),
                     info["nodes"], info["conduits"], _round(length, 2), info["pump_stations"], _round(rm_m, 2),
                     _round(adwf, 5), _round(gsdf, 5), _round(unserved_gsdf, 5), _round(max_depth, 3),
                     _round(design.excavation, 2)))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    info["tables"] = list(TABLES)
    timings["tables"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    info["ds50_check"] = _ds50_check(nat, out_gpkg)
    timings["ds50_check"] = time.perf_counter() - t0
    say(f"Wrote {out_gpkg}: {info['nodes']} nodes, {info['conduits']} conduits, {info['pump_stations']} pump station(s)")
    return info


def _ds50_check(nat, path: str) -> dict:
    """Run the engine's DS 50 design / check on the written file (rewrites wwn_results_conduits)."""
    try:
        res = nat.design(path, None, True)
    except Exception as e:  # noqa: BLE001 - reported, not fatal: the model is written
        return {"error": str(e)}
    summ = res.get("summary") or {}
    results = res.get("conduit_results") or []

    def outside_only(r):
        """Fails only on the DS 50 diameter rule: a trunk above DN600 (sized by Colebrook-White, outside DS 50)."""
        fails = [c for c in r.get("checks") or () if str(c.get("result", "")).lower() == "fail"]
        return bool(fails) and all(str(c.get("rule")) == "diameter" for c in fails)

    failing = [r for r in results if str(r.get("result", "")).lower() == "fail"]
    outside = [r for r in failing if outside_only(r)]
    bad = [r.get("conduit_id") for r in failing if not outside_only(r)]
    return {"conduits": summ.get("conduits", len(results)), "pass": summ.get("pass", 0), "warn": summ.get("warn", 0),
            "fail": len(bad), "failing": bad[:10], "outside_ds50": len(outside),
            "outside_dns": sorted({int(r.get("dn") or 0) for r in outside})}


# ------------------------------------------------------------------ summary

def summary_lines(info: dict, params, timings: dict | None = None) -> list:
    """Prose summary lines for the front end."""
    timings = timings or {}
    lines = [f"Concept network: {info['nodes']:,} nodes ({info['intermediate_acs']:,} intermediate ACs), "
             f"{info['conduits']:,} conduits, {info['length_m']:,.0f} m of gravity sewer, "
             f"{info['pump_stations']} pump station(s), {info['rising_main_m']:,.0f} m of rising main, "
             f"{info['outlets']} outlet(s)."]
    if info.get("length_by_dn"):
        lines.append("Length by DN: " + ", ".join(f"DN{dn} {m:,.0f} m" for dn, m in info["length_by_dn"].items()) + ".")
    b = info.get("depth_bands") or {}
    if b:
        lines.append("Depth (deeper end of each pipe): " + ", ".join(
            f"{k} {v['pipes']} pipes ({v['length_m']:,.0f} m)" for k, v in b.items()) +
            f". Deepest sewer invert {info.get('max_depth_m', 0.0):.1f} m (limit {params.max_depth_m:g} m)"
            + (f"; deepest wet well floor {info['max_wet_well_depth_m']:.1f} m" if info.get("max_wet_well_depth_m")
               else "") + ".")
    for p in info.get("pump_station_list", ()):
        lines.append(f"{p['sid']} ({p['reason'] or 'pump station'}): duty {p['duty_lps']:.1f} L/s, rising main "
                     f"DN{p['rm_dn']} {p['rm_length_m']:,.0f} m at {p['rm_velocity_mps']:.2f} m/s, static head "
                     f"{p['static_head_m']:.1f} m.")
    lines.append(f"Load: ADWF {info['adwf_lps']:.1f} L/s, GSDF {info['gsdf_lps']:.1f} L/s; excavation "
                 f"{info['excavation']:,.0f} m.m.")
    if info.get("unserved_gsdf_lps", 0) > 1e-9 or info.get("unserved_nodes"):
        lines.append(f"Unserved: {info['unserved_gsdf_lps']:.2f} L/s GSDF at {info['unserved_nodes']} node(s) with no "
                     f"gravity route to an outlet or pump station ({info['unserved_land_use_rows']} land use "
                     "row(s) not written).")
    else:
        lines.append("All loaded nodes are served.")
    chk = info.get("ds50_check") or {}
    if "error" in chk:
        lines.append(f"DS 50 check did not run: {chk['error']}")
    else:
        line = f"DS 50 check: {chk.get('pass', 0)} pass, {chk.get('warn', 0)} warn, {chk.get('fail', 0)} fail"
        if chk.get("failing"):
            line += " (failing: " + ", ".join(chk["failing"]) + ")"
        if chk.get("outside_ds50"):
            line += (f"; {chk['outside_ds50']} trunk sewer(s) above DN600 "
                     f"({', '.join(f'DN{d}' for d in chk.get('outside_dns', ()))}) are outside DS 50's DN150-600 "
                     "range: sized by Colebrook-White at 2/3 full, check against the trunk sewer criteria")
        lines.append(line + ".")
    if timings:
        keys = [k for k in ("grid", "loads", "route_design", "write", "total") if k in timings]
        if keys:
            lines.append("Timings: " + ", ".join(f"{k} {timings[k]:.1f} s" for k in keys) + ".")
    lines.append("Next: review the layers, Run Simulation / Export to ICM (Ruby).")
    return lines
