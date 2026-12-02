"""core/plan_demo.py: the synthetic concept demo site."""
import json
import time

from wwnet.core import demand, plan_demo, raster


def _area(ring):
    return 0.5 * sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(ring, ring[1:]))


def _boundary_points(rings, step=10.0):
    pts = []
    for (x0, y0), (x1, y1) in zip(rings[0], rings[0][1:]):
        n = max(1, int(max(abs(x1 - x0), abs(y1 - y0)) / step))
        pts += [(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n) for k in range(n)]
    return pts


def test_fast_and_deterministic():
    t = time.perf_counter()
    a = plan_demo.make_demo()
    assert time.perf_counter() - t < 3.0
    b = plan_demo.make_demo()
    assert list(a["dem"].values) == list(b["dem"].values)


def test_zone_classes():
    d = plan_demo.make_demo()
    rules = demand.Rules.from_template()
    zones = {u["zone"] for u in d["landuse"]}
    assert zones == set(plan_demo.EXPECTED_CLASS)
    for z, want in plan_demo.EXPECTED_CLASS.items():
        assert rules.classify(z)[0] == want, z
    codes = {u["rcode"] for u in d["landuse"] if u["zone"] == "Residential"}
    assert {"R20", "R25", "R30", "R40", ""} <= codes


def test_rings_closed_and_valid():
    d = plan_demo.make_demo()
    polys = [u["rings"] for u in d["landuse"]] + [d["boundary"]] + [e["rings"] for e in d["exclude"]] \
        + [a["rings"] for a in d["avoid"]]
    for rings in polys:
        for ring in rings:
            assert ring[0] == ring[-1] and len(ring) >= 4
            assert abs(_area(ring)) > 100.0
            assert len(set(ring[:-1])) == len(ring) - 1      # no repeated vertices
    total = sum(abs(_area(u["rings"][0])) for u in d["landuse"]) / 1e4
    assert 400 < total < 460
    assert abs(_area(d["boundary"][0])) / 1e4 == 450.0


def test_terrain_range_basin_and_outlet():
    d = plan_demo.make_demo()
    dem = d["dem"]
    vals = [v for v in dem.values if v != dem.nodata]
    assert 9.0 < min(vals) and max(vals) < 36.0
    cx, cy = plan_demo.BASIN
    floor = dem.sample(cx, cy)
    rim = min(dem.sample(cx + 500.0 * c, cy + 500.0 * s) for c, s in ((1, 0), (-1, 0), (0, 1), (0, -1))
              if dem.sample(cx + 500.0 * c, cy + 500.0 * s) is not None)
    assert rim - floor > 3.0                                  # a basin: lower than its rim
    o = d["outlets"][0]
    assert o["outlet_id"] == "MH_EX01"
    zo = dem.sample(o["x"], o["y"])
    assert o["invert"] == round(zo - 2.0, 3)
    low = min(dem.sample(x, y) for x, y in _boundary_points(d["boundary"]))
    assert zo <= low + 0.5                                    # the outlet corner is the lowest boundary point
    assert floor > zo + 5.0                                   # the basin floor is above the outlet: pump needed


def test_write_demo(tmp_path):
    paths = plan_demo.write_demo(str(tmp_path / "demo"))
    for key in ("landuse", "boundary", "exclude", "avoid", "outlets"):
        with open(paths[key], encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["crs"] == plan_demo.CRS_MEMBER
        assert data["features"]
    with open(paths["landuse"], encoding="utf-8") as fh:
        lu = json.load(fh)
    assert set(lu["features"][0]["properties"]) == {"zone", "rcode"}
    with open(paths["avoid"], encoding="utf-8") as fh:
        assert json.load(fh)["features"][0]["properties"]["factor"] == 3.0
    with open(paths["outlets"], encoding="utf-8") as fh:
        assert json.load(fh)["features"][0]["properties"]["outlet_id"] == "MH_EX01"
    back = raster.read_ascii_grid(paths["dem"])
    ref = plan_demo.make_demo()["dem"]
    assert (back.ncols, back.nrows) == (ref.ncols, ref.nrows)
    assert abs(back.sample(390000, 6440000) - ref.sample(390000, 6440000)) < 0.01
    with open(paths["readme"], encoding="utf-8") as fh:
        assert fh.read().startswith("WWNet concept planning demo")


def test_inputs_from_demo():
    inp = plan_demo.inputs_from_demo(plan_demo.make_demo())
    assert inp.outlets[0].existing and inp.outlets[0].outlet_id == "MH_EX01"
    assert len(inp.zones) == len(inp.rcodes) and inp.avoid[0]["factor"] == 3.0 and inp.exclude
