"""Concept scheme planning, steps 2-3: grid loads and gravity / pump station routing (pure Python, stdlib only).

``grid_loads``  proposed land use -> DS 50 loads per grid node (``demand.calculate`` with one degenerate "sewer" per
                lattice node, so every land-use sample goes to its nearest grid node).
``route``       multi-source label-setting from the outlets (and forced lift pump stations) over the grid: the label
                ``lo(u)`` is the lowest invert allowed at u so that a gravity sewer can reach a source; a node is
                feasible while ``lo(u) <= z(u) - min_cover - 0.15`` (a DN150 head at minimum cover). Loaded nodes left
                unserved get low-point pump stations greedily (best served load first, each with a rising main to the
                nearest node served by another source).
``prune``       drop branches with no load.
"""
from __future__ import annotations

import heapq
import math

from . import demand
from .plan_types import Layout, Loads, NodeLoad, Source, issue

LENGTH_WEIGHT = 0.002          # m of label per weighted metre of path: a tie-break that makes Avoid factors repel
DN150_HEAD = 0.15              # DN150 pipe height used in the feasibility test (m)
MAX_EVALUATIONS = 4000         # cap on pump station candidate evaluations per route() call
_INF = float("inf")


# ------------------------------------------------------------------ loads

def grid_loads(grid, inputs, params, rs) -> Loads:
    sewers = [{"conduit_id": str(n.idx), "us_node_id": str(n.idx), "coords": [(n.x, n.y), (n.x, n.y)]}
              for n in grid.nodes if n.outlet_id is None]
    rules = demand.Rules.from_template(inputs.rules_config)
    opts = demand.Options(max_distance_m=1.5 * grid.spacing, region=params.region, ground=params.ground,
                          split_code=params.split_code, polygon_cell_m=0)
    result = demand.calculate(inputs.zones, inputs.rcodes, sewers, rules, opts, rs)
    sdf = float(((rs or {}).get("loading") or {}).get("sdf_factor", 1.5))
    by_node: dict = {}
    for row in result.subcatchments:
        try:
            idx = int(row["outlet_node_id"])
        except (KeyError, TypeError, ValueError):
            continue
        nl = by_node.setdefault(idx, NodeLoad())
        adwf = float(row.get("adwf_lps") or 0.0)
        area = float(row.get("net_area_ha") or 0.0)
        nl.adwf_lps += adwf
        nl.gsdf_lps += adwf * sdf
        nl.area_ha += area
        if row.get("land_use") != "residential":
            nl.nonres_ha += area
        nl.rows.append(row)
    return Loads(by_node=by_node, demand=result, issues=list(result.issues))


# ------------------------------------------------------------------ label setting

class _Fall:
    """Cached fall_fn(u, v, L): the design's fall depends only on the previous iteration."""

    def __init__(self, fn):
        self.fn = fn
        self.cache: dict = {}
        self.capfn = getattr(fn, "arrival_cap", None)
        self.caps: dict = {}

    def cap(self, u, v):
        """Highest arrival invert at v of a sewer from u (None: no limit); the design module's ``arrival_cap``."""
        if self.capfn is None:
            return None
        k = (u, v)
        c = self.caps.get(k)
        if c is None:
            c = self.caps[k] = float(self.capfn(u, v))
        return c

    def __call__(self, u, v, length):
        k = (u, v)
        f = self.cache.get(k)
        if f is None:
            f = self.cache[k] = float(self.fn(u, v, length))
        return f


def _search(grid, fall, params, seeds, allowed=None):
    """Label-setting from ``seeds`` [(node, lo, sid)], restricted to the set ``allowed`` if given.
    Returns {node: (lo, parent, sid)} for settled (feasible) nodes; seeds have parent None."""
    nodes = grid.nodes
    adj = grid.adj
    edges = grid.edges
    bend = params.bend_penalty
    max_depth = params.max_depth_m
    head = params.min_cover_m + DN150_HEAD
    seed_nodes = {s[0] for s in seeds}
    rec: dict = {}      # node -> (key, lo, parent, sid, cost, direction)
    heap = []
    for n, lo, sid in seeds:
        rec[n] = (lo, lo, None, sid, 0.0, None)
        heap.append((lo, n))
    heapq.heapify(heap)
    settled: dict = {}
    while heap:
        key, v = heapq.heappop(heap)
        if v in settled:
            continue
        r = rec[v]
        if key > r[0]:
            continue
        lov, sid, cost_v, dir_v = r[1], r[3], r[4], r[5]
        settled[v] = (lov, r[2], sid)
        nv = nodes[v]
        for u, ei in adj.get(v, ()):
            if u in settled or u in seed_nodes or (allowed is not None and u not in allowed):
                continue
            e = edges[ei]
            nu = nodes[u]
            length = e.length
            arr = fall.cap(u, v) if isinstance(fall, _Fall) else None
            if arr is not None and arr < lov - 1e-6:
                continue                # a dip in the ground would make the sewer arrive below v's label
            cand = lov + fall(u, v, length)
            floor = nu.z - max_depth
            if cand < floor:
                cand = floor
            if cand > nu.z - head:
                continue
            dx, dy = nv.x - nu.x, nv.y - nu.y
            dl = math.hypot(dx, dy) or 1.0
            d = (dx / dl, dy / dl)
            w = length * e.factor
            if dir_v is not None and d[0] * dir_v[0] + d[1] * dir_v[1] < 0.999:
                w *= 1.0 + bend
            cost = cost_v + w
            k = cand + LENGTH_WEIGHT * cost
            old = rec.get(u)
            if old is None or k < old[0]:
                rec[u] = (k, cand, v, sid, cost, d)
                heapq.heappush(heap, (k, u))
    return settled


def _components(grid, nodes_set):
    """Connected components (sorted lists, ordered by smallest idx) of ``nodes_set`` over grid edges."""
    seen: set = set()
    out = []
    for s in sorted(nodes_set):
        if s in seen:
            continue
        comp = [s]
        seen.add(s)
        stack = [s]
        while stack:
            a = stack.pop()
            for b, _ in grid.adj.get(a, ()):
                if b in nodes_set and b not in seen:
                    seen.add(b)
                    comp.append(b)
                    stack.append(b)
        out.append(sorted(comp))
    return out


def _dist_field(grid, starts):
    """Multi-source Dijkstra over any grid edges (cost length x factor): (dist, nxt), nxt[n] the next node towards
    the nearest start."""
    dist = {s: 0.0 for s in starts}
    nxt: dict = {s: None for s in starts}
    heap = [(0.0, s) for s in sorted(starts)]
    heapq.heapify(heap)
    done: set = set()
    while heap:
        d, v = heapq.heappop(heap)
        if v in done:
            continue
        done.add(v)
        for u, ei in grid.adj.get(v, ()):
            if u in done:
                continue
            e = grid.edges[ei]
            nd = d + e.length * e.factor
            if nd < dist.get(u, _INF):
                dist[u] = nd
                nxt[u] = v
                heapq.heappush(heap, (nd, u))
    return dist, nxt


def _rm_path(nxt, p):
    path = [p]
    while nxt.get(path[-1]) is not None:
        path.append(nxt[path[-1]])
    return path


def _rm_length(grid, path):
    total = 0.0
    for a, b in zip(path, path[1:]):
        e = grid.edge(a, b)
        total += e.length if e is not None else 0.0
    return total


def route(grid, loads, params, fall_fn, outlets, forced_ps=(), log=None) -> Layout:
    say = log or (lambda _t: None)
    fall = _Fall(fall_fn)
    nodes = grid.nodes
    issues: list = []
    sources: dict = {}
    seeds: list = []
    loaded = {n for n, nl in loads.by_node.items() if nl.gsdf_lps > 0 and 0 <= n < len(nodes)}

    def xy(n):
        return (nodes[n].x, nodes[n].y)

    for o in outlets:
        n = grid.outlet_nodes.get(o.outlet_id)
        if n is None:
            issues.append(issue("error", "OUTLET_NOT_IN_GRID",
                                f"Outlet {o.outlet_id} has no grid node (not connected to the grid); skipped.",
                                "outlet", o.outlet_id, (o.x, o.y)))
            continue
        z = nodes[n].z
        if o.invert is None:
            lo = z - params.min_cover_m - DN150_HEAD
            issues.append(issue("warning", "OUTLET_INVERT_ASSUMED",
                                f"Outlet {o.outlet_id} has no invert level: assumed {lo:.2f} m AHD (ground "
                                f"{z:.2f} - cover {params.min_cover_m:g} - DN150).", "node", n, xy(n)))
        else:
            lo = float(o.invert)
        sources[o.outlet_id] = Source(sid=o.outlet_id, kind="outlet", node=n, lo=lo, order=0, outlet=o)
        seeds.append((n, lo, o.outlet_id))

    seed_nodes = {s[0] for s in seeds}
    forced: list = []
    k = 0
    for n in forced_ps:
        if n in seed_nodes or not (0 <= n < len(nodes)):
            continue
        k += 1
        sid = f"{params.ps_prefix}{k:02d}"
        lo = nodes[n].z - params.max_depth_m
        sources[sid] = Source(sid=sid, kind="ps", node=n, lo=lo, order=1, reason="lift")
        seeds.append((n, lo, sid))
        seed_nodes.add(n)
        forced.append(sid)

    settled = _search(grid, fall, params, seeds)
    parent = {n: r[1] for n, r in settled.items()}
    source_of = {n: r[2] for n, r in settled.items()}
    lo_map = {n: r[0] for n, r in settled.items()}

    def chain_hits(sid_from, target):
        seen = set()
        s = sid_from
        while s is not None and s not in seen:
            if s == target:
                return True
            seen.add(s)
            dn = sources[s].discharge_node
            s = source_of.get(dn) if dn is not None else None
        return False

    # discharge of forced lifts: nearest node served by another source whose chain does not lead back
    for sid in forced:
        src = sources[sid]
        dist = {src.node: 0.0}
        prev: dict = {src.node: None}
        heap = [(0.0, src.node)]
        done: set = set()
        found = None
        while heap:
            d, v = heapq.heappop(heap)
            if v in done:
                continue
            done.add(v)
            sv = source_of.get(v)
            if v != src.node and sv is not None and sv != sid and not chain_hits(sv, sid):
                found = v
                break
            for u, ei in grid.adj.get(v, ()):
                e = grid.edges[ei]
                nd = d + e.length * e.factor
                if u not in done and nd < dist.get(u, _INF):
                    dist[u] = nd
                    prev[u] = v
                    heapq.heappush(heap, (nd, u))
        if found is None:
            issues.append(issue("error", "PS_NO_DISCHARGE", f"{sid} (lift) has no node to discharge to.", "node",
                                src.node, xy(src.node)))
            continue
        path = [found]
        while prev[path[-1]] is not None:
            path.append(prev[path[-1]])
        path.reverse()
        src.discharge_node = found
        src.rm_path = path
        gs = sum(loads.by_node[n].gsdf_lps for n in loaded if source_of.get(n) == sid)
        issues.append(issue("info", "PS_PLACED",
                            f"{sid}: lift pump station (depth limit {params.max_depth_m:g} m), serves GSDF "
                            f"{gs:.1f} L/s, rising main {_rm_length(grid, path):.0f} m.", "node", src.node,
                            xy(src.node)))

    # low-point pump stations, greedy rounds
    evals = 0
    dead: set = set()
    n_low = 0
    while True:
        unserved = {n for n in range(len(nodes)) if n not in parent and n not in dead}
        comps = [c for c in _components(grid, unserved) if any(n in loaded for n in c)]
        if not comps:
            break
        dist, nxt = _dist_field(grid, list(parent))
        placed = []
        for comp in comps:
            cset = set(comp)
            by_z = sorted(comp, key=lambda n: (nodes[n].z, n))
            cands = by_z[:params.ps_candidates]
            border = [n for n in by_z if any(b in parent for b, _ in grid.adj.get(n, ()))]
            cands += [n for n in border[:params.ps_candidates] if n not in cands]
            best = None
            for _attempt in (0, 1):
                for p in cands:
                    if p not in dist or evals >= MAX_EVALUATIONS:
                        continue
                    evals += 1
                    res = _search(grid, fall, params, [(p, nodes[p].z - params.max_depth_m, "?")], allowed=cset)
                    load = sum(loads.by_node[n].gsdf_lps for n in res if n in loaded)
                    if load <= 0:
                        continue
                    key = (-load, dist[p], nodes[p].z, p)
                    if best is None or key < best[0]:
                        best = (key, p, res, load)
                if best is not None:
                    break
                lowl = sorted((n for n in comp if n in loaded), key=lambda n: (nodes[n].z, n))
                cands = lowl[:params.ps_candidates]
            if best is None:
                dead.update(comp)
            else:
                placed.append(best)
        if not placed:
            break
        placed.sort(key=lambda b: b[1])
        for _key, p, res, load in placed:
            n_low += 1
            sid = f"{params.ps_prefix}{k + n_low:02d}"
            path = _rm_path(nxt, p)
            sources[sid] = Source(sid=sid, kind="ps", node=p, lo=nodes[p].z - params.max_depth_m, order=1,
                                  discharge_node=path[-1], rm_path=path, reason="low_point")
            for n, (lo, par, _s) in res.items():
                parent[n] = par
                source_of[n] = sid
                lo_map[n] = lo
            issues.append(issue("info", "PS_PLACED",
                                f"{sid}: low-point pump station, serves GSDF {load:.1f} L/s, rising main "
                                f"{_rm_length(grid, path):.0f} m.", "node", p, xy(p)))
            say(f"{sid} at node {p}: GSDF {load:.1f} L/s")
        if evals >= MAX_EVALUATIONS:
            issues.append(issue("warning", "PS_EVAL_CAP", "Pump station candidate evaluation cap reached."))
            break

    left = sorted(n for n in loaded if n not in parent)
    for comp in _components(grid, set(left)):
        gs = sum(loads.by_node[n].gsdf_lps for n in comp)
        issues.append(issue("warning", "UNSERVED",
                            f"{len(comp)} loaded grid node(s) (GSDF {gs:.1f} L/s) cannot be served by gravity or a "
                            "pump station within the depth limit.", "node", comp[0], xy(comp[0])))

    _set_orders(grid, sources, source_of, issues)
    return Layout(parent=parent, source_of=source_of, sources=sources, lo=lo_map, unserved=left, issues=issues)


def _set_orders(grid, sources, source_of, issues):
    """Source.order = 1 + order of the source serving the discharge node (topological); cycles are broken."""
    state: dict = {}

    def order(sid, stack):
        s = sources[sid]
        if s.kind == "outlet":
            return 0
        if sid in state:
            return state[sid]
        if sid in stack:
            return None
        stack.append(sid)
        tgt = source_of.get(s.discharge_node) if s.discharge_node is not None else None
        o = 0 if tgt is None else order(tgt, stack)
        stack.pop()
        if o is None:
            return None
        state[sid] = 1 + o
        return state[sid]

    for sid, s in sources.items():
        if s.kind == "outlet":
            continue
        o = order(sid, [])
        if o is None:
            nd = grid.nodes
            issues.append(issue("error", "PS_CYCLE", f"{sid}: the pump station discharge chain is circular.", "node",
                                s.node, (nd[s.node].x, nd[s.node].y)))
            outs = sorted(((nd[n].x - nd[s.node].x) ** 2 + (nd[n].y - nd[s.node].y) ** 2, n)
                          for n, sd in source_of.items() if sources[sd].kind == "outlet")
            if outs:
                s.discharge_node = outs[0][1]
                s.rm_path = [s.node, outs[0][1]]
            state[sid] = o = 1
        s.order = o


# ------------------------------------------------------------------ prune

def prune(layout: Layout, loads: Loads) -> Layout:
    keep: set = set()
    seeds = [s.node for s in layout.sources.values() if s.node in layout.parent]
    seeds += [n for n, nl in loads.by_node.items() if n in layout.parent and nl.gsdf_lps > 0]
    seeds += [s.discharge_node for s in layout.sources.values()
              if s.discharge_node is not None and s.discharge_node in layout.parent]
    for n in seeds:
        while n is not None and n not in keep:
            keep.add(n)
            n = layout.parent.get(n)
    return Layout(parent={n: p for n, p in layout.parent.items() if n in keep},
                  source_of={n: s for n, s in layout.source_of.items() if n in keep},
                  sources=layout.sources, lo=dict(layout.lo), unserved=list(layout.unserved),
                  issues=list(layout.issues))
