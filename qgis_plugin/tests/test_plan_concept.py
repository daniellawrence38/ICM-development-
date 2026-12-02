"""Concept planner end to end: the synthetic demo site -> plan_concept.run -> WWNet GeoPackage -> ICM Ruby package."""
from __future__ import annotations

import json
import math
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from wwnet.core import demand, icm_ruby, native, plan_concept, plan_demo, repair
from wwnet.core.plan_types import PlanParams

pytestmark = pytest.mark.skipif(native.get() is None, reason="wwnet_native not installed")
RUBY_DIR = Path(__file__).resolve().parent / "ruby"


@pytest.fixture(scope="module")
def planned(tmp_path_factory):
    d = plan_demo.make_demo()
    out = tmp_path_factory.mktemp("concept") / "demo_concept.gpkg"
    msgs: list = []
    res = plan_concept.run(plan_demo.inputs_from_demo(d), PlanParams(), str(out), log=msgs.append)
    return d, res, str(out), msgs


def q(path, sql, *args):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def test_everything_is_served_within_the_depth_limit(planned):
    _d, res, gp, _m = planned
    info = res.info
    assert info["unserved_gsdf_lps"] == pytest.approx(0.0)
    assert info["max_depth_m"] <= PlanParams().max_depth_m + 1e-6
    assert not [i for i in res.issues if i["code"] in ("DEPTH_EXCEEDED", "OUTLET_BELOW_RECEIVING", "OVER_CAPACITY")]
    assert res.timings["total"] < 30
    assert any("DS 50 check" in line for line in res.lines)


def test_ds50_engine_check_passes(planned):
    _d, res, gp, _m = planned
    chk = res.info["ds50_check"]
    assert chk.get("fail", 0) == 0 and chk.get("warn", 0) == 0, chk


def test_basin_needs_a_pump_station_and_it_pumps_to_gravity(planned):
    _d, _res, gp, _m = planned
    rows = q(gp, "SELECT ps_id, wet_well_node_id, discharge_node_id, pump_rate_lps FROM wwn_pump_stations")
    assert rows, "the basin cannot drain by gravity: at least one pump station"
    bx, by = plan_demo.BASIN
    nodes = {r[0]: repair.decode_blob(r[1])[1] for r in q(gp, "SELECT node_id, geom FROM wwn_nodes")}
    near = [math.hypot(nodes[r[1]][0] - bx, nodes[r[1]][1] - by) for r in rows]
    assert min(near) < 400, near
    for ps, ww, dis, rate in rows:
        assert dis in nodes and dis != ww and rate > 0
    assert len(q(gp, "SELECT * FROM wwn_rising_mains")) == len(rows)
    assert len(q(gp, "SELECT * FROM wwn_pumps")) == 2 * len(rows)          # duty + standby


def test_no_sewer_enters_the_wetland(planned):
    d, _res, gp, _m = planned
    wet = demand.Rings(d["exclude"][0]["rings"])
    for (blob,) in q(gp, "SELECT geom FROM wwn_conduits"):
        (a, b) = repair.decode_blob(blob)[1]
        for k in range(11):
            f = k / 10
            assert not wet.contains(a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)


def test_loads_match_the_land_use(planned):
    _d, res, gp, _m = planned
    lu = q(gp, "SELECT SUM(adwf_lps), COUNT(*) FROM wwn_subcatchments WHERE subcatchment_id LIKE 'LU-%'")[0]
    assert lu[0] == pytest.approx(res.info["adwf_lps"], rel=1e-6)
    assert lu[1] > 0
    assert not q(gp, "SELECT * FROM wwn_subcatchments WHERE status <> 'proposed'")


def test_catchments_by_pump_station_and_access_chamber(planned):
    _d, _res, gp, _m = planned
    ps = {r[0] for r in q(gp, "SELECT ps_id FROM wwn_pump_stations")}
    cat = q(gp, "SELECT catchment_id, kind, area_ha, geom IS NOT NULL FROM wwn_plan_catchments")
    assert {c[0] for c in cat if c[1] == "pump_station"} == ps
    assert any(c[1] == "outlet" and c[0] == "MH_EX01" for c in cat)
    assert all(c[3] for c in cat)
    subs = q(gp, "SELECT node_id, catchment_id, area_ha FROM wwn_land_use_catchments")
    assert len(subs) > 100
    assert {s[1] for s in subs} <= {c[0] for c in cat}
    # the per-AC sub-catchments tile each pump station catchment
    for cid, _kind, area, _g in cat:
        assert sum(s[2] for s in subs if s[1] == cid) == pytest.approx(area, rel=0.02)


def test_ruby_package_from_the_concept_model(planned, tmp_path):
    _d, _res, gp, _m = planned
    pkg = icm_ruby.write_package(gp, str(tmp_path), scenario="Concept")
    folder = Path(pkg["folder"])
    assert (folder / "import_to_icm.rb").exists() and (folder / "wwnet_icm_probe.rb").exists()
    n_nodes = q(gp, "SELECT COUNT(*) FROM wwn_nodes")[0][0]
    assert pkg["counts"]["nodes"] >= n_nodes                    # + the pump delivery nodes
    if shutil.which("ruby") is None:
        pytest.skip("ruby not installed")
    out = subprocess.run(["ruby", str(RUBY_DIR / "run_fake.rb"), str(folder / "import_to_icm.rb")],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    line = next(x for x in out.stdout.splitlines() if x.startswith("FAKE_SUMMARY "))
    summary = json.loads(line[len("FAKE_SUMMARY "):])
    assert summary["committed"] and not summary["rolled_back"]
    assert "Concept" in summary["scenarios"]
    created = summary["created"]
    assert created.get("hw_conduit") and created.get("hw_pump") and created.get("hw_subcatchment"), created
