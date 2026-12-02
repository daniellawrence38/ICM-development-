"""Synthetic greenfield demo site for the concept sewer scheme planner (pure Python, stdlib only).

A ~450 ha site on the Swan Coastal Plain style of landscape, EPSG:7850 near (390000, 6440000): gentle fall to the
south-west corner (the existing chamber MH_EX01), one sandy ridge running north-south, a flat swampy basin in the
north-east that cannot drain to the outlet by gravity (its rim stands several metres above its floor), and a shallow
creek line. The deterministic terrain is analytic, so ``make_demo`` runs in well under a second.
"""
from __future__ import annotations

import json
import math
import os

from . import raster
from .plan_types import Outlet, PlanInputs

CRS_MEMBER = {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::7850"}}

XMIN, YMIN = 388750.0, 6439100.0
XMAX, YMAX = 391250.0, 6440900.0          # 2500 m x 1800 m = 450 ha
CELL = 5.0
PAD = 50.0                                 # DEM margin around the boundary
BASIN = (390500.0, 6440450.0)              # basin centre
OUTLET_ID = "MH_EX01"
OUTLET_XY = (388770.0, 6439120.0)
OUTLET_DEPTH = 2.0

CELL_W, CELL_H = 500.0, 300.0
INSET = 10.0                               # half the road reserve between blocks

#: zone text, R-code, per block (column, row), row 0 = south
_ZONES = {
    (0, 0): ("Residential", "R20"), (1, 0): ("Residential", "R20"), (2, 0): ("Residential", "R25"),
    (3, 0): ("Residential", "R25"), (4, 0): ("Residential", "R30"),
    (0, 1): ("Residential", "R20"), (1, 1): ("Residential", "R25"), (2, 1): ("Neighbourhood centre", ""),
    (3, 1): ("Residential", "R30"), (4, 1): ("Residential", "R25"),
    (0, 2): ("Residential", ""), (1, 2): ("Residential", "R25"), (2, 2): ("Primary school", ""),
    (3, 2): ("Residential", "R30"), (4, 2): ("Residential", "R40"),
    (0, 3): ("Residential", "R20"), (1, 3): ("Residential", "R25"), (2, 3): ("Residential", "R30"),
    (3, 3): ("Residential", "R40"), (4, 3): ("Residential", "R20"),
    (0, 4): ("Residential", "R20"), (1, 4): ("Residential", "R30"), (2, 4): ("Light industry", ""),
    (3, 4): ("Public open space", ""), (4, 4): ("Residential", "R25"),
    (0, 5): ("Residential", "R20"), (1, 5): ("Residential", "R25"), (2, 5): ("Residential", "R25"),
    (3, 5): ("Residential", "R30"), (4, 5): ("Residential", "R20"),
}

#: zone texts the demo uses and the loading class each must classify to (``demand.Rules.from_template``)
EXPECTED_CLASS = {
    "Residential": "residential", "Neighbourhood centre": "residential_or_commercial",
    "Primary school": "commercial", "Light industry": "industrial", "Public open space": "zero",
    "Local road": "zero",
}


def terrain(x: float, y: float) -> float:
    """Ground level, m AHD (about 10 to 35)."""
    base = 12.0 + 0.006 * (x - XMIN) + 0.004 * (y - YMIN)
    base += 0.6 * math.sin((x - XMIN) / 310.0) * math.cos((y - YMIN) / 260.0)
    base += 7.0 * math.exp(-(((x - 390000.0) / 230.0) ** 2)) * min(1.0, max(0.0, (y - YMIN) / 500.0))   # ridge
    d2 = ((x - BASIN[0]) ** 2 + (y - BASIN[1]) ** 2) / 330.0 ** 2
    base -= 9.0 * math.exp(-d2 * d2)                                    # flat-floored basin
    yc = 6440000.0 + 120.0 * math.sin((x - XMIN) / 400.0)
    base -= 1.6 * math.exp(-(((y - yc) / 25.0) ** 2)) * min(1.0, max(0.0, (x - XMIN) / 400.0))   # creek
    return base


def _rect(x0, y0, x1, y1) -> list:
    return [[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]]


def _circle(cx, cy, r, n=36) -> list:
    pts = [(round(cx + r * math.cos(2 * math.pi * k / n), 3), round(cy + r * math.sin(2 * math.pi * k / n), 3))
           for k in range(n)]
    return [pts + [pts[0]]]


def make_demo() -> dict:
    dem = raster.from_function(terrain, XMIN - PAD, YMIN - PAD, XMAX + PAD, YMAX + PAD, CELL)
    landuse = []
    for (c, r), (zone, rcode) in sorted(_ZONES.items()):
        x0, y0 = XMIN + c * CELL_W, YMIN + r * CELL_H
        landuse.append({"id": f"LU{c}{r}", "zone": zone, "rcode": rcode,
                        "rings": _rect(x0 + INSET, y0 + INSET, x0 + CELL_W - INSET, y0 + CELL_H - INSET)})
    xr = XMIN + 2 * CELL_W   # the N-S road reserve through the ridge
    landuse.append({"id": "RD1", "zone": "Local road", "rcode": "",
                    "rings": _rect(xr - INSET, YMIN, xr + INSET, YMAX)})
    gz = terrain(*OUTLET_XY)
    return {
        "dem": dem,
        "boundary": _rect(XMIN, YMIN, XMAX, YMAX),
        "landuse": landuse,
        "exclude": [{"name": "Wetland (CCW)", "rings": _circle(BASIN[0], BASIN[1], 140.0)}],
        "avoid": [{"name": "Bush Forever", "factor": 3.0,
                   "rings": _rect(389800.0, 6440600.0, 390200.0, 6440850.0)}],
        "outlets": [{"outlet_id": OUTLET_ID, "x": OUTLET_XY[0], "y": OUTLET_XY[1],
                     "invert": round(gz - OUTLET_DEPTH, 3)}],
    }


def inputs_from_demo(d: dict) -> PlanInputs:
    zones = [{"id": u["id"], "zone": u["zone"], "rings": u["rings"]} for u in d["landuse"]]
    rcodes = [{"id": u["id"], "rcode": u["rcode"], "rings": u["rings"]} for u in d["landuse"]]
    outlets = [Outlet(o["outlet_id"], o["x"], o["y"], o["invert"], existing=True) for o in d["outlets"]]
    return PlanInputs(zones=zones, rcodes=rcodes, dem=d["dem"], outlets=outlets, boundary=[d["boundary"]],
                      exclude=[{"name": e["name"], "rings": e["rings"]} for e in d["exclude"]],
                      avoid=[{"name": a["name"], "rings": a["rings"], "factor": a["factor"]} for a in d["avoid"]])


def _feature(rings, props) -> dict:
    return {"type": "Feature", "properties": props,
            "geometry": {"type": "Polygon", "coordinates": [[[x, y] for x, y in ring] for ring in rings]}}


def _collection(features) -> dict:
    return {"type": "FeatureCollection", "crs": CRS_MEMBER, "features": features}


def _dump(path, obj) -> str:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh)
    return path


README = """WWNet concept planning demo
===========================

A synthetic 450 ha greenfield site (EPSG:7850, MGA2020 zone 50, near 390000 E 6440000 N) in the style of the Swan
Coastal Plain. It falls gently to the south-west corner where the existing chamber MH_EX01 sits (invert 2.0 m below
ground). A sandy ridge runs north-south through the middle, a flat swampy basin in the north-east lies several
metres below its rim, and a shallow creek crosses the site east-west.

Files
  concept_dem.asc / .prj      5 m DEM (m AHD)
  concept_boundary.geojson    site boundary
  concept_landuse.geojson     blocks: zone (text), rcode (R20 / R25 / R30 / R40 or blank); a neighbourhood centre,
                              a primary school, light industry, public open space and a local road (no flow)
  concept_exclude.geojson     Wetland (CCW): no-go for sewers
  concept_avoid.geojson       Bush Forever patch: sewers allowed but lengths count 3 times (factor)
  concept_outlets.geojson     outlet_id MH_EX01, invert (m AHD)

Run Processing > WWNet > Plan concept network with: land use = concept_landuse, zone field = zone, R-code field =
rcode, boundary = concept_boundary, DEM = concept_dem, outlets = concept_outlets, outlet id field = outlet_id,
invert field = invert, Exclude = concept_exclude, Avoid = concept_avoid.

Expected outcome
  - most of the site drains by gravity to MH_EX01
  - the basin floor is far above what a gravity sewer to MH_EX01 can reach from the rim, so at least one pump
    station is planned for the north-east
  - the sewers keep out of the wetland and avoid the Bush Forever patch where a detour is cheaper than the factor
"""


def write_demo(folder: str) -> dict:
    os.makedirs(folder, exist_ok=True)
    d = make_demo()
    paths = {}
    asc = os.path.join(folder, "concept_dem.asc")
    raster.write_ascii_grid(asc, d["dem"], decimals=2)
    paths["dem"] = asc
    paths["landuse"] = _dump(os.path.join(folder, "concept_landuse.geojson"), _collection(
        [_feature(u["rings"], {"zone": u["zone"], "rcode": u["rcode"]}) for u in d["landuse"]]))
    paths["boundary"] = _dump(os.path.join(folder, "concept_boundary.geojson"),
                              _collection([_feature(d["boundary"], {"name": "Site boundary"})]))
    paths["exclude"] = _dump(os.path.join(folder, "concept_exclude.geojson"), _collection(
        [_feature(e["rings"], {"name": e["name"]}) for e in d["exclude"]]))
    paths["avoid"] = _dump(os.path.join(folder, "concept_avoid.geojson"), _collection(
        [_feature(a["rings"], {"name": a["name"], "factor": a["factor"]}) for a in d["avoid"]]))
    paths["outlets"] = _dump(os.path.join(folder, "concept_outlets.geojson"), _collection(
        [{"type": "Feature", "properties": {"outlet_id": o["outlet_id"], "invert": o["invert"]},
          "geometry": {"type": "Point", "coordinates": [o["x"], o["y"]]}} for o in d["outlets"]]))
    readme = os.path.join(folder, "concept_demo_README.txt")
    with open(readme, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(README)
    paths["readme"] = readme
    return paths
