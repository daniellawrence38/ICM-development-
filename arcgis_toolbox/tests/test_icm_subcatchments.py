"""Export To ICM: foul sub-catchments, one per loaded node (land-use LU-* rows, other sub-catchments, node loads)."""
import csv
import os
import sqlite3

import pytest

import fake_arcpy as fa
import test_demand as td
from wwnet_arcgis import icm_export, tools_impl
from wwnet_arcgis.messages import Messages


def q(gp, sql, args=()):
    con = sqlite3.connect(gp)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def flow(r, per_capita=180.0):
    return (r["population"] or 0) * per_capita / 86400 + (r["trade_flow"] or 0) + (r["additional_foul_flow"] or 0)


def test_land_use_loading_reaches_icm_with_the_engine_flow(td_world, tmp_path):
    wn = pytest.importorskip("wwnet_native")
    a, lyr, gp, _layers = td_world
    td.run(a, lyr, gp)                                    # Calculate Existing Demand on the demo model
    engine = wn.simulate(gp, duration_h=2.0, warmup_h=1.0, write=False)["summary"]["inflow_adwf_lps"]
    r = tools_impl.export_icm(a, Messages(a), gp, str(tmp_path / "icm"))
    rows = r["subcatchments"]
    assert rows and len({x["subcatchment_id"] for x in rows}) == len(rows)
    assert all(x["subcatchment_id"] == x["node_id"] for x in rows)       # one per loaded node
    lu_nodes = {n for (n,) in q(gp, "SELECT DISTINCT outlet_node_id FROM wwn_subcatchments")}
    assert {x["node_id"] for x in rows} == lu_nodes
    assert sum(x["wwn_adwf_lps"] for x in rows) == pytest.approx(engine, rel=1e-4)
    assert all(flow(x) == pytest.approx(x["wwn_adwf_lps"], abs=1e-4) for x in rows)
    ind = [x for x in rows if x["wwn_industrial_ha"]]
    assert ind and all(x["trade_flow"] > 0 and x["trade_profile"] == 1 for x in ind)
    res = [x for x in rows if x["wwn_residential_ha"]]
    assert res and all(x["population"] > 0 and x["wastewater_profile"] == 1 for x in res)
    assert all(x["contributing_area"] == 0 and x["connectivity"] == 100 and x["system_type"] == "foul" for x in rows)
    # geodatabase polygon table: the land-use polygons Calculate Existing Demand wrote (circles for any loaded node
    # without one); CSV x / y = the polygon's label point, else the node location
    gdb = r["gdb"]
    fc = a.memory[os.path.join(gdb, "ICM_Subcatchments")]
    assert fc["geom"] == "POLYGON" and [f for f, _ in fc["fields"]] == [f for f, _ in icm_export.SUBCATCHMENT_FIELDS]
    assert len(fc["rows"]) == len(rows) and all(row["SHAPE@"] is not None for row in fc["rows"])
    polys = {n for (n,) in q(gp, "SELECT node_id FROM wwn_land_use_catchments")}
    assert polys and polys <= {x["node_id"] for x in rows}
    assert r["boundaries"]["polygons"] == len(polys) and r["boundaries"]["stale"] == 0
    shapes = {row["subcatchment_id"]: row["SHAPE@"] for row in fc["rows"]}
    with open(r["nodes_csv"], newline="") as fh:
        node_xy = {n["node_id"]: (float(n["x"]), float(n["y"])) for n in csv.DictReader(fh)}
    with open(r["subcatchments_csv"], newline="") as fh:
        sc = list(csv.DictReader(fh))
    assert len(sc) == len(rows)
    for x in sc:
        lp = shapes[x["node_id"]].labelPoint
        want = (lp.X, lp.Y) if x["node_id"] in polys else node_xy[x["node_id"]]
        assert (float(x["x"]), float(x["y"])) == pytest.approx(want, abs=1e-3)
    notes = open(r["notes"], encoding="utf-8").read()
    for word in ("Sub-catchment table", "per capita flow 180 l/hd/d", "Trade Waste event", "contributing_area = 0",
                 "then sub-catchments", "set the ODIC unit to l/s"):
        assert word in notes
    info = "\n".join(t for _, t in a.log)
    assert f"{len(rows)} sub-catchment(s)" in info and "Waste Water / Trade Waste events" in info


@pytest.fixture
def td_world(fake_arcpy, demo_gpkg):
    layers = []
    a = fake_arcpy(layers)
    a.sources["C:/d/zones"] = {"fields": [("OBJECTID", "OID"), ("ZONE", "String"), ("Shape", "Geometry")],
                               "sr": td.GDA2020, "rows": [dict(r) for r in td.ZONE_ROWS]}
    a.sources["C:/d/rcodes"] = {"fields": [("OBJECTID", "OID"), ("R_CODE_NO", "String"), ("Shape", "Geometry")],
                                "sr": td.GDA2020, "rows": [dict(r) for r in td.RCODE_ROWS]}
    lyr = {k: fa.make_layer(k, f"C:/d/{k}") for k in ("zones", "rcodes")}
    return a, lyr, demo_gpkg, layers


def _subs(**kw):
    base = {"subcatchment_id": "S", "outlet_node_id": "N1", "net_area_ha": 1.0, "gross_area_ha": None,
            "broadacre": 0, "land_use": "residential", "rcode": "R20", "ground": "dry", "region": "south",
            "extra_flow_lps": 0.0, "adwf_lps": None, "profile_id": None, "status": "existing"}
    base.update(kw)
    return base


def test_subcatchments_mapping_rules():
    w = []
    subs = [_subs(subcatchment_id="LU-N1-R20"),
            _subs(subcatchment_id="LU-N1-COM", land_use="commercial", rcode=None, net_area_ha=0.5),
            _subs(subcatchment_id="LU-N1-IND", land_use="industrial", rcode=None, net_area_ha=0.5),
            _subs(subcatchment_id="M1", outlet_node_id="N2", adwf_lps=0.3, profile_id="res"),
            _subs(subcatchment_id="B1", outlet_node_id="N3", net_area_ha=None, gross_area_ha=2.0, broadacre=1,
                  rcode="R12.5"),
            _subs(subcatchment_id="X", outlet_node_id="GONE"),
            _subs(subcatchment_id="P", outlet_node_id="N3", net_area_ha=None),
            _subs(subcatchment_id="E", outlet_node_id="N3", extra_flow_lps=2.0, net_area_ha=0.0)]
    loads = [{"load_id": "CP-N2", "node_id": "N2", "connections": 10, "adwf_lps": None, "profile_id": None},
             {"load_id": "L0", "node_id": "N4", "connections": None, "adwf_lps": 0.0, "profile_id": None}]
    out = icm_export.subcatchments(subs, loads, {"adwf_per_connection_lpd": "600"}, {"N1", "N2", "N3", "N4"}, w)
    rows = {r["subcatchment_id"]: r for r in out["rows"]}
    assert set(rows) == {"N1", "N2", "N3"}                       # N4's load is zero: no sub-catchment
    n1 = rows["N1"]
    assert n1["population"] == pytest.approx(70.0)                # R20, 1 ha
    assert n1["trade_flow"] == pytest.approx(0.5 * 9450 / 86400 + 0.5 * 14976 / 86400, abs=1e-5)  # one trade profile
    assert (n1["wwn_residential_ha"], n1["wwn_commercial_ha"], n1["wwn_industrial_ha"]) == (1.0, 0.5, 0.5)
    assert n1["total_area"] == 2.0 and n1["additional_foul_flow"] is None and n1["notes"] is None
    n2 = rows["N2"]
    assert n2["population"] == 0 and n2["additional_foul_flow"] == pytest.approx(0.3 + 10 * 600 / 86400, abs=1e-5)
    assert n2["wastewater_profile"] == 1 and n2["trade_profile"] is None and n2["total_area"] == 0.01
    assert "M1 manual ADWF" in n2["notes"] and "node load CP-N2" in n2["notes"]
    n3 = rows["N3"]                                               # broadacre: gross x 0.75, R12.5 -> R15
    assert n3["population"] == pytest.approx(1.5 * 52.5) and n3["wwn_rcodes"] == "R15 1.50 ha"
    text = "\n".join(w)
    assert "drain to a node that is not in the model" in text and "X" in text
    assert "no net area" in text and "P" in text
    assert "extra_flow_lps" in text and "E" in text
    assert out["summary"]["profiles"] == ["res"]
    assert out["summary"]["adwf_lps"] == pytest.approx(sum(r["wwn_adwf_lps"] for r in out["rows"]))


def test_wet_ground_population_is_scaled_to_the_profile_per_capita():
    w = []
    subs = [_subs(subcatchment_id="LU-N1-R15", rcode="R15", ground="wet")]
    out = icm_export.subcatchments(subs, [], {}, {"N1"}, w)
    r = out["rows"][0]
    pc = out["summary"]["per_capita_lpd"]                         # wet south: R20 row 220 L/p/d
    assert pc == 220
    assert r["population"] * pc / 86400 == pytest.approx(52.5 * 230 / 86400, abs=1e-5)   # R15 wet: 230 L/p/d
    assert r["wwn_adwf_lps"] == pytest.approx(52.5 * 230 / 86400, abs=1e-5)


def test_no_loads_removes_stale_subcatchment_table(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    out = tmp_path / "icm"
    r = tools_impl.export_icm(a, Messages(a), demo_gpkg, str(out))
    fc = os.path.join(r["gdb"], "ICM_Subcatchments")
    assert fc in a.memory and os.path.isfile(r["subcatchments_csv"])
    con = sqlite3.connect(demo_gpkg)
    con.execute("DELETE FROM wwn_subcatchments")
    con.commit()
    con.close()
    r2 = tools_impl.export_icm(a, Messages(a), demo_gpkg, str(out))
    assert r2["subcatchments_csv"] is None and fc not in a.memory
    assert not os.path.exists(os.path.join(str(out), "demo_ICM_subcatchments.csv"))
    assert "loads (the model has none)" in open(r2["notes"], encoding="utf-8").read()


def test_every_object_has_the_same_system_type(fake_arcpy, demo_gpkg, tmp_path):
    """ICM engineering validation: 'Node is a different system type than the subcatchment'."""
    a = fake_arcpy([])
    r = tools_impl.export_icm(a, Messages(a), demo_gpkg, str(tmp_path / "icm"))
    rows = r["nodes"] + r["conduits"] + r["pumps"] + r["subcatchments"]
    assert r["subcatchments"] and {x["system_type"] for x in rows} == {"foul"}
    for fields in (icm_export.NODE_FIELDS, icm_export.CONDUIT_FIELDS, icm_export.PUMP_FIELDS,
                   icm_export.SUBCATCHMENT_FIELDS):
        assert ("system_type", "TEXT") in fields
    with open(r["nodes_csv"], newline="") as fh:
        assert {n["system_type"] for n in csv.DictReader(fh)} == {"foul"}
    assert "system_type = foul on every node" in open(r["notes"], encoding="utf-8").read()


# ------------------------------------------------------------------ sub-catchment boundaries (polygons)
DDL = ("CREATE TABLE wwn_land_use_catchments (fid INTEGER PRIMARY KEY AUTOINCREMENT, geom MULTIPOLYGON, "
       "node_id TEXT NOT NULL UNIQUE, area_ha REAL, loaded_ha REAL, adwf_lps REAL, parts INTEGER, label_x REAL, "
       "label_y REAL, run_at TEXT)")


def square(cx, cy, half):
    return [(cx - half, cy - half), (cx - half, cy + half), (cx + half, cy + half), (cx + half, cy - half),
            (cx - half, cy - half)]


def add_polygons(gp, nodes, extra=(), parts=None, null=()):
    """Create wwn_land_use_catchments (as Calculate Existing Demand will) with a square 20 m around each node
    (two squares for nodes in `parts`); `extra` = node ids with no sub-catchment."""
    from wwnet_arcgis import shared
    blob = shared.core("demand").multipolygon_blob
    parts = parts or ()
    con = sqlite3.connect(gp)
    con.execute(DDL)
    con.execute("INSERT INTO gpkg_contents (table_name, data_type, identifier, srs_id) "
                "VALUES ('wwn_land_use_catchments', 'features', 'wwn_land_use_catchments', 7850)")
    con.execute("INSERT INTO gpkg_geometry_columns VALUES ('wwn_land_use_catchments', 'geom', 'MULTIPOLYGON', "
                "7850, 0, 0)")
    pts = {}
    for nid, g in con.execute("SELECT node_id, geom FROM wwn_nodes"):
        pts[nid] = fa.gpkg_point_xy(g)
    for nid in list(nodes) + list(extra):
        x, y = pts[nid]
        polys = [[square(x, y, 10.0)]] + ([[square(x + 50, y, 5.0)]] if nid in parts else [])
        con.execute("INSERT INTO wwn_land_use_catchments (geom, node_id, area_ha, loaded_ha, adwf_lps, parts, "
                    "label_x, label_y, run_at) VALUES (?,?,?,?,?,?,?,?,'t')",
                    (None if nid in null else blob(polys), nid, 0.04, 0.03, 0.1, len(polys), x + 1.0, y + 2.0))
    con.commit()
    con.close()
    return pts


def circle_area(pts):
    return 0.5 * abs(sum(a.X * b.Y - b.X * a.Y for a, b in zip(pts, pts[1:] + pts[:1])))


def strip(rows):
    return [{k: v for k, v in r.items() if k not in ("x", "y", "_poly", "_label")} for r in rows]


def run_export(fake_arcpy, gp, tmp_path, name="icm", **kw):
    a = fake_arcpy([])
    r = tools_impl.export_icm(a, Messages(a), gp, str(tmp_path / name), **kw)
    return a, r


def test_polygons_from_the_table_and_circles_for_the_rest(fake_arcpy, demo_gpkg, tmp_path):
    a0, r0 = run_export(fake_arcpy, demo_gpkg, tmp_path, "plain")
    ids = [x["node_id"] for x in r0["subcatchments"]]
    assert len(ids) >= 4
    withpoly, without = ids[:-2], ids[-2:]
    pts = add_polygons(demo_gpkg, withpoly, parts={withpoly[0]})
    a, r = run_export(fake_arcpy, demo_gpkg, tmp_path, "poly")
    fc = a.memory[os.path.join(r["gdb"], "ICM_Subcatchments")]
    assert fc["geom"] == "POLYGON" and len(fc["rows"]) == len(ids)
    by = {x["subcatchment_id"]: x for x in fc["rows"]}
    for nid in withpoly:
        g = by[nid]["SHAPE@"]
        assert g.partCount == (2 if nid == withpoly[0] else 1)
        assert g.area == pytest.approx(400.0 + (100.0 if nid == withpoly[0] else 0.0))
        assert (by[nid]["x"], by[nid]["y"]) == pytest.approx((g.labelPoint.X, g.labelPoint.Y), abs=1e-3)
    for nid in without:                                   # circle of total_area on the node
        x = by[nid]
        assert x["SHAPE@"].partCount == 1
        assert circle_area(x["SHAPE@"].pts) == pytest.approx(x["total_area"] * 1e4, rel=0.01)
        assert (x["x"], x["y"]) == pytest.approx(pts[nid], abs=1e-3)
        cx = sum(p.X for p in x["SHAPE@"].pts) / len(x["SHAPE@"].pts)
        assert cx == pytest.approx(pts[nid][0], abs=0.01)
    # total_area (the load area) and every other attribute are unchanged by the polygons
    assert strip(r["subcatchments"]) == strip(r0["subcatchments"])
    info = "\n".join(t for k, t in a.log if k == "info")
    assert (f"Sub-catchment boundaries: {len(withpoly)} land-use polygons, {len(without)} circles of total_area "
            "(no polygon), 1 multi-part") in info
    assert any("more than one part" in t and "tell WWNet" in t for k, t in a.log if k == "warn")
    notes = open(r["notes"], encoding="utf-8").read()
    assert "POLYGON feature class" in notes and "visual only" in notes and "rejects multi-part" in notes
    with open(r["subcatchments_csv"], newline="") as fh:
        csvrows = {x["node_id"]: x for x in csv.DictReader(fh)}
    assert float(csvrows[withpoly[0]]["x"]) == pytest.approx(by[withpoly[0]]["x"], abs=1e-3)
    assert float(csvrows[withpoly[0]]["total_area"]) == pytest.approx(by[withpoly[0]]["total_area"])


def test_no_table_exports_circles_with_otherwise_identical_attributes(fake_arcpy, demo_gpkg, tmp_path):
    a, r = run_export(fake_arcpy, demo_gpkg, tmp_path)
    fc = a.memory[os.path.join(r["gdb"], "ICM_Subcatchments")]
    assert fc["geom"] == "POLYGON"
    n = len(r["subcatchments"])
    assert all(row["SHAPE@"].geom_kind == "POLYGON" for row in fc["rows"])
    assert r["boundaries"] == {"table": False, "polygons": 0, "circles": n, "multipart": 0, "stale": 0}
    assert f"0 land-use polygons, {n} circles of total_area (no polygon), 0 multi-part" in \
        "\n".join(t for _, t in a.log)
    assert not any("multi-part" in t and k == "warn" for k, t in a.log)


def test_stale_polygons_and_null_geometry(fake_arcpy, demo_gpkg, tmp_path):
    _a0, r0 = run_export(fake_arcpy, demo_gpkg, tmp_path, "plain")
    ids = [x["node_id"] for x in r0["subcatchments"]]
    gp_nodes = [n for (n,) in q(demo_gpkg, "SELECT node_id FROM wwn_nodes") if n not in ids]
    assert gp_nodes
    add_polygons(demo_gpkg, ids[:2], extra=gp_nodes[:1], null={ids[1]})
    a, r = run_export(fake_arcpy, demo_gpkg, tmp_path, "poly")
    assert r["boundaries"]["polygons"] == 1 and r["boundaries"]["stale"] == 1
    assert r["boundaries"]["circles"] == len(ids) - 1
    warns = "\n".join(t for k, t in a.log if k == "warn")
    assert "no exported sub-catchment" in warns and gp_nodes[0] in warns and "no geometry" in warns


def test_output_crs_28350_projects_polygons_and_label(fake_arcpy, demo_gpkg, tmp_path):
    _a0, r0 = run_export(fake_arcpy, demo_gpkg, tmp_path, "plain")
    ids = [x["node_id"] for x in r0["subcatchments"]]
    add_polygons(demo_gpkg, ids[:1])
    a = fake_arcpy([])
    a.project_shift = {28350: (100.0, -50.0)}             # what the cursor's spatial_reference does
    label = next(k for k in icm_export.OUT_SR if icm_export.OUT_SR[k] == 28350)
    r = tools_impl.export_icm(a, Messages(a), demo_gpkg, str(tmp_path / "p"), out_sr_label=label)
    fc = a.memory[os.path.join(r["gdb"], "ICM_Subcatchments")]
    assert fc["sr"].factoryCode == 28350
    row = next(x for x in fc["rows"] if x["subcatchment_id"] == ids[0])
    xs = [p[0] for p in row["SHAPE@"].polys[0][0]]
    assert row["x"] == pytest.approx(row["SHAPE@"].labelPoint.X, abs=1e-3)
    assert min(xs) < row["x"] < max(xs)
    a2, r2 = run_export(fake_arcpy, demo_gpkg, tmp_path, "p7850")
    row2 = next(x for x in a2.memory[os.path.join(r2["gdb"], "ICM_Subcatchments")]["rows"]
                if x["subcatchment_id"] == ids[0])
    assert row["x"] - row2["x"] == pytest.approx(100.0, abs=1e-2)


def test_fake_arcpy_rejects_a_point_in_a_polygon_class(fake_arcpy, tmp_path):
    a = fake_arcpy([])
    a.gdbs.add("g")
    a.management.CreateFeatureclass("g", "poly", "POLYGON", spatial_reference=None)
    with a.da.InsertCursor(os.path.join("g", "poly"), ["SHAPE@"]) as ins:
        with pytest.raises(RuntimeError):
            ins.insertRow([a.PointGeometry(a.Point(1, 2))])
        ins.insertRow([a.Polygon(a.Array([a.Point(0, 0), a.Point(0, 1), a.Point(1, 1)]))])


def test_report_only_and_gravity_only_paths(fake_arcpy, demo_gpkg, tmp_path):
    _a0, r0 = run_export(fake_arcpy, demo_gpkg, tmp_path, "plain")
    add_polygons(demo_gpkg, [x["node_id"] for x in r0["subcatchments"]][:3])
    a, r = run_export(fake_arcpy, demo_gpkg, tmp_path, "rep", report_only=True)
    assert r["gdb"] is None and not any(k.endswith("ICM_Subcatchments") for k in a.memory)
    a, r = run_export(fake_arcpy, demo_gpkg, tmp_path, "grav", gravity_only=True)
    fc = a.memory[os.path.join(r["gdb"], "ICM_Subcatchments")]
    assert fc["geom"] == "POLYGON"
    assert r["boundaries"]["polygons"] + r["boundaries"]["stale"] == 3


def test_wwn_label_from_the_table_else_the_fallback(fake_arcpy, demo_gpkg, tmp_path):
    names = [f for f, _ in icm_export.SUBCATCHMENT_FIELDS]
    assert names[names.index("wwn_rcodes") + 1] == "wwn_label"
    a0, r0 = run_export(fake_arcpy, demo_gpkg, tmp_path, "plain")          # no table: fallback from the node's loads
    rows0 = {x["node_id"]: x for x in r0["subcatchments"]}
    ids = sorted(rows0)
    assert all(x["wwn_label"] for x in rows0.values())
    res = [x for x in rows0.values() if x["wwn_rcodes"]]
    assert res and all(x["wwn_label"].startswith(x["wwn_rcodes"].split(" ")[0]) or "R" in x["wwn_label"] for x in res)
    add_polygons(demo_gpkg, ids[:2])                                       # older table without a label column
    _a, r1 = run_export(fake_arcpy, demo_gpkg, tmp_path, "old")
    assert {x["node_id"]: x["wwn_label"] for x in r1["subcatchments"]} == {k: v["wwn_label"] for k, v in rows0.items()}
    con = sqlite3.connect(demo_gpkg)
    con.execute("ALTER TABLE wwn_land_use_catchments ADD COLUMN label TEXT")
    con.execute("UPDATE wwn_land_use_catchments SET label='General commercial' WHERE node_id=?", (ids[0],))
    con.commit()
    con.close()
    a2, r2 = run_export(fake_arcpy, demo_gpkg, tmp_path, "new")
    by = {x["node_id"]: x["wwn_label"] for x in r2["subcatchments"]}
    assert by[ids[0]] == "General commercial"                              # the table label wins
    assert by[ids[1]] == rows0[ids[1]]["wwn_label"]                        # NULL label in the table: fallback
    fc = a2.memory[os.path.join(r2["gdb"], "ICM_Subcatchments")]
    assert {x["subcatchment_id"]: x["wwn_label"] for x in fc["rows"]}[ids[0]] == "General commercial"
    assert "wwn_label = what the load was calculated from" in open(r2["notes"], encoding="utf-8").read()


def test_fallback_label_weights_are_adwf():
    subs = [_subs(subcatchment_id="LU-N1-R20", net_area_ha=1.0),
            _subs(subcatchment_id="LU-N1-IND", land_use="industrial", rcode=None, net_area_ha=0.5),
            _subs(subcatchment_id="M1", outlet_node_id="N2", adwf_lps=0.3)]
    loads = [{"load_id": "CP-N2", "node_id": "N2", "connections": 10, "adwf_lps": None, "profile_id": None}]
    rows = {r["node_id"]: r for r in icm_export.subcatchments(subs, loads, {}, {"N1", "N2"}, [])["rows"]}
    assert rows["N1"]["wwn_label"].startswith("R20") and "Industrial" in rows["N1"]["wwn_label"]
    assert rows["N2"]["wwn_label"].startswith("manual ADWF") and "node load" in rows["N2"]["wwn_label"]
