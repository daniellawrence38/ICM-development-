"""Concept scheme planning: top-down DS 50 design of a routed tree (pure Python; no qgis / arcpy).

``design`` takes the layout from ``plan_route`` (a parent per grid node, sources = outlets and pump stations) and
sizes every pipe from the heads downstream: invert, grade, DN (Table 4.4 flow bands and Colebrook-White capacity at
the maximum d/D), junction falls (Table 4.8) and obvert matching, drops where the ground is too steep, pump station
wet wells and rising mains, and the nodes deeper than the depth limit (for the next routing round).
"""
from __future__ import annotations

import math

from . import native
from .plan_types import (LARGE_DNS, RISING_MAIN_DNS, Design, Layout, Loads, NodeDesign, Pipe, PlanParams,
                         PumpStationDesign, issue)

_EPS = 1e-9


# ------------------------------------------------------------------ capacity

def native_capacity(ks_mm: float):
    """capacity_fn(dn_mm, grade_1in, depth_ratio) -> L/s from wwnet_native.part_full_flow_lps (memoised)."""
    mod = native.require("part_full_flow_lps")
    cache: dict = {}

    def capacity(dn_mm, grade_1in, depth_ratio):
        key = (int(dn_mm), round(float(grade_1in), 1), round(float(depth_ratio), 4))
        v = cache.get(key)
        if v is None:
            v = float(mod.part_full_flow_lps(key[0], key[1], key[2], float(ks_mm)))
            cache[key] = v
        return v

    return capacity


# ------------------------------------------------------------------ ruleset helpers

def _rows(rs: dict) -> list:
    return sorted(rs["grades"], key=lambda r: r["dn"])


def _row(rs: dict, dn: float) -> dict:
    """The Table 4.4 row of the smallest DN >= dn; DNs above the table use the largest DN's row."""
    rows = _rows(rs)
    for r in rows:
        if r["dn"] >= dn:
            return r
    return rows[-1]


def ds50_dns(rs: dict) -> list:
    """DS 50 Table 4.4 DNs, ascending."""
    return [int(r["dn"]) for r in _rows(rs)]


def min_grade(rs: dict, dn: float) -> float:
    return 1.0 / float(_row(rs, dn)["min_grade_1in"])


def max_grade(rs: dict, dn: float) -> float:
    return 1.0 / float(_row(rs, dn)["max_grade_1in"])


def max_ac_spacing(rs: dict, dn: float) -> float:
    return float(_row(rs, dn)["max_ac_spacing_m"])


def max_d_over_d(rs: dict, dn: float) -> float:
    table = rs["hydraulics"]["max_d_over_D"]
    for k, v in table.items():
        if k != "default":
            try:
                if int(k) == int(dn):
                    return float(v)
            except (TypeError, ValueError):
                continue
    return float(table.get("default", 0.6667))


def ac_fall(rs: dict, ds_dn: int, us_dn: int) -> float:
    """Table 4.8 fall through an access chamber (m); a pair that is not tabulated -> 0.01."""
    for d, u, f in rs["access_chambers"]["falls"]:
        if int(d) == int(ds_dn) and int(u) == int(us_dn):
            return float(f)
    return 0.01


def table44_flow(rs: dict, dn: int, grade: float):
    """Maximum allowable flow (L/s) of the non-conditional Table 4.4 band containing 1 / grade (steeper than every
    band -> the first band; in a gap between bands or flatter than all of them -> the next flatter band, else the
    last). None when the DN is not in the table."""
    row = next((r for r in rs["grades"] if int(r["dn"]) == int(dn)), None)
    if row is None or grade <= 0:
        return None
    bands = [b for b in row["bands"] if not b[3]]
    if not bands:
        return None
    x = 1.0 / grade
    for b in bands:
        if x <= float(b[1]):
            return float(b[2])
    return float(bands[-1][2])


def pipe_capacity(rs: dict, dn: int, grade: float, capacity_fn) -> float:
    """min(Table 4.4 band flow, hydraulic capacity at the maximum d/D) at the given grade (m/m)."""
    cap = capacity_fn(dn, 1.0 / grade, max_d_over_d(rs, dn))
    t = table44_flow(rs, dn, grade)
    return cap if t is None else min(t, cap)


def _dn_ladder(rs: dict) -> list:
    dns = ds50_dns(rs)
    return dns + [d for d in LARGE_DNS if d > dns[-1]]


# ------------------------------------------------------------------ fall estimate for routing

def make_fall_fn(grid, params: PlanParams, rs: dict, flows: dict, loads: Loads, capacity_fn):
    """fall(u, v, length): the minimum fall of a sewer leaving u (flow from the previous design, else the node's
    own GSDF) over ``length``: length x min grade of the DN needed + one access chamber fall."""
    ladder = _dn_ladder(rs)
    small = float(rs["sizing"]["small_commercial_max_ha"])
    dn_cache: dict = {}

    def dn_for(min_dn: int, q: float) -> int:
        key = (min_dn, round(q, 3))
        dn = dn_cache.get(key)
        if dn is None:
            dn = ladder[-1]
            for cand in ladder:
                if cand >= min_dn and pipe_capacity(rs, cand, min_grade(rs, cand), capacity_fn) >= q - _EPS:
                    dn = cand
                    break
            dn_cache[key] = dn
        return dn

    def fall(u, v, length):
        nl = loads.by_node.get(u)
        q = flows.get(u) or (nl.gsdf_lps if nl else 0.0)
        min_dn = 225 if (nl is not None and nl.nonres_ha > small) else 150
        dn = dn_for(min_dn, q)
        # the pipe leaving v: at least this DN; larger when the previous design carried more flow there. The design
        # drops the outgoing invert at v by the Table 4.8 fall or by the obvert match, whichever is more.
        qv = flows.get(v)
        dn_v = max(dn, dn_for(min_dn, qv)) if qv else dn
        return length * min_grade(rs, dn) + max(ac_fall(rs, dn_v, dn), (dn_v - dn) / 1000.0)

    return fall


# ------------------------------------------------------------------ design

def _rising_main(params: PlanParams, q_lps: float, length: float):
    q = q_lps / 1000.0
    dn = RISING_MAIN_DNS[-1]
    flags: list = []
    for cand in RISING_MAIN_DNS:
        if q / (math.pi * (cand / 1000.0) ** 2 / 4.0) <= params.rm_max_velocity_mps + _EPS:
            dn = cand
            break
    else:
        flags.append("RM_HIGH_VELOCITY")
    d = dn / 1000.0
    vel = q / (math.pi * d * d / 4.0)
    head = 10.67 * length * q ** 1.852 / (params.rm_hw_c ** 1.852 * d ** 4.87) if q > 0 else 0.0
    return dn, vel, head, flags


def design(grid, layout: Layout, loads: Loads, params: PlanParams, rs: dict, capacity_fn) -> Design:
    ladder = _dn_ladder(rs)
    last_ds50 = ds50_dns(rs)[-1]
    small = float(rs["sizing"]["small_commercial_max_ha"])
    pm_dn = int(rs["hydraulics"].get("min_dn_receiving_pressure_main", 225))
    c = params.min_cover_m
    out = Design(pipes={}, nodes={}, pump_stations={})
    parent = layout.parent
    ps_at = {s.node: s for s in layout.sources.values() if s.kind == "ps"}
    src_at = {s.node: s for s in layout.sources.values()}

    # combined graph (gravity pipes + pumped links) and Kahn order
    nodes = set(parent)
    nodes.update(src_at)
    down: dict = {}
    for u in list(nodes):
        if u in ps_at:
            d = ps_at[u].discharge_node
            if d is not None:
                down[u] = d
        elif parent.get(u) is not None:
            down[u] = parent[u]
    nodes.update(down.values())
    indeg = {n: 0 for n in nodes}
    for d in down.values():
        indeg[d] += 1
    ready = sorted((n for n in nodes if indeg[n] == 0), reverse=True)
    order: list = []
    while ready:
        n = ready.pop()
        order.append(n)
        d = down.get(n)
        if d is not None:
            indeg[d] -= 1
            if indeg[d] == 0:
                ready.append(d)

    def xy(n):
        return (grid.nodes[n].x, grid.nodes[n].y)

    if len(order) < len(nodes):
        left = sorted(nodes - set(order))
        out.issues.append(issue("error", "DESIGN_CYCLE",
                                f"{len(left)} node(s) form a cycle in the routed tree and were not designed "
                                f"(first: {left[:5]})", "node", left[0], xy(left[0])))

    incoming: dict = {}          # node -> [Pipe arriving by gravity]
    pumped_in: dict = {}         # node -> [duty of each PS discharging here]
    nr_in: dict = {}             # node -> upstream non-residential area arriving from upstream nodes
    pm_in: dict = {}             # node -> a pressure main discharges upstream by gravity
    governing: dict = {}         # node -> upstream node whose pipe set the invert (None: cover / drop)
    ps_pending: list = []

    for u in order:
        nl = loads.by_node.get(u)
        inc = incoming.get(u, [])
        pin = pumped_in.get(u, [])
        z = grid.nodes[u].z
        q = (nl.gsdf_lps if nl else 0.0) + sum(p.flow_lps for p in inc) + sum(pin)
        pumped = sum(p.pumped_lps for p in inc) + sum(pin)
        nonres = (nl.nonres_ha if nl else 0.0) + nr_in.get(u, 0.0)
        pm = bool(pin) or pm_in.get(u, False)
        out.flows[u] = q
        low_in = min((p.ds_invert for p in inc), default=None)

        if u in ps_at:
            s = ps_at[u]
            inlet = low_in if low_in is not None else z - c - 0.15
            start = inlet - params.ps_start_below_inlet_m
            stop = start - params.ps_active_depth_m
            floor = stop - params.ps_stop_above_floor_m
            vol = (3600.0 / params.ps_starts_per_hour) * q / 1000.0 / 4.0
            area = max(vol / params.ps_active_depth_m, 1.0)
            path = list(s.rm_path)
            length = 0.0
            for a, b in zip(path, path[1:]):
                e = grid.edge(a, b)
                if e is not None:
                    length += e.length
            dn, vel, head, flags = _rising_main(params, q, length)
            if q > 0 and vel < params.rm_min_velocity_mps:
                flags.append("RM_LOW_VELOCITY")
                out.issues.append(issue("info", "RM_LOW_VELOCITY",
                                        f"Rising main from {s.sid}: velocity {vel:.2f} m/s at the duty flow is below "
                                        f"{params.rm_min_velocity_mps:g} m/s", "node", u, xy(u)))
            psd = PumpStationDesign(s.sid, u, q, inlet, floor, stop, start, area, s.discharge_node, path, length, dn,
                                    vel, 0.0, head, reason=s.reason, flags=flags)
            out.pump_stations[s.sid] = psd
            out.nodes[u] = NodeDesign(u, z, floor, z - floor, q)
            if s.discharge_node is not None:
                ps_pending.append(psd)
                pumped_in.setdefault(s.discharge_node, []).append(q)
                nr_in[s.discharge_node] = nr_in.get(s.discharge_node, 0.0) + nonres
            continue

        if parent.get(u) is None:
            # outlet (or a stray terminal node)
            inv = low_in if low_in is not None else z - c - 0.15
            out.nodes[u] = NodeDesign(u, z, inv, z - inv, q)
            s = src_at.get(u)
            if s is not None and s.lo is not None and low_in is not None and low_in < s.lo - 1e-6:
                out.issues.append(issue("error", "OUTLET_BELOW_RECEIVING",
                                        f"Sewer arrives at {s.sid} at {low_in:.2f} m AHD, below the receiving "
                                        f"level {s.lo:.2f} m AHD", "node", u, xy(u)))
            continue

        # ---- the pipe leaving u
        v = parent[u]
        prof = grid.profile(u, v)
        e = grid.edge(u, v)
        zv = grid.nodes[v].z
        min_dn = 150
        if nonres > small + _EPS or pm:
            min_dn = 225
        if pm:
            min_dn = max(min_dn, pm_dn)
        if inc:
            min_dn = max(min_dn, max(p.dn for p in inc))
        chosen = None
        for dn in ladder:
            if dn < min_dn:
                continue
            D = dn / 1000.0
            inv_u, gov = z - c - D, None
            for p in inc:
                a = p.ds_invert - ac_fall(rs, dn, p.dn)
                if a < inv_u - _EPS:
                    inv_u, gov = a, p.us
                b = p.ds_invert + p.dn / 1000.0 - D
                if b < inv_u - _EPS:
                    inv_u, gov = b, p.us
            g_cov = max(((inv_u - (zs - c - D)) / s for s, zs in prof if s > 0), default=0.0)
            g = max(min_grade(rs, dn), g_cov)
            flags: list = []
            gmax = max_grade(rs, dn)
            if g > gmax + _EPS:
                inv_u = min(zs - c - D + gmax * s for s, zs in prof if s > 0)
                g = gmax
                gov = None
                flags += ["DROP_AC", "STEEP_GRADE"]
            cap = pipe_capacity(rs, dn, g, capacity_fn)
            chosen = (dn, D, inv_u, g, inv_u - g * e.length, cap, flags, gov)
            if q <= cap + _EPS:
                break
        else:
            dn, cap = chosen[0], chosen[5]
            chosen[6].append("OVER_CAPACITY")
            out.issues.append(issue("error", "OVER_CAPACITY",
                                    f"Flow {q:.1f} L/s exceeds the capacity {cap:.1f} L/s of the largest DN{dn}",
                                    "node", u, xy(u)))
        dn, D, inv_u, g, ds_inv, cap, flags, gov = chosen
        if dn > last_ds50:
            flags.append("OUTSIDE_DS50")
            out.issues.append(issue("info", "OUTSIDE_DS50",
                                    f"DN{dn} is outside DS 50 Table 4.4 (flow {q:.1f} L/s)", "node", u, xy(u)))
        if "STEEP_GRADE" in flags:
            out.issues.append(issue("info", "STEEP_GRADE",
                                    f"Ground too steep: grade limited to 1 in {1 / g:.1f} with a drop AC at the "
                                    f"upstream end of the DN{dn} pipe", "node", u, xy(u)))
        min_cov = min(zs - (inv_u - g * s + D) for s, zs in prof)
        pipe = Pipe(u, v, dn, inv_u, ds_inv, e.length, g, q, pumped, cap, z - inv_u, zv - ds_inv, min_cov,
                    e.factor, flags)
        out.pipes[u] = pipe
        out.nodes[u] = NodeDesign(u, z, inv_u, z - inv_u, q, list(flags))
        governing[u] = gov
        incoming.setdefault(v, []).append(pipe)
        nr_in[v] = nr_in.get(v, 0.0) + nonres
        if pm:
            pm_in[v] = True

    # discharge node inverts are known now: static heads
    for psd in ps_pending:
        nd = out.nodes.get(psd.discharge_node)
        if nd is not None:
            psd.static_head_m = nd.invert - psd.stop_level

    # depth exceedances (upstream first) and lift candidates
    lim = params.max_depth_m
    for u in order:
        nd = out.nodes.get(u)
        if nd is None or u in src_at or u not in out.pipes:
            continue
        if nd.depth > lim + _EPS:
            out.exceedances.append((u, nd.depth))
            nd.flags.append("DEPTH_EXCEEDED")
            out.issues.append(issue("warning", "DEPTH_EXCEEDED",
                                    f"Invert depth {nd.depth:.2f} m exceeds the {lim:g} m limit", "node", u, xy(u)))
            w = governing.get(u)
            if w is not None and w in out.nodes and out.nodes[w].depth <= lim + _EPS and w not in out.lift_nodes:
                out.lift_nodes.append(w)

    for p in out.pipes.values():
        out.length += p.length
        out.excavation += p.length * (p.us_depth + p.ds_depth) / 2.0 * p.factor
    return out
