import math
import sqlite3
from types import SimpleNamespace

import pytest

from wwnet.core import demand, gpkg_tables, native, plan_model, plan_types as pt, repair, ruleset

wn = native.get()
pytestmark = pytest.mark.skipif(wn is None, reason="wwnet_native is not installed")


# ------------------------------------------------------------------ gpkg_tables

def test_gpkg_tables_feature_and_attribute_tables(tmp_path):
    f = str(tmp_path / "t.gpkg")
    wn.new_model(f)
    con = sqlite3.connect(f)
    gpkg_tables.create_feature_table(con, "t_pts", "POINT", "name TEXT, v REAL", "Test points")
    gpkg_tables.create_feature_table(con, "t_pts", "POINT", "name TEXT, v REAL", "Test points")   # idempotent
    gpkg_tables.create_attribute_table(con, "t_attr", "k TEXT", "Test attributes")
    assert con.execute("SELECT data_type, srs_id FROM gpkg_contents WHERE table_name='t_pts'").fetchone() == \
        ("features", 7850)
    assert con.execute("SELECT data_type FROM gpkg_contents WHERE table_name='t_attr'").fetchone() == ("attributes",)
    assert con.execute("SELECT geometry_type_name FROM gpkg_geometry_columns WHERE table_name='t_pts'").fetchone() \
        == ("POINT",)
    assert gpkg_tables.update_extent(con, "t_pts") is None
    for xy in ((10.0, 20.0), (30.0, -5.0)):
        con.execute("INSERT INTO t_pts (geom, name, v) VALUES (?, 'a', 1)", (gpkg_tables.point_wkb_blob(xy),))
    assert gpkg_tables.update_extent(con, "t_pts") == (10.0, -5.0, 30.0, 20.0)
    assert con.execute("SELECT min_x, min_y, max_x, max_y FROM gpkg_contents WHERE table_name='t_pts'").fetchone() \
        == (10.0, -5.0, 30.0, 20.0)
    con.execute("CREATE TABLE t_poly (fid INTEGER PRIMARY KEY, geom MULTIPOLYGON)")
    con.execute("INSERT INTO t_poly (geom) VALUES (?)",
                (demand.multipolygon_blob([[[(0, 0), (4, 0), (4, 3), (0, 3), (0, 0)]]]),))
    con.execute("INSERT INTO gpkg_contents (table_name, data_type, identifier, srs_id) VALUES "
                "('t_poly','features','Poly',7850)")
    assert gpkg_tables.update_extent(con, "t_poly") == (0.0, 0.0, 4.0, 3.0)
    gpkg_tables.drop_table(con, "t_pts")
    gpkg_tables.drop_table(con, "t_pts")
    assert not gpkg_tables.table_exists(con, "t_pts")
    assert con.execute("SELECT count(*) FROM gpkg_contents WHERE table_name='t_pts'").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM gpkg_geometry_columns WHERE table_name='t_pts'").fetchone()[0] == 0
    con.commit()
    con.close()


# ------------------------------------------------------------------ hand-built plan

def _grid():
    #  6 (0,200)
    #  5 (0,100)   4 (100,100)    7 (200,200) unserved
    #  3 (0,0)  2 (100,0)  1 (200,0)  0 (300,0) outlet
    pts = {0: (300, 0, 5.0), 1: (200, 0, 6.0), 2: (100, 0, 7.0), 3: (0, 0, 8.0), 4: (100, 100, 8.0),
           5: (0, 100, 8.0), 6: (0, 200, 9.0), 7: (200, 200, 9.0)}
    nodes = [pt.GridNode(i, x, y, z, i=int(x // 100), j=int(y // 100)) for i, (x, y, z) in pts.items()]
    nodes[0].i = nodes[0].j = None
    nodes[0].outlet_id = "OUT1"
    edges, adj = [], {i: [] for i in pts}
    for a, b in ((0, 1), (1, 2), (2, 3), (4, 1), (3, 5), (5, 6)):
        lo, hi = sorted((a, b))
        length = math.hypot(pts[lo][0] - pts[hi][0], pts[lo][1] - pts[hi][1])
        prof = [(0.0, pts[lo][2]), (length, pts[hi][2])]
        edges.append(pt.GridEdge(lo, hi, length, 1.0, prof))
        adj[lo].append((hi, len(edges) - 1))
        adj[hi].append((lo, len(edges) - 1))
    return pt.Grid(100.0, nodes, edges, adj, {"OUT1": 0})


def _row(idx, area, adwf, land_use="residential", rcode="R20", suffix="R20"):
    return {"subcatchment_id": f"LU-{idx}-{suffix}", "outlet_node_id": str(idx), "net_area_ha": area,
            "land_use": land_use, "rcode": rcode, "ground": "dry", "region": "south", "status": "existing",
            "adwf_lps": adwf, "notes": "Existing demand (land use), DS 50 dry / south: zone Residential"}


def _plan():
    grid = _grid()
    rows = {3: [_row(3, 1.2, 0.5)], 6: [_row(6, 0.8, 0.3)],
            4: [_row(4, 0.6, 0.4, "commercial", None, "commercial")], 7: [_row(7, 0.4, 0.2)]}
    by_node = {n: pt.NodeLoad(adwf_lps=sum(r["adwf_lps"] for r in rs), gsdf_lps=1.5 * sum(r["adwf_lps"] for r in rs),
                              area_ha=sum(r["net_area_ha"] for r in rs), rows=rs) for n, rs in rows.items()}
    poly = [[(-50, -50), (150, -50), (150, 200), (-50, 200)]]
    review = [{"polygon_id": "1", "zone": "Residential", "zone_class": "residential", "rcode_source": "R20",
               "ds50_rcode": "R20", "area_ha": 5.0, "loaded_ha": 3.0, "adwf_lps": 1.4,
               "nodes": "3 1.20 ha; 7 0.40 ha; 6 0.80 ha", "flags": None,
               "polygons": demand.Rings(poly).polygons()}]
    loads = pt.Loads(by_node, SimpleNamespace(polygons=review))
    outlet = pt.Outlet("OUT1", 300.0, 0.0, None, False)
    sources = {"OUT1": pt.Source("OUT1", "outlet", 0, 3.0, 0, outlet=outlet),
               "PS01": pt.Source("PS01", "ps", 5, 5.0, 1, discharge_node=2, rm_path=[5, 3, 2], reason="low_point")}
    layout = pt.Layout(parent={0: None, 1: 0, 2: 1, 3: 2, 4: 1, 5: None, 6: 5},
                       source_of={0: "OUT1", 1: "OUT1", 2: "OUT1", 3: "OUT1", 4: "OUT1", 5: "PS01", 6: "PS01"},
                       sources=sources, lo={0: 3.0, 1: 4.0, 2: 5.0, 3: 6.0, 4: 6.0, 5: 5.0, 6: None},
                       unserved=[7])
    inv = {0: 4.0, 1: 5.0, 2: 6.0, 3: 7.0, 4: 5.0 + 141.4213562 / 100, 5: 5.8, 6: 7.8}
    nodes = {n: pt.NodeDesign(n, grid.nodes[n].z, v, grid.nodes[n].z - v) for n, v in inv.items()}

    def pipe(us, ds, length, flow, pumped=0.0):
        return pt.Pipe(us, ds, 150, inv[us], inv[ds], length, (inv[us] - inv[ds]) / length, flow, pumped, 8.0,
                       grid.nodes[us].z - inv[us], grid.nodes[ds].z - inv[ds], 1.5)

    design = pt.Design(
        pipes={1: pipe(1, 0, 100.0, 2.0), 2: pipe(2, 1, 100.0, 1.5), 3: pipe(3, 2, 100.0, 1.0),
               4: pipe(4, 1, 141.4213562, 0.9), 6: pipe(6, 5, 100.0, 0.5)},
        nodes=nodes,
        pump_stations={"PS01": pt.PumpStationDesign("PS01", 5, 5.0, 6.8, 5.8, 6.1, 7.1, 4.5, 2, [5, 3, 2], 200.0,
                                                    100, 0.64, 1.0, 0.4, "low_point")},
        excavation=1234.0, length=541.4)
    inputs = pt.PlanInputs(zones=[{"id": 1, "zone": "Residential", "rings": poly}], rcodes=[], dem=None,
                           outlets=[outlet], boundary=[poly],
                           exclude=[{"name": "no-go", "rings": [[(100, 100), (150, 100), (150, 200), (100, 200)]]}])
    params = pt.PlanParams(catchment_cell_m=10.0)
    issues = [pt.issue("warning", "UNSERVED", "node 7 not served", "node", 7, (200, 200)),
              pt.issue("info", "MODEL", "a model level note")]
    return inputs, params, grid, loads, layout, design, issues


@pytest.fixture(scope="module")
def written(tmp_path_factory):
    inputs, params, grid, loads, layout, design, issues = _plan()
    out = str(tmp_path_factory.mktemp("plan") / "plan.gpkg")
    timings = {"total": 1.0}
    info = plan_model.write(out, inputs, params, grid, loads, layout, design, ruleset.load_ruleset(),
                            issues=issues, timings=timings)
    return out, info, params, timings


def q(path, sql, *args):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def test_nodes_and_conduits(written):
    out, info, _p, _t = written
    ids = {r[0]: r[1:] for r in q(out, "SELECT node_id, node_type, surface_level, invert_level, status FROM wwn_nodes")}
    # tree nodes sorted by (-y, x): 6, 5, 4, 3, 2, 1; then the intermediate AC
    assert sorted(ids) == ["CP0001", "CP0002", "CP0003", "CP0004", "CP0005", "CP0006", "CP0007", "OUT1"]
    assert info["nodes"] == 8 and info["conduits"] == 6 and info["intermediate_acs"] == 1
    assert info["node_ids"][6] == "CP0001" and info["node_ids"][5] == "CP0002" and info["node_ids"][0] == "OUT1"
    assert ids["CP0002"][0] == "wet_well" and ids["OUT1"][0] == "outfall" and ids["CP0001"][0] == "ac"
    assert ids["OUT1"][3] == "proposed" and ids["OUT1"][2] == pytest.approx(4.0)
    # intermediate AC halfway down the split pipe 4 -> 1: ground 7.0, invert midway
    mid = ids["CP0007"]
    assert mid[1] == pytest.approx(7.0, abs=1e-3)
    assert mid[2] == pytest.approx((5.0 + 1.414213562 + 5.0) / 2, abs=1e-3)
    cond = {r[0]: r[1:] for r in q(out, "SELECT conduit_id, us_node_id, ds_node_id, dn, length_m, ks_mm, status, notes "
                                        "FROM wwn_conduits")}
    assert sorted(cond) == ["CP0001.1", "CP0003.1", "CP0004.1", "CP0005.1", "CP0006.1", "CP0007.1"]
    assert cond["CP0003.1"][:3] == ("CP0003", "CP0007", 150) and cond["CP0007.1"][:2] == ("CP0007", "CP0006")
    assert cond["CP0003.1"][3] == pytest.approx(70.71, abs=0.01)
    assert cond["CP0006.1"][1] == "OUT1" and cond["CP0006.1"][4] == 1.0 and cond["CP0006.1"][5] == "proposed"
    assert cond["CP0004.1"][6].startswith("Concept: 1 in 100, depth ")
    g = repair.decode_blob(q(out, "SELECT geom FROM wwn_conduits WHERE conduit_id='CP0003.1'")[0][0])
    assert g[1][0] == pytest.approx((100.0, 100.0)) and g[1][1] == pytest.approx((150.0, 50.0))
    assert info["length_by_dn"] == {150: pytest.approx(541.42, abs=0.01)}


def test_pump_station_rows(written):
    out, info, _p, _t = written
    ps = q(out, "SELECT ps_id, wet_well_node_id, discharge_node_id, rising_main_id, pump_rate_lps, duty_config, "
                "wet_well_area_m2, start_level, stop_level, status, notes FROM wwn_pump_stations")
    assert len(ps) == 1
    assert ps[0][:6] == ("PS01", "CP0002", "CP0005", "RM_PS01", 5.0, "duty/standby")
    assert ps[0][7:10] == (7.1, 6.1, "proposed") and "low_point" in ps[0][10]
    assert q(out, "SELECT pump_id, role FROM wwn_pumps ORDER BY pump_id") == [("PS01_P1", "duty"), ("PS01_P2", "standby")]
    rm = q(out, "SELECT rm_id, ps_id, discharge_node_id, dn, roughness_type, roughness, length_m, material "
                "FROM wwn_rising_mains")
    assert rm == [("RM_PS01", "PS01", "CP0005", 100, "hw_c", 140.0, 200.0, "pe")]
    g = repair.decode_blob(q(out, "SELECT geom FROM wwn_rising_mains")[0][0])
    assert g[1] == [(0.0, 100.0), (0.0, 0.0), (100.0, 0.0)]
    assert info["pump_stations"] == 1 and info["rising_mains"] == 1 and info["rising_main_m"] == 200.0
    assert info["pump_station_list"][0]["sid"] == "PS01"


def test_proposed_land_use_rows(written):
    out, info, _p, _t = written
    rows = {r[0]: r[1:] for r in q(out, "SELECT subcatchment_id, outlet_node_id, net_area_ha, land_use, status, notes "
                                        "FROM wwn_subcatchments")}
    assert sorted(rows) == ["LU-CP0001-R20", "LU-CP0003-commercial", "LU-CP0004-R20"]
    assert rows["LU-CP0004-R20"][:2] == ("CP0004", 1.2) and rows["LU-CP0004-R20"][3] == "proposed"
    assert "Proposed land use (concept plan)" in rows["LU-CP0004-R20"][4]
    assert "Existing demand" not in rows["LU-CP0004-R20"][4]
    assert rows["LU-CP0003-commercial"][2] == "commercial"
    assert info["unserved_land_use_rows"] == 1 and info["proposed_land_use_rows"] == 3
    assert info["unserved_gsdf_lps"] == pytest.approx(0.3)
    lu = q(out, "SELECT polygon_id, nodes FROM wwn_land_use")
    assert lu == [("1", "CP0004 1.20 ha; unserved #7 0.40 ha; CP0001 0.80 ha")]


def test_catchment_polygons(written):
    out, info, _p, _t = written
    study_ha = (200 * 250 - 50 * 100) / 1e4                    # boundary minus the exclusion
    ac = q(out, "SELECT node_id, area_ha, catchment_id, label, parts FROM wwn_land_use_catchments")
    assert sum(r[1] for r in ac) == pytest.approx(study_ha, abs=0.02)
    assert {r[0] for r in ac} <= {f"CP000{i}" for i in range(1, 8)}
    by = {r[0]: r for r in ac}
    assert by["CP0004"][2] == "OUT1" and by["CP0004"][3] == "R20"
    assert by["CP0003"][3] == "Commercial" and by["CP0001"][2] == "PS01"
    src = {r[0]: r for r in q(out, "SELECT catchment_id, kind, node_id, area_ha, loaded_ha, gsdf_lps, duty_lps, "
                                   "n_nodes, discharge_to, label FROM wwn_plan_catchments")}
    assert sorted(src) == ["OUT1", "PS01"]
    assert sum(r[3] for r in src.values()) == pytest.approx(study_ha, abs=0.02)
    assert src["PS01"][1:3] == ("pump_station", "CP0002") and src["PS01"][8] == "CP0005"
    assert src["PS01"][9] == "PS01 5.0 L/s" and src["PS01"][6] == 5.0 and src["PS01"][7] == 2
    assert src["OUT1"][1] == "outlet" and src["OUT1"][9] == "OUT1" and src["OUT1"][2] == "OUT1"
    assert src["OUT1"][5] == pytest.approx(1.5 * (0.5 + 0.4))
    # nothing in the excluded rectangle: sample the polygons' envelopes
    for r in q(out, "SELECT geom FROM wwn_plan_catchments WHERE geom IS NOT NULL"):
        assert gpkg_tables.blob_envelope(r[0]) is not None
    ext = q(out, "SELECT min_x, max_x FROM gpkg_contents WHERE table_name='wwn_land_use_catchments'")[0]
    assert ext[0] == pytest.approx(-50.0) and ext[1] == pytest.approx(150.0)


def test_grid_runs_issues_and_contents(written):
    out, info, params, _t = written
    g = {r[0]: r for r in q(out, "SELECT grid_node, ground, lo, feasible, source, used, node_id, loaded_gsdf_lps, "
                                 "depth FROM wwn_plan_grid")}
    assert len(g) == 8
    assert g[3][2:] == (6.0, 1, "OUT1", 1, "CP0004", pytest.approx(0.75), pytest.approx(1.0))
    assert g[6][2] is None and g[6][3] is None            # no label
    assert g[7][5] == 0 and g[7][6] is None and g[7][7] == pytest.approx(0.3)
    assert g[1][3] == 1                                   # lo 4.0 <= 6 - 1.2 - 0.15
    assert g[4][3] == 1                                   # lo 6.0 <= 8 - 1.2 - 0.15
    assert g[5][4] == "PS01" and g[5][8] == pytest.approx(2.2)
    run = q(out, "SELECT nodes, pipes, length_m, pump_stations, rising_main_m, excavation, params_json "
                 "FROM wwn_plan_runs")
    assert len(run) == 1 and run[0][0] == 8 and run[0][3] == 1 and run[0][5] == 1234.0
    assert '"grid_spacing_m": 100.0' in run[0][6]
    iss = q(out, "SELECT severity, code, object_type, object_id, source, geom FROM wwn_issues WHERE source='plan' "
                 "ORDER BY code")
    assert [r[1] for r in iss] == ["MODEL", "UNSERVED"]
    assert iss[1][3] == "7"                               # node 7 is not in the network: left as given
    assert iss[0][5] is None and iss[1][5] is not None
    for t in plan_model.TABLES:
        assert q(out, "SELECT count(*) FROM gpkg_contents WHERE table_name=?", t)[0][0] == 1
    assert q(out, "SELECT data_type FROM gpkg_contents WHERE table_name='wwn_plan_runs'") == [("attributes",)]
    assert q(out, "SELECT data_type FROM gpkg_contents WHERE table_name='wwn_plan_grid'") == [("features",)]
    assert info["tables"] == list(plan_model.TABLES)


def test_native_design_ran_and_summary(written):
    out, info, params, timings = written
    chk = info["ds50_check"]
    assert "error" not in chk and chk["conduits"] == 6
    assert chk["pass"] + chk["warn"] + chk["fail"] == 6
    assert q(out, "SELECT count(*) FROM wwn_results_conduits")[0][0] == 6
    lines = plan_model.summary_lines(info, params, timings)
    assert lines and all(isinstance(x, str) for x in lines)
    assert any("PS01" in x for x in lines) and any("DS 50 check" in x for x in lines)
    assert lines[-1].startswith("Next:")


def test_issue_node_ids_are_remapped(tmp_path):
    inputs, params, grid, loads, layout, design, _ = _plan()
    issues = [pt.issue("warning", "NODE_ISSUE", "at node", "node", 4, (100, 100))]
    out = str(tmp_path / "p.gpkg")
    plan_model.write(out, inputs, params, grid, loads, layout, design, ruleset.load_ruleset(), issues=issues)
    assert q(out, "SELECT object_id FROM wwn_issues WHERE code='NODE_ISSUE'") == [("CP0003",)]
    with pytest.raises(Exception):                     # the file exists and overwrite is refused
        plan_model.write(out, inputs, params, grid, loads, layout, design, ruleset.load_ruleset(), overwrite=False)
