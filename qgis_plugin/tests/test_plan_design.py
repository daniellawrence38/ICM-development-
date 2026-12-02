"""plan_design: DS 50 top-down design of a routed tree (hand-built grids; no plan_grid / plan_route)."""
from __future__ import annotations

import copy
import math

import pytest

from wwnet.core import native, plan_design as pd, ruleset
from wwnet.core.plan_types import (Grid, GridEdge, GridNode, Layout, Loads, NodeLoad, PlanParams, Source)

M = pd.GRADE_MARGIN          # designed grades are this much steeper than the DS 50 minimum

RS = ruleset.load_ruleset()


def manning(dn_mm, grade_1in, ratio):
    """Fake capacity: Manning n 0.013 full bore (L/s) scaled by the depth ratio."""
    d = dn_mm / 1000.0
    full = (1 / 0.013) * (math.pi * d * d / 4) * (d / 4) ** (2 / 3) * math.sqrt(1.0 / grade_1in)
    return full * 1000.0 * ratio


def make_grid(zs, edges, profiles=None, spacing=100.0):
    nodes = [GridNode(i, i * spacing, 0.0, z) for i, z in enumerate(zs)]
    es, adj = [], {i: [] for i in range(len(zs))}
    for k, (a, b, length) in enumerate(edges):
        prof = (profiles or {}).get((a, b)) or [(0.0, zs[a]), (length, zs[b])]
        es.append(GridEdge(a, b, length, 1.0, prof))
        adj[a].append((b, k))
        adj[b].append((a, k))
    return Grid(spacing, nodes, es, adj)


def line(zs, loads, extra_sources=(), profiles=None, nonres=None, length=100.0):
    """A straight line 0 -> 1 -> ... -> n-1 (outlet at the last node)."""
    n = len(zs)
    grid = make_grid(zs, [(i, i + 1, length) for i in range(n - 1)], profiles)
    parent = {i: i + 1 for i in range(n - 1)}
    parent[n - 1] = None
    out = Source("OUT1", "outlet", n - 1, lo=-100.0)
    layout = Layout(parent, {i: "OUT1" for i in range(n)}, {"OUT1": out})
    return grid, layout, mk_loads(loads, nonres)


def mk_loads(gsdf, nonres=None):
    by = {n: NodeLoad(gsdf_lps=q) for n, q in (gsdf or {}).items()}
    for n, ha in (nonres or {}).items():
        by.setdefault(n, NodeLoad()).nonres_ha = ha
    return Loads(by_node=by, demand=None)


def run(grid, layout, loads, **kw):
    params = PlanParams(**kw)
    return pd.design(grid, layout, loads, params, RS, manning)


# ------------------------------------------------------------------ helpers

def test_rule_helpers():
    assert pd.ds50_dns(RS) == [150, 225, 300, 375, 450, 600]
    assert pd.min_grade(RS, 150) == pytest.approx(1 / 200)
    assert pd.min_grade(RS, 750) == pytest.approx(1 / 800)
    assert pd.max_grade(RS, 150) == pytest.approx(1 / 5)
    assert pd.max_ac_spacing(RS, 300) == 150
    assert pd.max_d_over_d(RS, 150) == 0.5
    assert pd.max_d_over_d(RS, 300) == pytest.approx(0.6667)
    rs2 = copy.deepcopy(RS)
    rs2["hydraulics"]["max_d_over_D"] = {150: 0.5, "default": 0.7}
    assert pd.max_d_over_d(rs2, 150) == 0.5 and pd.max_d_over_d(rs2, 225) == 0.7
    assert pd.ac_fall(RS, 225, 150) == 0.09
    assert pd.ac_fall(RS, 150, 300) == 0.01          # not tabulated


def test_table44_and_capacity():
    assert pd.table44_flow(RS, 150, 1 / 150) == 6
    assert pd.table44_flow(RS, 150, 1 / 100) == 8
    assert pd.table44_flow(RS, 150, 1 / 30) == 8     # steeper than every band -> first
    assert pd.table44_flow(RS, 225, 1 / 300) == 22
    assert pd.table44_flow(RS, 750, 1 / 800) is None
    # hydraulic capacity governs / table governs
    assert pd.pipe_capacity(RS, 150, 1 / 200, manning) == pytest.approx(manning(150, 200, 0.5))
    assert pd.pipe_capacity(RS, 150, 1 / 200, manning) < 6
    assert pd.pipe_capacity(RS, 150, 1 / 200, lambda *a: 99.0) == 6
    assert pd.pipe_capacity(RS, 750, 1 / 800, lambda *a: 99.0) == 99.0


def test_native_capacity():
    if native.get() is None:
        pytest.skip("wwnet_native not installed")
    cap = pd.native_capacity(1.0)
    q = cap(150, 200.0, 0.5)
    assert 5.0 < q < 8.0
    assert cap(150, 200.04, 0.50001) == q            # memoised on the rounded key


# ------------------------------------------------------------------ design

def test_flat_line_min_grade():
    grid, layout, loads = line([100.0] * 5, {0: 0.5, 1: 0.5, 2: 0.5, 3: 0.5})
    d = run(grid, layout, loads)
    step = 100 * (1 / 200 + M) + 0.01
    for i in range(4):
        p = d.pipes[i]
        assert p.dn == 150 and p.grade == pytest.approx(1 / 200 + M)
        assert p.us_depth == pytest.approx(1.35 + step * i)
        assert p.ds_depth == pytest.approx(1.35 + 100 * (1 / 200 + M) + step * i)
        assert p.min_cover == pytest.approx(1.2 + step * i)
    assert d.pipes[0].flow_lps == pytest.approx(0.5) and d.pipes[3].flow_lps == pytest.approx(2.0)
    assert d.nodes[4].invert == pytest.approx(d.pipes[3].ds_invert)
    assert d.flows[4] == pytest.approx(2.0)
    assert d.length == pytest.approx(400)
    assert d.excavation == pytest.approx(sum(100 * (p.us_depth + p.ds_depth) / 2 for p in d.pipes.values()))
    assert not d.exceedances and not d.issues


def test_steep_ground_follows_surface():
    zs = [100.0, 90.0, 80.0, 70.0]
    grid, layout, loads = line(zs, {0: 0.5})
    d = run(grid, layout, loads)
    p = d.pipes[0]
    assert p.grade == pytest.approx(0.1)
    assert p.min_cover == pytest.approx(1.2)
    assert p.us_depth == pytest.approx(1.35)
    assert "STEEP_GRADE" not in p.flags
    for i in (1, 2):
        assert d.pipes[i].grade == pytest.approx(0.1, abs=2e-3)   # the 0.01 m AC fall eases it


def test_too_steep_drops():
    grid, layout, loads = line([100.0, 60.0], {0: 0.5})        # 1 in 2.5, limit 1 in 5
    d = run(grid, layout, loads)
    p = d.pipes[0]
    assert p.grade == pytest.approx(0.2)
    assert "DROP_AC" in p.flags and "STEEP_GRADE" in p.flags
    assert p.min_cover >= 1.2 - 1e-9
    assert any(i["code"] == "STEEP_GRADE" and i["severity"] == "info" for i in d.issues)


def test_dip_sets_the_arrival_and_drops_the_start():
    """A 2 m dip mid-pipe: the sewer runs at minimum grade under the dip (highest possible arrival, so nothing
    downstream is dragged deeper) and starts lower: a drop at the upstream AC."""
    prof = {(0, 1): [(0.0, 100.0), (50.0, 98.0), (100.0, 100.0)]}
    grid, layout, loads = line([100.0, 100.0], {0: 0.5}, profiles=prof)
    d = run(grid, layout, loads)
    p = d.pipes[0]
    g = 1 / 200 + M
    assert p.grade == pytest.approx(g)
    assert p.min_cover == pytest.approx(1.2)
    assert p.ds_invert == pytest.approx(98.0 - 1.35 - g * 50)
    assert p.us_invert == pytest.approx(p.ds_invert + g * 100)
    assert "DROP_AC" in p.flags
    assert any(i["code"] == "DROP_AC" for i in d.issues)


def test_pipe_line_and_arrival_cap():
    prof = [(0.0, 100.0), (50.0, 98.0), (100.0, 100.0)]
    g, start, arrive = pd.pipe_line(prof, 100.0, 98.65, 1.35, 1.2, 0.15, 0.005, 0.2)
    assert (g, arrive) == (pytest.approx(0.005), pytest.approx(96.65 - 0.25))
    assert start == pytest.approx(arrive + 0.5)
    assert pd.arrival_cap(prof, 100.0, 1.2, 0.15, 0.005) == pytest.approx(96.4)
    # falling ground: the pipe follows it at minimum cover
    g, start, arrive = pd.pipe_line([(0.0, 100.0), (100.0, 90.0)], 100.0, 98.65, 1.35, 1.2, 0.15, 0.005, 0.2)
    assert (g, start, arrive) == (pytest.approx(0.1), pytest.approx(98.65), pytest.approx(88.65))


def _junction(la, lb, lj, zb=101.0):
    """A(0) and B(1) -> J(2) -> outlet O(3)."""
    grid = make_grid([100.0, zb, 100.0, 100.0], [(0, 2, 100.0), (1, 2, 100.0), (2, 3, 100.0)])
    layout = Layout({0: 2, 1: 2, 2: 3, 3: None}, {i: "OUT1" for i in range(4)},
                    {"OUT1": Source("OUT1", "outlet", 3, lo=-100.0)})
    return grid, layout, mk_loads({0: la, 1: lb, 2: lj})


def test_junction_fall_table_48():
    grid, layout, loads = _junction(1.0, 1.0, 10.0)
    d = run(grid, layout, loads)
    assert d.pipes[0].dn == 150 and d.pipes[1].dn == 150 and d.pipes[2].dn == 225
    # A is the deeper arrival: fall 0.09 (DN225 out, DN150 in) governs over the obvert drop 0.075
    assert d.pipes[2].us_invert == pytest.approx(d.pipes[0].ds_invert - 0.09)
    assert d.pipes[2].us_invert < d.pipes[1].ds_invert
    assert d.flows[2] == pytest.approx(12.0)


def test_junction_obvert_matching():
    grid, layout, loads = _junction(1.0, 1.0, 25.0)
    d = run(grid, layout, loads)
    assert d.pipes[2].dn == 300
    # DN300 out / DN150 in: obvert match (0.15) beats the Table 4.8 fall (0.14)
    assert d.pipes[2].us_invert == pytest.approx(d.pipes[0].ds_invert + 0.15 - 0.30)


def test_dn_never_decreases_downstream():
    grid, layout, loads = line([100.0] * 6, {0: 30.0, 3: 0.2})
    d = run(grid, layout, loads)
    dns = [d.pipes[i].dn for i in range(5)]
    assert dns == sorted(dns) and dns[0] >= 300
    assert d.pipes[4].dn == dns[0] and d.pipes[4].flow_lps == pytest.approx(30.2)


def test_over_capacity_and_outside_ds50():
    grid, layout, loads = line([100.0, 100.0], {0: 500.0})
    d = run(grid, layout, loads)
    assert d.pipes[0].dn > 600 and "OUTSIDE_DS50" in d.pipes[0].flags
    grid, layout, loads = line([100.0, 100.0], {0: 1.0e7})
    d = run(grid, layout, loads)
    assert d.pipes[0].dn == 1500 and "OVER_CAPACITY" in d.pipes[0].flags
    assert any(i["code"] == "OVER_CAPACITY" and i["severity"] == "error" for i in d.issues)


def test_nonresidential_forces_dn225():
    grid, layout, loads = line([100.0] * 4, {0: 0.5}, nonres={0: 0.6})
    d = run(grid, layout, loads)
    assert [d.pipes[i].dn for i in range(3)] == [225, 225, 225]
    grid, layout, loads = line([100.0] * 4, {0: 0.5}, nonres={0: 0.4})
    d = run(grid, layout, loads)
    assert [d.pipes[i].dn for i in range(3)] == [150, 150, 150]
    # area accumulates downstream: two 0.3 ha parcels
    grid, layout, loads = line([100.0] * 4, {0: 0.5}, nonres={0: 0.3, 2: 0.3})
    d = run(grid, layout, loads)
    assert [d.pipes[i].dn for i in range(3)] == [150, 150, 225]


def test_depth_exceedance_and_lift():
    grid, layout, loads = line([100.0] * 20, {0: 0.5})
    d = run(grid, layout, loads, max_depth_m=6.0)
    step = 100 * (1 / 200 + M) + 0.01
    assert d.nodes[9].depth == pytest.approx(1.35 + 9 * step) and d.nodes[9].depth <= 6.0
    assert [n for n, _ in d.exceedances] == list(range(10, 20))   # 10-18, then the sewer arriving at outlet 19
    assert all(dep > 6.0 for _, dep in d.exceedances)
    assert d.lift_nodes == [9]
    assert sum(1 for i in d.issues if i["code"] == "DEPTH_EXCEEDED") == 10


def test_exceedance_without_incoming_adds_no_lift():
    grid, layout, loads = line([100.0, 100.0], {0: 0.5})
    d = run(grid, layout, loads, max_depth_m=1.0)                 # the head itself is 1.35 m deep
    # the head is too deep, and so is the sewer arriving at the outlet; a lift cannot help either
    assert d.exceedances == [(0, pytest.approx(1.35)), (1, pytest.approx(1.35 + 100 * (1 / 200 + M)))]
    assert d.lift_nodes == []


def _ps_case(**kw):
    """head 0 -> 1 -> PS wet well 2 ==rising main (2-3-4)==> 4 -> outlet 5."""
    zs = [100.0] * 6
    grid = make_grid(zs, [(0, 1, 100.0), (1, 2, 100.0), (2, 3, 100.0), (3, 4, 100.0), (4, 5, 100.0)])
    ps = Source("PS01", "ps", 2, lo=0.0, order=1, discharge_node=4, rm_path=[2, 3, 4], reason="low_point")
    out = Source("OUT1", "outlet", 5, lo=kw.pop("lo", -100.0))
    layout = Layout({0: 1, 1: 2, 2: None, 4: 5, 5: None}, {0: "PS01", 1: "PS01", 2: "PS01", 4: "OUT1", 5: "OUT1"},
                    {"OUT1": out, "PS01": ps})
    return grid, layout, mk_loads({0: 12.0, 1: 0.5}), kw


def test_pump_station_and_rising_main():
    grid, layout, loads, kw = _ps_case()
    params = PlanParams(max_depth_m=3.0)        # the sewer arrives ~2.4 m deep; the wet well floor is deeper
    d = pd.design(grid, layout, loads, params, RS, manning)
    q = 12.5
    ps = d.pump_stations["PS01"]
    assert ps.duty_lps == pytest.approx(q) and ps.reason == "low_point" and ps.discharge_node == 4
    assert ps.inlet_invert == pytest.approx(d.pipes[1].ds_invert)
    assert ps.start_level == pytest.approx(ps.inlet_invert - 0.1)
    assert ps.stop_level == pytest.approx(ps.start_level - 1.0)
    assert ps.floor_level == pytest.approx(ps.stop_level - 0.3)
    assert ps.wet_well_area_m2 == pytest.approx(max(360 * q / 1000 / 4 / 1.0, 1.0))
    assert d.nodes[2].invert == pytest.approx(ps.floor_level)
    assert 100.0 - ps.floor_level > 3.0
    assert 2 not in [n for n, _ in d.exceedances]                 # wet well depth is not an exceedance
    assert ps.rm_length_m == pytest.approx(200.0)
    assert ps.rm_dn == 150
    assert ps.rm_velocity_mps == pytest.approx(0.0125 / (math.pi * 0.15 ** 2 / 4))
    assert "RM_LOW_VELOCITY" in ps.flags
    assert any(i["code"] == "RM_LOW_VELOCITY" for i in d.issues)
    friction = 10.67 * 200 * 0.0125 ** 1.852 / (140.0 ** 1.852 * 0.15 ** 4.87)
    assert ps.friction_head_m == pytest.approx(friction)
    assert ps.static_head_m == pytest.approx(d.nodes[4].invert - ps.stop_level)


def test_pumped_flow_downstream():
    grid, layout, loads, _ = _ps_case()
    loads.by_node[4] = NodeLoad(gsdf_lps=1.0)
    d = run(grid, layout, loads)
    assert d.flows[4] == pytest.approx(13.5)
    p = d.pipes[4]
    assert p.flow_lps == pytest.approx(13.5) and p.pumped_lps == pytest.approx(12.5)
    assert p.dn >= 225                                           # receives a pressure main (4.2.1(l))
    assert d.pipes[1].pumped_lps == 0.0
    # the first gravity pipes upstream of the pump station are not affected
    assert d.pipes[0].dn >= 225 and d.pipes[0].flow_lps == pytest.approx(12.0)


def test_outlet_below_receiving_level():
    grid, layout, loads = line([100.0] * 3, {0: 0.5})
    layout.sources["OUT1"].lo = 99.0
    d = run(grid, layout, loads)
    assert any(i["code"] == "OUTLET_BELOW_RECEIVING" and i["severity"] == "error" for i in d.issues)


def test_cycle_reported():
    grid = make_grid([100.0] * 4, [(0, 1, 100.0), (1, 2, 100.0), (2, 3, 100.0)])
    layout = Layout({0: 1, 1: 0, 2: 3, 3: None}, {}, {"OUT1": Source("OUT1", "outlet", 3, lo=-100.0)})
    d = run(grid, layout, mk_loads({0: 1.0, 2: 1.0}))
    assert any(i["code"] == "DESIGN_CYCLE" and i["severity"] == "error" for i in d.issues)
    assert 2 in d.pipes and 0 not in d.pipes and 1 not in d.pipes


# ------------------------------------------------------------------ routing fall estimate

def test_make_fall_fn_uses_previous_flows():
    grid, layout, loads = line([100.0] * 3, {0: 1.0})
    fall = pd.make_fall_fn(grid, PlanParams(), RS, {}, loads, manning)
    assert fall(0, 1, 100.0) == pytest.approx(100 * (1 / 200 + M) + 0.01)
    assert fall(1, 2, 100.0) == pytest.approx(100 * (1 / 200 + M) + 0.01)       # no load, no flow: DN150
    fall2 = pd.make_fall_fn(grid, PlanParams(), RS, {0: 8.0, 1: 8.0}, loads, manning)
    assert fall2(0, 1, 100.0) == pytest.approx(100 * (1 / 300 + M) + 0.01)      # DN225 needed for 8 L/s
    assert fall2(1, 2, 50.0) == pytest.approx(50 * (1 / 300 + M) + 0.01)
    loads.by_node[0].nonres_ha = 0.8
    fall3 = pd.make_fall_fn(grid, PlanParams(), RS, {}, loads, manning)
    assert fall3(0, 1, 100.0) == pytest.approx(100 * (1 / 300 + M) + 0.01)      # large commercial: DN225 minimum
