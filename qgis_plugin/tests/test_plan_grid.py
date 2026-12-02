"""core/plan_grid.py: candidate grid for the concept sewer planner."""
import math
import time

import pytest

from wwnet.core import plan_grid, raster
from wwnet.core.demand import Rings
from wwnet.core.plan_types import Outlet, PlanInputs, PlanParams


def sq(x0, y0, x1, y1):
    return [[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]]


def slope(x, y):
    return 50 - 0.01 * x


def make(boundary=None, outlets=(), exclude=(), avoid=(), dem=None, **kw):
    dem = dem or raster.from_function(slope, -500, -500, 1500, 1500, 10.0)
    inputs = PlanInputs(zones=[], rcodes=[], dem=dem, outlets=list(outlets),
                        boundary=[sq(-10, -10, 1010, 1010)] if boundary is None else boundary,
                        exclude=list(exclude), avoid=list(avoid))
    params = PlanParams(grid_spacing_m=100.0, **kw)
    return inputs, params


def codes(issues):
    return [i["code"] for i in issues]


def along(grid, e, k, n=100):
    a, b = grid.nodes[e.a], grid.nodes[e.b]
    return a.x + (b.x - a.x) * k / n, a.y + (b.y - a.y) * k / n


def test_basic_lattice_and_edges():
    grid, issues = plan_grid.build_grid(*make())
    assert len(grid.nodes) == 121
    assert all(n.idx == k for k, n in enumerate(grid.nodes))
    n = grid.nodes[0]
    assert (n.x, n.y, n.i, n.j) == (0.0, 0.0, 0, 0) and n.z == pytest.approx(50.0)
    # 11x11 lattice: 2*11*10 orthogonal + 2*10*10 diagonal
    assert len(grid.edges) == 220 + 200
    assert "NO_GRID_NODES" not in codes(issues)
    for k, e in enumerate(grid.edges):
        assert e.a < e.b and e.factor == 1.0
        assert (e.b, k) in grid.adj[e.a] and (e.a, k) in grid.adj[e.b]


def test_diagonals_off_gives_only_four_neighbour_edges():
    grid, _ = plan_grid.build_grid(*make(diagonals=False))
    assert len(grid.edges) == 220
    for e in grid.edges:
        a, b = grid.nodes[e.a], grid.nodes[e.b]
        assert e.length == pytest.approx(100.0) and (a.x == b.x or a.y == b.y)


def test_profile_chainage_and_orientation():
    grid, _ = plan_grid.build_grid(*make(profile_step_m=30.0))
    e = next(e for e in grid.edges if grid.nodes[e.a].y == 0 and grid.nodes[e.b].y == 0
             and grid.nodes[e.a].x == 100 and grid.nodes[e.b].x == 200)
    # 100 m / 30 m -> 4 segments of 25 m
    assert [round(c, 6) for c, _ in e.profile] == [0.0, 25.0, 50.0, 75.0, 100.0]
    assert e.profile[0][1] == pytest.approx(49.0) and e.profile[-1][1] == pytest.approx(48.0)
    assert [z for _c, z in e.profile] == pytest.approx([49.0 - 0.01 * c for c, _ in e.profile])
    rev = grid.profile(e.b, e.a)
    assert [round(c, 6) for c, _ in rev] == [0.0, 25.0, 50.0, 75.0, 100.0]
    assert rev[0][1] == pytest.approx(48.0) and rev[-1][1] == pytest.approx(49.0)
    assert grid.profile(e.a, e.b) == e.profile
    with pytest.raises(KeyError):
        grid.profile(0, 120)
    diag = next(e for e in grid.edges if abs(e.length - 100 * math.sqrt(2)) < 1e-6)
    assert diag.profile[0][0] == 0.0 and diag.profile[-1][0] == pytest.approx(diag.length)


def test_exclude_square_removes_nodes_and_crossing_edges():
    ex = {"name": "wetland", "rings": sq(420, 420, 650, 650)}
    grid, issues = plan_grid.build_grid(*make(exclude=[ex]))
    poly = Rings(ex["rings"])
    # lattice nodes (500,500), (600,500), (500,600), (600,600) are inside
    assert len(grid.nodes) == 121 - 4
    assert not any(poly.contains(n.x, n.y) for n in grid.nodes)
    for e in grid.edges:
        for k in range(401):
            assert not poly.contains(*along(grid, e, k, 400))
    ids = {(n.x, n.y): n.idx for n in grid.nodes}
    # the diagonal (400,600)-(500,700)... only clips the square's top-left corner (cut ~42 m): it must be gone
    assert (500, 700) in ids and grid.edge(ids[(400, 600)], ids[(500, 700)]) is None
    assert grid.edge(ids[(400, 600)], ids[(400, 700)]) is not None
    assert any(i["code"] == "GRID_SUMMARY" and "4 in Exclude" in i["message"] for i in issues)


def test_avoid_factor_on_crossing_edges_only():
    av = {"name": "road", "rings": sq(350, -10, 450, 1010), "factor": 3.0}
    low = {"name": "low", "rings": sq(700, -10, 800, 1010), "factor": 0.5}
    grid, _ = plan_grid.build_grid(*make(avoid=[av, low]))
    poly = Rings(av["rings"])
    n_hit = 0
    for e in grid.edges:
        hit = any(poly.contains(*along(grid, e, k)) for k in range(101))
        assert e.factor == (3.0 if hit else 1.0)
        n_hit += hit
    assert 0 < n_hit < len(grid.edges)


def test_outlet_outside_boundary_connects():
    grid, issues = plan_grid.build_grid(*make(outlets=[Outlet("OUT1", -50.0, 500.0)]))
    idx = grid.outlet_nodes["OUT1"]
    n = grid.nodes[idx]
    assert idx == 121 and n.outlet_id == "OUT1" and n.i is None and n.z == pytest.approx(50.5)
    near = {v for v, _k in grid.adj[idx]}
    # lattice nodes within 150 m of (-50, 500)
    assert {(grid.nodes[v].x, grid.nodes[v].y) for v in near} == {(0, 400), (0, 500), (0, 600), (100, 500)}
    assert "OUTLET_NOT_CONNECTED" not in codes(issues)
    e = grid.edge(idx, next(v for v in near if grid.nodes[v].x == 0 and grid.nodes[v].y == 500))
    assert e.a < e.b and e.profile[-1][0] == pytest.approx(50.0)


def test_coincident_outlet_reuses_lattice_node():
    o = Outlet("EX1", 300.2, 400.0, invert=40.0, existing=True)
    grid, issues = plan_grid.build_grid(*make(outlets=[o]))
    idx = grid.outlet_nodes["EX1"]
    assert idx < 121 and grid.nodes[idx].outlet_id == "EX1"
    assert (grid.nodes[idx].x, grid.nodes[idx].y) == (300.0, 400.0)
    assert len(grid.nodes) == 121 and "OUTLET_NOT_CONNECTED" not in codes(issues)


def test_unreachable_outlet_reports_error():
    grid, issues = plan_grid.build_grid(*make(outlets=[Outlet("FAR", 5000.0, 5000.0)]))
    bad = [i for i in issues if i["code"] == "OUTLET_NOT_CONNECTED"]
    assert len(bad) == 1 and bad[0]["severity"] == "error" and bad[0]["object_type"] == "node"
    assert bad[0]["object_id"] == str(grid.outlet_nodes["FAR"])
    assert "OUTLET_NO_DEM" in codes(issues)           # off the DEM: level taken from the nearest node
    assert grid.adj[grid.outlet_nodes["FAR"]] == []


def test_outlet_blocked_by_exclude():
    ex = {"name": "wall", "rings": sq(-80, -100, -20, 1100)}
    _grid, issues = plan_grid.build_grid(*make(outlets=[Outlet("OUT1", -100.0, 500.0)], exclude=[ex]))
    assert "OUTLET_NOT_CONNECTED" in codes(issues)


def test_holes_are_excluded():
    poly = sq(-10, -10, 1010, 1010) + sq(350, 350, 650, 650)
    grid, issues = plan_grid.build_grid(*make(boundary=[poly]))
    assert len(grid.nodes) == 121 - 9                 # 400, 500, 600 in x and y
    assert not any(350 < n.x < 650 and 350 < n.y < 650 for n in grid.nodes)
    hole = Rings(sq(350, 350, 650, 650))
    for e in grid.edges:
        for k in range(101):
            assert not hole.contains(*along(grid, e, k))
    ids = {(n.x, n.y): n.idx for n in grid.nodes}
    assert grid.edge(ids[(300, 500)], ids[(700, 500)] if (700, 500) in ids else 0) is None
    assert any(i["code"] == "GRID_SUMMARY" and "9 outside" in i["message"] for i in issues)


def test_dem_no_data_drops_nodes():
    dem = raster.from_function(lambda x, y: None if 300 <= x <= 520 else slope(x, y), -500, -500, 1500, 1500, 10.0)
    grid, issues = plan_grid.build_grid(*make(dem=dem))
    assert grid.nodes and not any(320 <= n.x <= 500 for n in grid.nodes)
    assert any(i["code"] == "GRID_SUMMARY" and "without DEM" in i["message"] for i in issues)
    for e in grid.edges:
        assert all(dem.sample(*along(grid, e, k)) is not None for k in range(0, 101, 10))


def test_no_grid_nodes_error():
    dem = raster.from_function(lambda x, y: None, -500, -500, 1500, 1500, 10.0)
    grid, issues = plan_grid.build_grid(*make(dem=dem))
    assert grid.nodes == [] and "NO_GRID_NODES" in codes(issues)


def test_boundary_defaults_to_zone_polygons():
    inputs, params = make(boundary=[])
    inputs.zones = [{"id": 1, "zone": "R20", "rings": sq(-10, -10, 510, 510)}]
    grid, _ = plan_grid.build_grid(inputs, params)
    assert len(grid.nodes) == 36


def test_log_gets_one_line():
    lines = []
    plan_grid.build_grid(*make(), log=lines.append)
    assert len(lines) == 1 and "121" in lines[0]


def test_performance_1000_ha():
    # 3.16 km square (~1,000 ha) at 100 m, two exclude polygons of 300 vertices, an Avoid strip, an outlet
    side = 3162.0
    dem = raster.from_function(lambda x, y: 50 - 0.002 * x + 0.001 * y, -100, -100, side + 100, side + 100, 20.0)

    def blob(cx, cy, r, n=300):
        pts = []
        for k in range(n):
            a = 2 * math.pi * k / n
            rr = r * (1 + 0.2 * math.sin(7 * a))
            pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
        return [pts]

    inputs = PlanInputs(zones=[], rcodes=[], dem=dem, outlets=[Outlet("OUT1", -30.0, 1500.0)],
                        boundary=[sq(0, 0, side, side)],
                        exclude=[{"name": "a", "rings": blob(900, 900, 400)},
                                 {"name": "b", "rings": blob(2200, 2000, 500)}],
                        avoid=[{"name": "r", "rings": sq(1500, 0, 1560, side), "factor": 2.0}])
    t0 = time.perf_counter()
    grid, issues = plan_grid.build_grid(inputs, PlanParams(grid_spacing_m=100.0))
    dt = time.perf_counter() - t0
    assert len(grid.nodes) > 800 and len(grid.edges) > 3000
    assert dt < 8.0, f"build_grid took {dt:.1f} s"
    assert "OUTLET_NOT_CONNECTED" not in codes(issues)
