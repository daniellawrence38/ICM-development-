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
    flows: dict = {}
    forced: list = []
    best = None
    t0 = time.perf_counter()
    for it in range(max(1, params.max_iterations)):
        fall = plan_design.make_fall_fn(grid, params, rs, flows, loads, cap)
        layout = plan_route.route(grid, loads, params, fall, inputs.outlets, forced_ps=list(forced), log=say)
        layout = plan_route.prune(layout, loads)
        design = plan_design.design(grid, layout, loads, params, rs, cap)
        score = _score(layout, design, loads)
        say(f"Iteration {it + 1}: {score[2]} pump station(s), {score[1]} depth exceedance(s), unserved "
            f"GSDF {score[0]:.2f} L/s, excavation {design.excavation:,.0f} m.m")
        if best is None or score < best[0]:
            best = (score, layout, design)
        if stop():
            raise Cancelled("cancelled during routing")
        if time.perf_counter() - t_all > params.time_limit_s:
            say(f"Time limit {params.time_limit_s:g} s reached: keeping the best iteration so far.")
            break
        new_lifts = [n for n in design.lift_nodes if n not in forced]
        if it > 0 and not new_lifts and design.flows == flows:
            break
        forced.extend(new_lifts)
        flows = dict(design.flows)
    stage("route_design", t0)
    _score_best, layout, design = best

    issues = list(grid_issues) + list(loads.issues) + list(layout.issues) + list(design.issues)
    t0 = time.perf_counter()
    info = plan_model.write(out_gpkg, inputs, params, grid, loads, layout, design, rs, issues=issues,
                            overwrite=overwrite, log=say, timings=timings)
    stage("write", t0)
    timings["total"] = time.perf_counter() - t_all
    lines = plan_model.summary_lines(info, params, timings)
    return PlanResult(out_gpkg, lines, info, issues, timings)
