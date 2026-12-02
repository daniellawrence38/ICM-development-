"""Concept scheme planning: the shared data contract (pure Python, stdlib only; no qgis / arcpy).

Pipeline (orchestrated by ``plan_concept.run``):

1. ``plan_grid.build_grid``   candidate graph: grid nodes every ``grid_spacing_m`` over the study area minus Exclude
                               constraints, 8-neighbour edges with DEM profiles and Avoid factors, outlet nodes.
2. ``plan_route.grid_loads``  proposed land use -> DS 50 loads per grid node (``demand.calculate`` with one
                               degenerate "sewer" per grid node, so the allocation is "nearest grid node").
3. ``plan_route.route``       gravity feasibility labels from the outlets, greedy lift / low-point pump stations for
                               the rest, a tree (parent per node) per source; ``plan_route.prune`` drops unloaded
                               branches.
4. ``plan_design.design``     top-down DS 50 design of the tree: inverts, grades, DN, depths, pump stations.
   Steps 3-4 repeat (``max_iterations``): the next routing uses the design's flows for its fall estimates and any
   node deeper than ``max_depth_m`` becomes a forced lift pump station.
5. ``plan_model``             WWNet GeoPackage: model JSON through ``wwnet_native.write_model`` (intermediate ACs on
                               long edges), proposed land use rows, pump station catchments and per-AC
                               sub-catchment polygons, the concept grid, issues (source ``plan``), the run summary.

Units: coordinates EPSG:7850 (MGA2020 zone 50) metres; levels m AHD; flows L/s; DN mm; lengths m; areas ha unless
named ``_m2``; grades are FRACTIONS (m/m) internally, "1 in x" only for reporting (``grade_1in = 1 / grade``).
Depth = ground level - invert level. Cover = ground level - (invert + DN / 1000).

A polygon is a list of rings ``[[(x, y), ...], ...]`` (first ring the exterior; holes follow; rings may be open
or closed) - the input ``demand.Rings`` takes. A multipolygon is a list of polygons.
"""
from __future__ import annotations

from dataclasses import dataclass, field

ISSUE_SOURCE = "plan"
SDF_FACTOR_DEFAULT = 1.5          # DS 50 4.2.1(i): GSDF = 1.5 x daily flow (the ruleset's loading.sdf_factor wins)

#: standard DNs beyond DS 50 Table 4.4 (DN150-DN600); sized by Colebrook-White only and flagged OUTSIDE_DS50
LARGE_DNS = (750, 900, 1050, 1200, 1350, 1500)
#: rising main DNs tried in order (smallest meeting the velocity limit wins)
RISING_MAIN_DNS = (100, 150, 200, 225, 250, 300, 375, 450, 500, 600, 750, 900)


@dataclass
class PlanParams:
    grid_spacing_m: float = 100.0      # candidate grid spacing (also the default AC spacing)
    diagonals: bool = True             # 8-neighbour edges (else 4)
    profile_step_m: float = 10.0       # DEM profile sample spacing along edges
    max_depth_m: float = 6.0           # invert depth limit; deeper -> lift pump station
    min_cover_m: float = 1.2           # DS 50 4.9: 0.9 m road reserve + 0.3 m (no road design levels, 4.9(d))
    ground: str = "dry"                # DS 50 Tables 4.1-4.3 dry / wet ground
    region: str | None = None          # "south" / "north" of 26 deg S; None = from the study area northing
    split_code: str = "lower"          # split-coded R-codes (R20/40): "lower" or "higher"
    outlet_connect_m: float | None = None   # outlet -> grid nodes within this (None = 1.5 x spacing)
    bend_penalty: float = 0.02         # routing tie-break: fraction of edge length added at a change of direction
    max_iterations: int = 4            # route / design loop
    ps_candidates: int = 6             # pump station candidates tried per unserved component and round
    ps_starts_per_hour: float = 10.0   # wet well active volume V = T * Q / 4, T = 3600 / starts (s)
    ps_active_depth_m: float = 1.0     # start level - stop level
    ps_stop_above_floor_m: float = 0.3
    ps_start_below_inlet_m: float = 0.1
    rm_max_velocity_mps: float = 1.5   # rising main: smallest DN with velocity <= this at the duty flow
    rm_min_velocity_mps: float = 0.75  # below this: info flag RM_LOW_VELOCITY
    rm_hw_c: float = 140.0             # Hazen-Williams C for the concept friction head estimate
    node_prefix: str = "CP"            # proposed node ids CP0001 ... (ICM node ids)
    ps_prefix: str = "PS"              # pump station ids PS01 ...
    catchment_cell_m: float = 10.0     # catchment polygon raster cell (coarsened above MAX_CATCHMENT_CELLS)
    time_limit_s: float = 600.0


MAX_CATCHMENT_CELLS = 600_000


@dataclass
class Outlet:
    """Where the concept network discharges: an existing chamber (``existing`` = an id was given, the ICM Ruby script
    then connects to that node instead of creating it) or a free outlet."""
    outlet_id: str                     # given id (existing node) or generated "OUT1", "OUT2" ...
    x: float
    y: float
    invert: float | None = None        # m AHD; None -> shallowest feasible (ground - cover - DN150), OUTLET_INVERT_ASSUMED
    existing: bool = False


@dataclass
class PlanInputs:
    """Everything the front end reads, already in EPSG:7850. ``dem`` is any object with ``sample(x, y) -> float | None``
    (``raster.Raster``)."""
    zones: list                        # [{'id', 'zone', 'rings'}]  proposed land use (zone text)
    rcodes: list                       # [{'id', 'rcode', 'rings'}] (may be the same polygons as zones)
    dem: object
    outlets: list                      # [Outlet]
    boundary: list = field(default_factory=list)   # [polygon]; empty -> the land use polygons
    exclude: list = field(default_factory=list)    # [{'name', 'rings'}] no-go
    avoid: list = field(default_factory=list)      # [{'name', 'rings', 'factor'}] factor >= 1 multiplies length
    rules_config: dict | None = None   # zone rules TOML dict (None = bundled dplh_land_use.toml)


# ------------------------------------------------------------------ 1. grid

@dataclass
class GridNode:
    idx: int
    x: float
    y: float
    z: float                           # DEM ground level (nodes without a DEM value are not created)
    i: int | None = None               # lattice column / row (x = i * spacing); None for outlet nodes
    j: int | None = None
    outlet_id: str | None = None       # set on outlet nodes


@dataclass
class GridEdge:
    a: int                             # node indices (undirected; a < b)
    b: int
    length: float
    factor: float = 1.0                # Avoid factor (max along the edge), >= 1
    profile: list = field(default_factory=list)   # [(chainage from a, ground z)], first at 0, last at length


@dataclass
class Grid:
    spacing: float
    nodes: list                        # [GridNode], idx == list position
    edges: list                        # [GridEdge]
    adj: dict                          # node idx -> [(neighbour idx, edge index)]
    outlet_nodes: dict = field(default_factory=dict)   # outlet_id -> node idx

    def edge(self, u: int, v: int) -> GridEdge | None:
        for n, e in self.adj.get(u, ()):
            if n == v:
                return self.edges[e]
        return None

    def profile(self, u: int, v: int) -> list:
        """Ground profile oriented from u to v: [(chainage from u, z)]."""
        e = self.edge(u, v)
        if e is None:
            raise KeyError(f"no edge {u}-{v}")
        if e.a == u:
            return list(e.profile)
        return [(e.length - s, z) for s, z in reversed(e.profile)]


# ------------------------------------------------------------------ 2. loads

@dataclass
class NodeLoad:
    adwf_lps: float = 0.0
    gsdf_lps: float = 0.0              # adwf x sdf_factor
    area_ha: float = 0.0               # net area loaded at this node
    nonres_ha: float = 0.0             # commercial / hotel / CBA / industrial area (min DN225 when > 0.5 ha upstream)
    rows: list = field(default_factory=list)   # the demand.calculate sub-catchment rows of this node


@dataclass
class Loads:
    by_node: dict                      # grid node idx -> NodeLoad
    demand: object                     # demand.Result (subcatchments keyed by str(node idx), review polygons, issues,
                                       # summary lines, totals); plan_model renames the node ids
    issues: list = field(default_factory=list)


# ------------------------------------------------------------------ 3. route

@dataclass
class Source:
    sid: str                           # outlet id, or "PS01" ...
    kind: str                          # "outlet" | "ps"
    node: int                          # grid node idx (outlet node / wet well node)
    lo: float                          # lowest allowed invert of a sewer arriving here
    order: int = 0                     # placement round (outlets 0); a PS discharges into sources of lower order
    discharge_node: int | None = None  # PS: grid node receiving the pumped flow (served by a lower-order source)
    rm_path: list = field(default_factory=list)   # PS: grid nodes from the wet well to discharge_node inclusive
    reason: str = ""                   # PS: "low_point" | "lift" (forced by a depth exceedance)
    outlet: Outlet | None = None


@dataclass
class Layout:
    parent: dict                       # tree node idx -> downstream node idx, or None at a source node
    source_of: dict                    # tree node idx -> sid of the source it drains to by gravity
    sources: dict                      # sid -> Source (insertion order = placement order)
    lo: dict = field(default_factory=dict)        # node idx -> lowest allowed invert (feasibility label)
    unserved: list = field(default_factory=list)  # loaded node idx with no gravity route to any source
    issues: list = field(default_factory=list)

    def children(self) -> dict:
        out: dict = {}
        for n, p in self.parent.items():
            if p is not None:
                out.setdefault(p, []).append(n)
        return out


# ------------------------------------------------------------------ 4. design

@dataclass
class Pipe:
    us: int                            # grid node idx (the pipe leaves us towards layout.parent[us])
    ds: int
    dn: int
    us_invert: float
    ds_invert: float
    length: float
    grade: float                       # m/m
    flow_lps: float                    # design flow: accumulated GSDF + pumped inflow
    pumped_lps: float = 0.0            # part of flow_lps that is pumped
    capacity_lps: float = 0.0          # min(Table 4.4 band flow, Colebrook at max d/D) at this grade
    us_depth: float = 0.0
    ds_depth: float = 0.0
    min_cover: float = 0.0             # smallest cover along the DEM profile
    factor: float = 1.0                # Avoid factor of the edge
    flags: list = field(default_factory=list)     # e.g. OUTSIDE_DS50, DROP_AC, STEEP_GRADE


@dataclass
class NodeDesign:
    idx: int
    z: float
    invert: float                      # lowest invert at the node (outgoing invert; wet well: floor level)
    depth: float                       # z - invert
    flow_lps: float = 0.0              # design flow leaving the node (wet well: pumped duty)
    flags: list = field(default_factory=list)


@dataclass
class PumpStationDesign:
    sid: str
    node: int
    duty_lps: float
    inlet_invert: float                # lowest incoming sewer invert
    floor_level: float
    stop_level: float
    start_level: float
    wet_well_area_m2: float
    discharge_node: int
    rm_path: list
    rm_length_m: float
    rm_dn: int
    rm_velocity_mps: float
    static_head_m: float               # discharge node invert - stop level
    friction_head_m: float             # Hazen-Williams estimate at the duty flow
    reason: str = ""
    flags: list = field(default_factory=list)


@dataclass
class Design:
    pipes: dict                        # us node idx -> Pipe
    nodes: dict                        # node idx -> NodeDesign
    pump_stations: dict                # sid -> PumpStationDesign
    exceedances: list = field(default_factory=list)   # [(node idx, depth)] deeper than max_depth_m, upstream first
    lift_nodes: list = field(default_factory=list)    # recommended forced lift PS nodes: for each exceeding node
                                                      # whose governing upstream node is within the limit, that
                                                      # upstream node (the next routing makes it a source)
    flows: dict = field(default_factory=dict)         # node idx -> design flow leaving the node (for fall estimates)
    excavation: float = 0.0            # sum(length x mean depth x factor)
    length: float = 0.0
    issues: list = field(default_factory=list)


def issue(severity: str, code: str, message: str, object_type: str = "plan", object_id=None, xy=None) -> dict:
    """An issue row (wwn_issues: severity error / warning / info, source 'plan')."""
    d = {"severity": severity, "code": code, "object_type": object_type,
         "object_id": None if object_id is None else str(object_id), "message": message}
    if xy is not None:
        d["x"], d["y"] = float(xy[0]), float(xy[1])
    return d
