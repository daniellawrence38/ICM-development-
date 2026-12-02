"""Concept scheme planning: the orchestrator (pure Python; no qgis / arcpy). See ``plan_types`` for the pipeline.

``run(inputs, params, out_gpkg)`` builds the candidate grid, loads it with the proposed land use, then loops
route -> design (``params.max_iterations``): each routing takes the previous design's flows for its fall estimates
and every node the design found deeper than ``max_depth_m`` becomes a forced lift pump station. The best iteration
(least unserved load, fewest depth exceedances, fewest pump stations, least excavation) is written as a WWNet model.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import plan_design, plan_grid, plan_model, plan_route, ruleset
from .plan_types import Design, Layout, Loads, PlanInputs, PlanParams


class Cancelled(RuntimeError):
    """The front end asked to stop (``cancelled()`` returned True)."""


@dataclass
class PlanResult:
    gpkg: str
    lines: list                        # summary messages for the front end
    info: dict                         # counts and totals (also stored in wwn_plan_runs)
    issues: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)


def _score(layout: Layout, design: Design, loads: Loads) -> tuple:
    unserved = sum(loads.by_node[n].gsdf_lps for n in layout.unserved if n in loads.by_node)
    n_ps = sum(1 for s in layout.sources.values() if s.kind == "ps")
    return (round(unserved, 6), len(design.exceedances), n_ps, round(design.excavation, 3))


def _attempt(grid, loads, params, rs, cap, outlets, forced, flows, dns):
    fall = plan_design.make_fall_fn(grid, params, rs, flows, loads, cap, dns)
    layout = plan_route.route(grid, loads, params, fall, outlets, forced_ps=list(forced))
    layout = plan_route.prune(layout, loads)
    design = plan_design.design(grid, layout, loads, params, rs, cap)
    return layout, design


def _merge_estimates(design: Design, flows: dict, dns: dict) -> tuple:
    """The larger flow / DN per node of the estimates so far and this design."""
    flows, dns = dict(flows), dict(dns)
    for n, q in design.flows.items():
        if q > flows.get(n, 0.0):
            flows[n] = q
    for n, pipe in design.pipes.items():
        if pipe.dn > dns.get(n, 0):
            dns[n] = pipe.dn
    return flows, dns


def optimise(grid, loads: Loads, params: PlanParams, rs: dict, cap, outlets, log=None, cancelled=None,
             deadline: float | None = None) -> tuple:
    """Route / design rounds, then a pump station prune pass. Returns (layout, design) of the best attempt.

    Phase A: the routing estimates every fall at the node's own DN (DN150 at 1 in 200 for most nodes: steep, so
    safe) and each round only adds forced lift pump stations where the design went deeper than the limit, so the
    tree hardly changes between rounds and the rounds settle. Phase B: one re-route with the falls of the design's
    real DNs (flatter trunk grades reach further by gravity) - kept only if it scores better (no more unserved load
    or depth exceedances, fewer pump stations / less excavation), with its own lift rounds. Last, every lift station
    is tried without (most recent first) and dropped when nothing gets worse and a pump station goes."""
    say = log or (lambda _t: None)
    stop = cancelled or (lambda: False)
    rounds = max(1, params.max_iterations)
    best = None
    n = 0

    def late():
        return deadline is not None and time.perf_counter() > deadline

    def lift_rounds(phase, forced, flows, dns):
        nonlocal best, n
        forced = list(forced)
        result = None
        for _ in range(rounds):
            if stop():
                raise Cancelled("cancelled during routing")
            n += 1
            layout, design = _attempt(grid, loads, params, rs, cap, outlets, forced, flows, dns)
            score = _score(layout, design, loads)
            say(f"Round {n} ({phase}): {score[2]} pump station(s), {score[1]} depth exceedance(s), unserved GSDF "
                f"{score[0]:.2f} L/s, excavation {design.excavation:,.0f} m.m")
            result = (score, layout, design, list(forced), flows, dns)
            if best is None or score < best[0]:
                best = result
            new_lifts = [m for m in design.lift_nodes if m not in forced]
            if not design.exceedances or not new_lifts or late():
                break
            forced.extend(new_lifts)
        return result

    lift_rounds("A", [], {}, {})
    if not late():
        _s, _l, des_a, forced_a, flows_a, dns_a = best
        flows_b, dns_b = _merge_estimates(des_a, flows_a, dns_a)
        lift_rounds("B", forced_a, flows_b, dns_b)
    if late():
        say("Time limit reached: keeping the best round so far.")

    score, layout, design, forced, flows, dns = best
    lifts = [s.node for s in layout.sources.values() if s.kind == "ps" and s.reason == "lift"]
    removed = 0
    for m in reversed(lifts):
        if stop() or late():
            break
        trial = [k for k in forced if k != m]
        lay2, des2 = _attempt(grid, loads, params, rs, cap, outlets, trial, flows, dns)
        s2 = _score(lay2, des2, loads)
        if (s2[0], s2[1]) <= (score[0], score[1]) and s2[2] < score[2]:
            score, layout, design, forced = s2, lay2, des2, trial
            removed += 1
    if removed:
        say(f"Pump station prune: {removed} lift station(s) not needed; {score[2]} pump station(s) left, "
            f"{score[1]} depth exceedance(s).")
    return layout, design


def run(inputs: PlanInputs, params: PlanParams | None = None, out_gpkg: str = "", log=None, cancelled=None,
        overwrite: bool = True, capacity_fn=None) -> PlanResult:
    """Plan a concept network and write it to ``out_gpkg`` (a new WWNet GeoPackage).

    log(text): progress messages; cancelled() -> bool: checked between stages; capacity_fn(dn_mm, grade_1in,
    depth_ratio) -> L/s overrides the wwnet_native Colebrook-White capacity (tests)."""
    params = params or PlanParams()
    say = log or (lambda _t: None)
    stop = cancelled or (lambda: False)
    timings: dict = {}
    t_all = time.perf_counter()

    def stage(name, t0):
        timings[name] = time.perf_counter() - t0
        if stop():
            raise Cancelled(f"cancelled after {name}")

    rs = ruleset.load_ruleset()
    if not inputs.outlets:
        raise ValueError("at least one outlet point is needed")

    t0 = time.perf_counter()
    grid, grid_issues = plan_grid.build_grid(inputs, params, say)
    say(f"Grid: {len(grid.nodes):,} nodes, {len(grid.edges):,} edges at {params.grid_spacing_m:g} m "
        f"({timings.setdefault('grid', time.perf_counter() - t0):.1f} s)")
    stage("grid", t0)

    t0 = time.perf_counter()
    loads = plan_route.grid_loads(grid, inputs, params, rs)
    total_gsdf = sum(nl.gsdf_lps for nl in loads.by_node.values())
    say(f"Loads: {len(loads.by_node):,} loaded grid nodes, GSDF {total_gsdf:.1f} L/s")
    stage("loads", t0)

    cap = capacity_fn or plan_design.native_capacity(float(rs["hydraulics"]["ks_mm"]))
    t0 = time.perf_counter()
    layout, design = optimise(grid, loads, params, rs, cap, inputs.outlets, say, stop,
                              deadline=t_all + params.time_limit_s)
    stage("route_design", t0)

    issues = list(grid_issues) + list(loads.issues) + list(layout.issues) + list(design.issues)
    t0 = time.perf_counter()
    info = plan_model.write(out_gpkg, inputs, params, grid, loads, layout, design, rs, issues=issues,
                            overwrite=overwrite, log=say, timings=timings)
    stage("write", t0)
    timings["total"] = time.perf_counter() - t_all
    lines = plan_model.summary_lines(info, params, timings)
    return PlanResult(out_gpkg, lines, info, issues, timings)
