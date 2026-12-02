from __future__ import annotations

import time

from wwnet.core import plan_route, ruleset
from wwnet.core.plan_types import (Grid, GridEdge, GridNode, Loads, NodeLoad, Outlet, PlanInputs, PlanParams)

SP = 100.0


def fall_fn(u, v, length):
    return length / 200 + 0.01


def make_grid(nx, ny, zfn, outlet_ij=((0, 0),), spacing=SP, diagonals=True):
    nodes, index = [], {}
    for j in range(ny):
        for i in range(nx):
            idx = len(nodes)
            index[(i, j)] = idx
            nodes.append(GridNode(idx, i * spacing, j * spacing, float(zfn(i * spacing, j * spacing)), i, j))
    outlet_nodes = {}
    for k, ij in enumerate(outlet_ij):
        n = nodes[index[ij]]
        n.outlet_id = f"OUT{k + 1}"
        outlet_nodes[n.outlet_id] = n.idx
    edges, adj = [], {n.idx: [] for n in nodes}
    steps = [(1, 0), (0, 1)] + ([(1, 1), (1, -1)] if diagonals else [])
    for (i, j), a in index.items():
        for di, dj in steps:
            b = index.get((i + di, j + dj))
            if b is None:
                continue
            na, nb = nodes[a], nodes[b]
            length = ((na.x - nb.x) ** 2 + (na.y - nb.y) ** 2) ** 0.5
            lo, hi = (a, b) if a < b else (b, a)
            e = GridEdge(lo, hi, length, 1.0, [(0.0, nodes[lo].z), (length, nodes[hi].z)])
            adj[a].append((b, len(edges)))
            adj[b].append((a, len(edges)))
            edges.append(e)
    return Grid(spacing, nodes, edges, adj, outlet_nodes)


def all_loads(grid, g=1.0, skip=()):
    return Loads({n.idx: NodeLoad(adwf_lps=g / 1.5, gsdf_lps=g, area_ha=1.0) for n in grid.nodes
                  if n.outlet_id is None and n.idx not in skip}, None)


def outlets_of(grid, invert=None):
    return [Outlet(oid, grid.nodes[n].x, grid.nodes[n].y, invert) for oid, n in grid.outlet_nodes.items()]


def chain_end(layout, n):
    seen = set()
    while layout.parent[n] is not None:
        assert n not in seen
        seen.add(n)
        n = layout.parent[n]
    return n


def check_basic(grid, loads, layout):
    for n in loads.by_node:
        assert n in layout.parent or n in layout.unserved
    for n, p in layout.parent.items():
        end = chain_end(layout, n)
        assert layout.source_of[n] == next(s.sid for s in layout.sources.values() if s.node == end)
        if p is not None:
            assert layout.lo[n] >= layout.lo[p] - 1e-9
            assert layout.lo[n] <= grid.nodes[n].z - 1.2 - 0.15 + 1e-9
    for s in layout.sources.values():
        if s.kind == "ps":
            assert s.discharge_node is not None and s.rm_path[0] == s.node and s.rm_path[-1] == s.discharge_node
            assert layout.sources[layout.source_of[s.discharge_node]].order < s.order
        else:
            assert s.order == 0


def codes(layout):
    return [i["code"] for i in layout.issues]


def test_sloping_plane_all_gravity():
    grid = make_grid(8, 8, lambda x, y: 100 + 0.02 * (x + y))
    loads = all_loads(grid)
    lay = plan_route.route(grid, loads, PlanParams(), fall_fn, outlets_of(grid))
    assert not lay.unserved
    assert [s for s in lay.sources.values() if s.kind == "ps"] == []
    assert len(lay.parent) == len(grid.nodes)
    check_basic(grid, loads, lay)
    assert all(chain_end(lay, n) == grid.outlet_nodes["OUT1"] for n in lay.parent)
    assert "OUTLET_INVERT_ASSUMED" in codes(lay)


def test_flat_strip_needs_pump_stations():
    grid = make_grid(31, 1, lambda x, y: 50.0)          # 3 km
    loads = all_loads(grid)
    p = PlanParams(max_depth_m=6.0)
    lay = plan_route.route(grid, loads, p, fall_fn, outlets_of(grid, invert=50.0 - 2.0))
    ps = [s for s in lay.sources.values() if s.kind == "ps"]
    assert ps
    assert not lay.unserved
    check_basic(grid, loads, lay)
    assert [s.sid for s in ps] == [f"PS{k:02d}" for k in range(1, len(ps) + 1)]
    for s in ps:
        assert s.reason == "low_point" and s.order >= 1


def test_basin_behind_ridge_gets_low_point_ps():
    def zf(x, y):
        # outlet at x = 0 (low); ridge at x = 500..600; bowl beyond
        if x <= 400:
            return 90 + 0.02 * x
        if x <= 600:
            return 98 + 0.05 * (x - 400)
        return 108 - 0.04 * (x - 600) if x <= 1000 else 92 + 0.04 * (x - 1000)

    grid = make_grid(17, 3, zf)
    loads = all_loads(grid)
    p = PlanParams(max_depth_m=4.0)
    lay = plan_route.route(grid, loads, p, fall_fn, outlets_of(grid, invert=84.0))
    assert not lay.unserved
    ps = [s for s in lay.sources.values() if s.kind == "ps"]
    assert len(ps) == 1
    s = ps[0]
    assert grid.nodes[s.node].x >= 800
    assert layout_src(lay, s.discharge_node) == "OUT1"
    check_basic(grid, loads, lay)


def layout_src(lay, n):
    return lay.source_of[n]


def test_forced_ps_becomes_lift_source():
    grid = make_grid(8, 8, lambda x, y: 100 + 0.02 * (x + y))
    loads = all_loads(grid)
    forced = 4 * 8 + 4
    lay = plan_route.route(grid, loads, PlanParams(), fall_fn, outlets_of(grid), forced_ps=[forced])
    s = lay.sources["PS01"]
    assert s.node == forced and s.reason == "lift" and s.order == 1
    assert lay.parent[forced] is None and lay.source_of[forced] == "PS01"
    assert any(src == "PS01" for n, src in lay.source_of.items() if n != forced)
    assert layout_src(lay, s.discharge_node) == "OUT1"
    check_basic(grid, loads, lay)
    lo = lay.lo[forced]
    assert abs(lo - (grid.nodes[forced].z - 6.0)) < 1e-9


def test_unreachable_island_unserved():
    grid = make_grid(5, 1, lambda x, y: 100 + 0.02 * x)
    # island: a node with no edges
    idx = len(grid.nodes)
    grid.nodes.append(GridNode(idx, 5000.0, 5000.0, 90.0, 50, 50))
    grid.adj[idx] = []
    loads = all_loads(grid)
    lay = plan_route.route(grid, loads, PlanParams(), fall_fn, outlets_of(grid, invert=95.0))
    assert lay.unserved == [idx]
    assert "UNSERVED" in codes(lay)
    assert idx not in lay.parent


def test_outlet_invert_assumed_and_too_high():
    grid = make_grid(6, 1, lambda x, y: 100 + 0.01 * x)
    loads = all_loads(grid)
    lay = plan_route.route(grid, loads, PlanParams(), fall_fn, outlets_of(grid))
    assert "OUTLET_INVERT_ASSUMED" in codes(lay)
    assert lay.sources["OUT1"].lo == 100 - 1.2 - 0.15
    # outlet invert so high nothing can drain to it
    lay = plan_route.route(grid, loads, PlanParams(), fall_fn, outlets_of(grid, invert=100.0))
    assert "OUTLET_INVERT_ASSUMED" not in codes(lay)
    assert lay.unserved or any(s.kind == "ps" for s in lay.sources.values())
    for n, p in lay.parent.items():
        if p is not None:
            assert lay.lo[n] >= lay.lo[p]
    for n in lay.parent:
        if grid.nodes[n].outlet_id is None:
            assert lay.lo[n] <= grid.nodes[n].z - 1.35 + 1e-9
    check_basic(grid, loads, lay)


def test_prune_drops_unloaded_keeps_discharge_paths():
    grid = make_grid(8, 8, lambda x, y: 100 + 0.02 * (x + y))
    corner = 7 * 8 + 7
    forced = 4 * 8 + 4
    loads = Loads({corner: NodeLoad(adwf_lps=1.0, gsdf_lps=1.5)}, None)
    lay = plan_route.route(grid, loads, PlanParams(), fall_fn, outlets_of(grid), forced_ps=[forced])
    assert len(lay.parent) == len(grid.nodes)
    pr = plan_route.prune(lay, loads)
    assert corner in pr.parent
    ps = pr.sources["PS01"]
    n = ps.discharge_node
    while n is not None:
        assert n in pr.parent
        n = pr.parent[n]
    assert forced in pr.parent
    assert len(pr.parent) < len(lay.parent)
    leaves = set(pr.parent) - {p for p in pr.parent.values() if p is not None}
    for leaf in leaves:
        assert leaf in (corner, forced, ps.discharge_node)
    assert set(pr.source_of) == set(pr.parent)
    assert pr.sources is lay.sources


def test_grid_loads_residential():
    grid = make_grid(7, 7, lambda x, y: 100.0, outlet_ij=((0, 0),))
    ring = [(150.0, 150.0), (450.0, 150.0), (450.0, 450.0), (150.0, 450.0), (150.0, 150.0)]
    inputs = PlanInputs(zones=[{"id": 1, "zone": "Residential", "rings": [ring]}],
                        rcodes=[{"id": 1, "rcode": "R20", "rings": [ring]}], dem=None, outlets=[])
    rs = ruleset.load_ruleset()
    loads = plan_route.grid_loads(grid, inputs, PlanParams(region="south", ground="dry"), rs)
    area_ha = 300 * 300 / 10000.0
    expected = area_ha * 70 * 180 / 86400
    adwf = sum(nl.adwf_lps for nl in loads.by_node.values())
    gsdf = sum(nl.gsdf_lps for nl in loads.by_node.values())
    assert abs(adwf - expected) / expected < 0.01
    assert abs(gsdf - 1.5 * adwf) < 1e-9
    assert abs(sum(nl.area_ha for nl in loads.by_node.values()) - area_ha) / area_ha < 0.01
    assert all(nl.nonres_ha == 0 for nl in loads.by_node.values())
    assert grid.outlet_nodes["OUT1"] not in loads.by_node
    assert loads.demand is not None and isinstance(loads.issues, list)


def test_performance_3000_nodes():
    # rolling terrain with several bowls
    import math

    def zf(x, y):
        return 100 + 6 * math.sin(x / 500.0) * math.cos(y / 600.0) + 0.002 * x

    grid = make_grid(55, 55, zf)
    loads = all_loads(grid)
    t0 = time.perf_counter()
    lay = plan_route.route(grid, loads, PlanParams(max_depth_m=4.0), fall_fn, outlets_of(grid, invert=96.0))
    dt = time.perf_counter() - t0
    check_basic(grid, loads, lay)
    assert dt < 30
    print(f"route {len(grid.nodes)} nodes: {dt:.1f} s, {sum(s.kind == 'ps' for s in lay.sources.values())} PS, "
          f"{len(lay.unserved)} unserved")
