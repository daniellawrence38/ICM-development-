"""Concept scheme planning, step 1: the candidate grid (pure Python, stdlib only; no qgis / arcpy).

``build_grid`` lays a lattice over the study area, drops nodes inside Exclude polygons or without a DEM value, joins
neighbouring nodes with edges carrying a DEM profile and an Avoid factor, and attaches the outlets.

Point classification (inside the study area / inside an Exclude polygon / Avoid factor) is cached on a helper grid:
a helper cell that no polygon edge touches has one answer for all its points (taken at its centre), and cells that an
edge touches fall back to exact point-in-polygon tests, so the result is exact at polygon edges.
"""
from __future__ import annotations

import math

from .demand import PolygonIndex, Rings
from .plan_types import Grid, GridEdge, GridNode, PlanInputs, PlanParams, issue

OUTLET_SNAP_M = 0.5


def _rings_list(polys) -> list:
    out = []
    for p in polys or ():
        r = Rings(p)
        if r:
            out.append(r)
    return out


class _Field:
    """at(x, y) -> (in study area, in exclude, Avoid factor) with a helper-cell cache."""

    def __init__(self, boundary: list, exclude: list, avoid: list, cell: float):
        self.c = cell
        self.ic = 1.0 / cell
        self.pb = PolygonIndex([(1.0, r) for r in boundary], 100.0)
        self.pe = PolygonIndex([(1.0, r) for r in exclude], 100.0)
        self.pa = PolygonIndex(avoid, 100.0)       # items (factor, Rings)
        self.edge_cells: set = set()
        self.cache: dict = {}
        ic = self.ic
        mark = self.edge_cells.add
        for poly in list(boundary) + list(exclude) + [r for _f, r in avoid]:
            for ring in poly.rings:
                for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
                    n = max(1, int(math.ceil(math.hypot(x1 - x0, y1 - y0) / (0.5 * cell))))
                    for k in range(n + 1):
                        t = k / n
                        kx = math.floor((x0 + (x1 - x0) * t) * ic)
                        ky = math.floor((y0 + (y1 - y0) * t) * ic)
                        for dx in (-1, 0, 1):
                            for dy in (-1, 0, 1):
                                mark((kx + dx, ky + dy))

    def exact(self, x: float, y: float) -> tuple:
        f = max(self.pa.find(x, y), default=1.0)
        return (bool(self.pb.find(x, y)), bool(self.pe.find(x, y)), f if f > 1.0 else 1.0)

    def at(self, x: float, y: float) -> tuple:
        key = (math.floor(x * self.ic), math.floor(y * self.ic))
        if key in self.edge_cells:
            return self.exact(x, y)
        s = self.cache.get(key)
        if s is None:
            c = self.c
            s = self.cache[key] = self.exact((key[0] + 0.5) * c, (key[1] + 0.5) * c)
        return s


def _edge(field: _Field, dem, ax, ay, az, bx, by, bz, fa, fb, step, boundary: bool):
    """(profile, factor, length) of the straight edge a -> b, or None when an interior sample (or the midpoint) is
    outside the study area (when ``boundary``), in an Exclude area or without a DEM value. The end points are
    checked by the caller. n = ceil(L / step) segments; first sample at 0, last at L."""
    dx, dy = bx - ax, by - ay
    length = math.hypot(dx, dy)
    n = max(1, int(math.ceil(length / step - 1e-9)))
    at = field.at
    sample = dem.sample
    factor = fa if fa > fb else fb
    prof = [(0.0, az)]
    for k in range(1, n):
        t = k / n
        x, y = ax + dx * t, ay + dy * t
        inb, exc, f = at(x, y)
        if exc or (boundary and not inb):
            return None
        z = sample(x, y)
        if z is None:
            return None
        if f > factor:
            factor = f
        prof.append((length * t, z))
    if n % 2 == 1:                       # the midpoint is not a sample when n is odd: test it too
        mx, my = ax + dx * 0.5, ay + dy * 0.5
        inb, exc, f = at(mx, my)
        if exc or (boundary and not inb) or sample(mx, my) is None:
            return None
        if f > factor:
            factor = f
    prof.append((length, bz))
    return prof, factor, length


def build_grid(inputs: PlanInputs, params: PlanParams, log=None) -> tuple:
    """Build the candidate ``Grid``. Returns (grid, issues)."""
    issues: list = []
    s = float(params.grid_spacing_m)
    if s <= 0:
        raise ValueError("grid_spacing_m must be positive")
    step = float(params.profile_step_m) if params.profile_step_m and params.profile_step_m > 0 else s
    dem = inputs.dem

    polys = list(inputs.boundary) or [z["rings"] for z in inputs.zones]
    boundary = _rings_list(polys)
    exclude = _rings_list(e["rings"] for e in inputs.exclude)
    avoid = []
    for a in inputs.avoid:
        r = Rings(a["rings"])
        if r:
            avoid.append((max(1.0, float(a.get("factor") or 1.0)), r))
    field = _Field(boundary, exclude, avoid, max(5.0, min(25.0, s / 4.0, step * 2.0)))

    nodes: list = []
    nfac: list = []                      # Avoid factor at each node
    lattice: dict = {}
    n_out = n_exc = n_dem = 0
    if boundary:
        x0 = min(r.bbox[0] for r in boundary)
        y0 = min(r.bbox[1] for r in boundary)
        x1 = max(r.bbox[2] for r in boundary)
        y1 = max(r.bbox[3] for r in boundary)
        for i in range(math.ceil(x0 / s), math.floor(x1 / s) + 1):
            x = i * s
            for j in range(math.ceil(y0 / s), math.floor(y1 / s) + 1):
                y = j * s
                inb, exc, f = field.at(x, y)
                if not inb:
                    n_out += 1
                    continue
                if exc:
                    n_exc += 1
                    continue
                z = dem.sample(x, y)
                if z is None:
                    n_dem += 1
                    continue
                lattice[(i, j)] = len(nodes)
                nodes.append(GridNode(len(nodes), x, y, float(z), i, j))
                nfac.append(f)
    msg = (f"Grid lattice: {len(nodes):,} nodes kept; dropped {n_exc:,} in Exclude areas, {n_out:,} outside the "
           f"study area and {n_dem:,} without DEM values")
    if nodes:
        issues.append(issue("info", "GRID_SUMMARY", msg))
    else:
        issues.append(issue("error", "NO_GRID_NODES",
                            "No grid nodes remain inside the study area after removing Exclude areas and points "
                            "without DEM values. Check the boundary, the DEM extent and the grid spacing."))

    edges: list = []
    adj: dict = {n.idx: [] for n in nodes}

    def add_edge(a: int, b: int, res: tuple):
        adj[a].append((b, len(edges)))
        adj[b].append((a, len(edges)))
        edges.append(GridEdge(a, b, res[2], res[1], res[0]))

    nbrs = [(1, 0), (0, 1)] + ([(1, 1), (1, -1)] if params.diagonals else [])
    for (i, j), a in lattice.items():
        for di, dj in nbrs:
            b = lattice.get((i + di, j + dj))
            if b is None:
                continue
            lo, hi = (a, b) if a < b else (b, a)
            p, q = nodes[lo], nodes[hi]
            r = _edge(field, dem, p.x, p.y, p.z, q.x, q.y, q.z, nfac[lo], nfac[hi], step, True)
            if r is not None:
                add_edge(lo, hi, r)

    grid = Grid(s, nodes, edges, adj)
    reach_m = params.outlet_connect_m if params.outlet_connect_m else 1.5 * s
    reach = int(math.ceil(reach_m / s)) + 1
    for o in inputs.outlets:
        ci, cj = int(round(o.x / s)), int(round(o.y / s))
        hit = lattice.get((ci, cj))
        if hit is not None and math.hypot(nodes[hit].x - o.x, nodes[hit].y - o.y) <= OUTLET_SNAP_M:
            if nodes[hit].outlet_id is None:
                nodes[hit].outlet_id = o.outlet_id
            grid.outlet_nodes[o.outlet_id] = hit
            continue
        near = []
        for di in range(-reach, reach + 1):
            for dj in range(-reach, reach + 1):
                k = lattice.get((ci + di, cj + dj))
                if k is not None:
                    d = math.hypot(nodes[k].x - o.x, nodes[k].y - o.y)
                    if d <= reach_m:
                        near.append((d, k))
        idx = len(nodes)
        z = dem.sample(o.x, o.y)
        if z is None:
            if lattice:
                k = min(lattice.values(), key=lambda m: (nodes[m].x - o.x) ** 2 + (nodes[m].y - o.y) ** 2)
                z, src = nodes[k].z, f"the nearest grid node ({nodes[k].z:.2f} m)"
            else:
                z, src = 0.0, "0 m (no grid nodes)"
            issues.append(issue("warning", "OUTLET_NO_DEM",
                                f"Outlet {o.outlet_id} has no DEM value; its ground level is taken from {src}.",
                                "node", idx, (o.x, o.y)))
        node = GridNode(idx, float(o.x), float(o.y), float(z), None, None, o.outlet_id)
        nodes.append(node)
        _inb, exc, f = field.at(o.x, o.y)
        nfac.append(f)
        adj[idx] = []
        grid.outlet_nodes[o.outlet_id] = idx
        connected = 0
        if not exc:
            for _d, k in sorted(near):
                p = nodes[k]
                r = _edge(field, dem, p.x, p.y, p.z, node.x, node.y, node.z, nfac[k], f, step, False)
                if r is not None:
                    add_edge(k, idx, r)
                    connected += 1
        if connected == 0:
            issues.append(issue("error", "OUTLET_NOT_CONNECTED",
                                f"Outlet {o.outlet_id} cannot be connected to the grid: no grid node within "
                                f"{reach_m:g} m is reachable without crossing an Exclude area or ground without "
                                f"DEM values.", "node", idx, (o.x, o.y)))
    if log:
        log(f"{msg}; {len(edges):,} edges")
    return grid, issues
