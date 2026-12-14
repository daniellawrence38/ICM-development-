"""Export To ICM, ICM Exchange path: TSV tables + Ruby launcher (docs/ICM_EXCHANGE.md)."""
import importlib.machinery
import importlib.util
import os
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import fake_arcpy as fa
import test_demand as td
from test_icm_export import _pump_model
from wwnet_arcgis import icm_export, tools_impl
from wwnet_arcgis.messages import Messages

CONTRACT_HEADERS = {
    "hw_node": ["node_id:s", "node_type:s", "system_type:s", "x:n", "y:n", "ground_level:n", "flood_level:n",
                "flood_type:s", "chamber_floor:n", "chamber_area:n", "shaft_area:n", "asset_id:s", "notes:s"]
    + [f"user_text_{i}:s" for i in range(1, 8)],
    "hw_head_discharge": ["head_discharge_id:s", "head:n", "discharge:n"],
    "hw_conduit": ["us_node_id:s", "link_suffix:s", "ds_node_id:s", "system_type:s", "us_invert:n", "ds_invert:n",
                   "conduit_length:n", "shape:s", "conduit_width:n", "conduit_height:n", "solution_model:s",
                   "us_headloss_type:s", "ds_headloss_type:s", "roughness_type:s", "bottom_roughness_CW:n",
                   "top_roughness_CW:n", "bottom_roughness_HW:n", "top_roughness_HW:n", "asset_id:s", "notes:s",
                   "point_array:a"] + [f"user_text_{i}:s" for i in range(1, 7)],
    "hw_pump": ["us_node_id:s", "link_suffix:s", "ds_node_id:s", "system_type:s", "link_type:s", "switch_on_level:n",
                "switch_off_level:n", "discharge:n", "head_discharge_id:s", "notes:s"]
    + [f"user_text_{i}:s" for i in range(1, 4)],
    "hw_subcatchment": ["subcatchment_id:s", "node_id:s", "system_type:s", "total_area:n", "contributing_area:n",
                        "connectivity:n", "population:n", "wastewater_profile:n", "trade_flow:n", "trade_profile:n",
                        "additional_foul_flow:n", "x:n", "y:n", "boundary_array:a", "notes:s", "user_text_1:s",
                        "user_text_2:s"] + [f"user_number_{i}:n" for i in range(1, 5)],
}
SOURCE = {"hw_node": "nodes", "hw_head_discharge": "head_discharge", "hw_conduit": "conduits", "hw_pump": "pumps",
          "hw_subcatchment": "subcatchments"}


def read_tsv(path):
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    assert "\r" not in text and text.endswith("\n")
    lines = text[:-1].split("\n")
    return lines[0].split("\t"), [ln.split("\t") for ln in lines[1:]]


def manifest(folder):
    _, rows = read_tsv(os.path.join(folder, "manifest.tsv"))
    return {k: v for k, v in rows}


def export(a, gp, tmp_path, name="out", **kw):
    return tools_impl.export_icm(a, Messages(a), gp, str(tmp_path / name), **kw)


def check_tables(r, d):
    ex = r["exchange"]
    for table, header in CONTRACT_HEADERS.items():
        path = os.path.join(ex["folder"], f"{table}.tsv")
        rows = d[SOURCE[table]]
        if not rows:
            assert not os.path.exists(path)
            continue
        h, cells = read_tsv(path)
        assert h == header, table
        assert len(cells) == len(rows) and all(len(c) == len(header) for c in cells)
    return ex


def test_demo_model_tables_match_build(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    r = export(a, demo_gpkg, tmp_path, icm_method="ICM Exchange script")
    ex = check_tables(r, r)
    assert r["gdb"] is None and not a.gdbs and not any("ICM_" in str(k) for k in a.memory)
    names = sorted(os.listdir(ex["folder"]))
    assert names == sorted(["manifest.tsv", "hw_node.tsv", "hw_conduit.tsv", "hw_subcatchment.tsv",
                            "wwnet_icm_import.rb", "demo_ICM_import.rb"])
    assert ex["counts"] == {"hw_node": r["counts"]["nodes"], "hw_conduit": r["counts"]["conduits"],
                            "hw_subcatchment": r["counts"]["subcatchments"]}
    h, rows = read_tsv(os.path.join(ex["folder"], "hw_conduit.tsv"))
    pa = h.index("point_array:a")
    for row in rows:
        nums = [float(x) for x in row[pa].split(" ")]
        assert len(nums) >= 4 and len(nums) % 2 == 0
    sh = h.index("shape:s")
    assert {row[sh] for row in rows} == {"CIRC"}
    # node x / y are the model points, 3 decimals
    hn, nrows = read_tsv(os.path.join(ex["folder"], "hw_node.tsv"))
    con = sqlite3.connect(demo_gpkg)
    want = {n: fa.gpkg_point_xy(g) for n, g in con.execute("SELECT node_id, geom FROM wwn_nodes")}
    con.close()
    for row in nrows:
        x, y = float(row[hn.index("x:n")]), float(row[hn.index("y:n")])
        assert (x, y) == pytest.approx(want[row[0]], abs=1e-3)
    m = manifest(ex["folder"])
    assert m["format"] == "wwnet-icm-exchange 1" and m["stem"] == "demo" and m["srid"] == "7850"
    assert m["tables"] == "hw_node,hw_conduit,hw_subcatchment" and m["count_hw_node"] == str(r["counts"]["nodes"])
    for key in ("gpkg", "exported_at", "wwnet_version", "total_population", "total_trade_flow_m3s",
                "total_additional_foul_flow_m3s", "total_adwf_lps", "multipart_boundaries", "user_fields"):
        assert key in m
    assert m["user_fields"].startswith("hw_node.user_text_1=wwn_outfall; ")
    assert "hw_subcatchment.user_number_4=wwn_industrial_ha" in m["user_fields"]


def test_user_fields_and_text_sanitised(fake_arcpy, demo_gpkg, tmp_path):
    con = sqlite3.connect(demo_gpkg)
    con.execute("UPDATE wwn_nodes SET notes='line one\nline\ttwo\r\nthree' WHERE node_id=(SELECT node_id FROM "
                "wwn_nodes ORDER BY node_id LIMIT 1)")
    con.commit()
    con.close()
    a = fake_arcpy([])
    r = export(a, demo_gpkg, tmp_path, icm_method="ICM Exchange script")
    h, rows = read_tsv(os.path.join(r["exchange"]["folder"], "hw_node.tsv"))
    first = next(x for x in rows if "line one" in x[h.index("notes:s")])
    assert first[h.index("notes:s")] == "line one line two  three"
    by = {x[0]: x for x in rows}
    for n in r["nodes"]:
        row = by[n["node_id"]]
        for i, (u, w) in enumerate(icm_export.ICM_USER_FIELDS["hw_node"], 1):
            assert h[h.index(f"{u}:s")] == f"{u}:s"
            assert row[h.index(f"{u}:s")] == ("" if n.get(w) is None else str(n[w]))
    # blank = not set
    assert any(x[h.index("flood_type:s")] == "" for x in rows)


def test_empty_cells_for_none_and_numbers_round_trip(demo_gpkg):
    d = icm_export.build(demo_gpkg)
    geo = icm_export.exchange_geometry(demo_gpkg, d)
    t = icm_export.exchange_tables(d, geo)
    h, rows = t["hw_conduit"]
    cw = h.index("bottom_roughness_CW:n")
    hw = h.index("bottom_roughness_HW:n")
    assert all(float(r[cw]) > 0 and r[hw] == "" for r in rows)
    assert all(not c.startswith("-nan") for r in rows for c in r)
    assert t["hw_pump"][1] == [] and t["hw_head_discharge"][1] == []


def test_units_litres_per_second_to_cubic_metres(fake_arcpy, demo_gpkg, tmp_path):
    _pump_model(demo_gpkg, curve=True)
    a = fake_arcpy([])
    r = export(a, demo_gpkg, tmp_path, icm_method="ICM Exchange script")
    ex = check_tables(r, r)
    assert set(ex["tables"]) == {"hw_node", "hw_head_discharge", "hw_conduit", "hw_pump", "hw_subcatchment"}
    h, rows = read_tsv(ex["tables"]["hw_head_discharge"])
    assert len(rows) == len(r["head_discharge"]) == 8
    for src, row in zip(r["head_discharge"], rows):
        assert row[0] == src["head_discharge_id"]
        assert float(row[h.index("head:n")]) == pytest.approx(src["head"])
        assert float(row[h.index("discharge:n")]) == pytest.approx(src["discharge"] * 0.001, abs=1e-9)
    assert ex["counts"]["hw_head_discharge"] == len({s["head_discharge_id"] for s in r["head_discharge"]}) == 2
    hp, prow = read_tsv(ex["tables"]["hw_pump"])
    assert [p[hp.index("link_type:s")] for p in prow] == [p["link_type"] for p in r["pumps"]]
    assert [p[hp.index("user_text_3:s")] for p in prow] == [p["wwn_role"] for p in r["pumps"]]
    # rising main is in hw_conduit with its ForceMain model and a polyline from the delivery node
    hc, crow = read_tsv(ex["tables"]["hw_conduit"])
    rm = next(c for c in crow if c[hc.index("user_text_1:s")] == "RM1")
    assert rm[hc.index("solution_model:s")] == "ForceMain" and rm[hc.index("user_text_2:s")] == "rising_main"
    pts = [float(v) for v in rm[hc.index("point_array:a")].split(" ")]
    assert len(pts) >= 4
    hn, nrow = read_tsv(ex["tables"]["hw_node"])
    pos = {n[0]: (float(n[hn.index("x:n")]), float(n[hn.index("y:n")])) for n in nrow}
    assert (pts[0], pts[1]) == pytest.approx(pos["PS1_DEL"], abs=1e-3)
    assert (pts[-2], pts[-1]) == pytest.approx(pos["D"], abs=1e-3)
    assert pos["PS1_DEL"][0] == pytest.approx(pos["WW"][0] + icm_export.DELIVERY_OFFSET_M)


def test_fixed_rate_pump_discharge_converted(fake_arcpy, demo_gpkg, tmp_path):
    _pump_model(demo_gpkg, curve=False)
    a = fake_arcpy([])
    r = export(a, demo_gpkg, tmp_path, icm_method="ICM Exchange script")
    h, rows = read_tsv(r["exchange"]["tables"]["hw_pump"])
    fix = [p for p in r["pumps"] if p["link_type"] == "Fixpmp"]
    assert fix and fix[0]["discharge"] == pytest.approx(12.5)
    assert float(rows[0][h.index("discharge:n")]) == pytest.approx(0.0125)
    assert "hw_head_discharge" not in r["exchange"]["tables"]


def test_rising_main_geometry_is_used_and_reversed_to_flow(fake_arcpy, demo_gpkg, tmp_path):
    from pressure_line import line_blob_between
    _pump_model(demo_gpkg)
    con = sqlite3.connect(demo_gpkg)
    con.execute("UPDATE wwn_rising_mains SET geom=?", (line_blob_between(con, "D", "WW", mid=(5.0, 7.0)),))
    con.commit()
    con.close()
    a = fake_arcpy([])
    r = export(a, demo_gpkg, tmp_path, icm_method="ICM Exchange script")
    hc, crow = read_tsv(r["exchange"]["tables"]["hw_conduit"])
    rm = next(c for c in crow if c[hc.index("user_text_1:s")] == "RM1")
    pts = [float(v) for v in rm[hc.index("point_array:a")].split(" ")]
    # the drawn line starts at the discharge node D and ends at the wet well; the delivery node (US) is at the
    # line's first vertex, so the delivery -> D conduit keeps the drawn direction
    assert len(pts) == 6 and (pts[2], pts[3]) != (pts[0], pts[1])


@pytest.fixture
def flows_world(fake_arcpy, flows_gpkg):
    layers = []
    a = fake_arcpy(layers)
    a.sources["C:/d/zones"] = {"fields": [("OBJECTID", "OID"), ("ZONE", "String"), ("Shape", "Geometry")],
                               "sr": td.GDA2020, "rows": [dict(r) for r in td.ZONE_ROWS]}
    a.sources["C:/d/rcodes"] = {"fields": [("OBJECTID", "OID"), ("R_CODE_NO", "String"), ("Shape", "Geometry")],
                                "sr": td.GDA2020, "rows": [dict(r) for r in td.RCODE_ROWS]}
    lyr = {k: fa.make_layer(k, f"C:/d/{k}") for k in ("zones", "rcodes")}
    td.run(a, lyr, flows_gpkg)
    return a, flows_gpkg


def test_subcatchment_table_units_boundary_and_label(flows_world, tmp_path):
    a, gp = flows_world
    r = export(a, gp, tmp_path, icm_method="ICM Exchange script")
    ex = check_tables(r, r)
    rows_src = r["subcatchments"]
    assert rows_src and ex["counts"]["hw_subcatchment"] == len(rows_src)
    h, rows = read_tsv(ex["tables"]["hw_subcatchment"])
    col = {n.split(":")[0]: i for i, n in enumerate(h)}
    con = sqlite3.connect(gp)
    polys = {n: (lx, ly, g) for n, lx, ly, g in con.execute(
        "SELECT node_id, label_x, label_y, geom FROM wwn_land_use_catchments")}
    nodes = {n: fa.gpkg_point_xy(g) for n, g in con.execute("SELECT node_id, geom FROM wwn_nodes")}
    con.close()
    assert polys and set(polys) <= {x["node_id"] for x in rows_src}
    seen_ring = 0
    for src, row in zip(rows_src, rows):
        assert row[col["subcatchment_id"]] == src["subcatchment_id"]
        if src["trade_flow"]:
            assert float(row[col["trade_flow"]]) == pytest.approx(src["trade_flow"] * 0.001, abs=1e-10)
        else:
            assert row[col["trade_flow"]] == ""
        if src["additional_foul_flow"]:
            assert float(row[col["additional_foul_flow"]]) == pytest.approx(src["additional_foul_flow"] * 0.001,
                                                                            abs=1e-10)
        assert float(row[col["population"]]) == pytest.approx(src["population"])
        assert float(row[col["user_number_1"]]) == pytest.approx(src["wwn_adwf_lps"])   # L/s, unchanged
        x, y = float(row[col["x"]]), float(row[col["y"]])
        nid = src["node_id"]
        if nid in polys:
            assert (x, y) == pytest.approx(polys[nid][:2], abs=1e-3)
            nums = [float(v) for v in row[col["boundary_array"]].split(" ")]
            assert len(nums) >= 6 and len(nums) % 2 == 0
            assert (nums[0], nums[1]) != (nums[-2], nums[-1])                    # no closing vertex
            seen_ring += 1
        else:
            assert (x, y) == pytest.approx(nodes[nid], abs=1e-3) and row[col["boundary_array"]] == ""
    assert seen_ring == len(polys)
    m = manifest(ex["folder"])
    assert float(m["total_population"]) == pytest.approx(sum(s["population"] for s in rows_src), abs=1e-6)
    assert float(m["total_trade_flow_m3s"]) == pytest.approx(sum(s["trade_flow"] or 0 for s in rows_src) * 0.001,
                                                             abs=1e-8)
    assert float(m["total_adwf_lps"]) == pytest.approx(sum(s["wwn_adwf_lps"] for s in rows_src), abs=1e-6)
    assert m["count_hw_subcatchment"] == str(len(rows_src)) and m["multipart_boundaries"] == "0"


def test_multipart_polygon_uses_largest_part(demo_gpkg):
    import struct

    def ring(x0, y0, x1, y1):
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]

    def poly(r):
        return struct.pack("<BII", 1, 3, 1) + struct.pack("<I", len(r)) + b"".join(struct.pack("<dd", *p) for p in r)
    parts = [poly(ring(0, 0, 1, 1)), poly(ring(10, 10, 30, 30))]
    wkb = struct.pack("<BII", 1, 6, 2) + b"".join(parts)
    blob = b"GP" + bytes([0, 1]) + struct.pack("<i", 7850) + wkb
    assert icm_export._gpkg_polygons(blob)[1][0][2] == (30.0, 30.0)
    big, n = icm_export._largest_ring(icm_export._gpkg_polygons(blob))
    assert n == 2 and big == [(10.0, 10.0), (30.0, 10.0), (30.0, 30.0), (10.0, 30.0)]
    assert icm_export._gpkg_polygons(b"junk") is None and icm_export._largest_ring(None) == (None, 0)


def test_gda94_projects_with_geometry_objects(flows_world, tmp_path, monkeypatch):
    a, gp = flows_world
    code = {}
    orig = a.SpatialReference
    a.SpatialReference = lambda c: (code.setdefault(c, NS(factoryCode=c, name=f"EPSG:{c}",
                                                          shift=(100.0, -50.0) if c == 28350 else (0.0, 0.0))))
    assert orig
    base = export(a, gp, tmp_path, "gda2020", icm_method="ICM Exchange script")
    moved = export(a, gp, tmp_path, "gda94", out_sr_label="GDA94 / MGA zone 50 (EPSG:28350)",
                   icm_method="ICM Exchange script")
    assert a.env.geographicTransformations == "GDA_1994_To_GDA2020_NTv2_Conformal_and_Distortion"
    assert manifest(moved["exchange"]["folder"])["srid"] == "28350"
    for table, xs in (("hw_node", ("x:n", "y:n")), ("hw_subcatchment", ("x:n", "y:n"))):
        h0, r0 = read_tsv(base["exchange"]["tables"][table])
        h1, r1 = read_tsv(moved["exchange"]["tables"][table])
        for u, v in zip(r0, r1):
            assert float(v[h1.index("x:n")]) == pytest.approx(float(u[h0.index("x:n")]) + 100.0, abs=1e-3)
            assert float(v[h1.index("y:n")]) == pytest.approx(float(u[h0.index("y:n")]) - 50.0, abs=1e-3)
    h0, r0 = read_tsv(base["exchange"]["tables"]["hw_conduit"])
    h1, r1 = read_tsv(moved["exchange"]["tables"]["hw_conduit"])
    for u, v in zip(r0, r1):
        p0, p1 = u[h0.index("point_array:a")].split(" "), v[h1.index("point_array:a")].split(" ")
        assert len(p0) == len(p1)
        assert [float(c) for c in p1[:2]] == pytest.approx([float(p0[0]) + 100.0, float(p0[1]) - 50.0], abs=1e-3)
    h0, r0 = read_tsv(base["exchange"]["tables"]["hw_subcatchment"])
    h1, r1 = read_tsv(moved["exchange"]["tables"]["hw_subcatchment"])
    ib = h0.index("boundary_array:a")
    shifted = 0
    for u, v in zip(r0, r1):
        if u[ib]:
            b0, b1 = [float(c) for c in u[ib].split(" ")], [float(c) for c in v[ib].split(" ")]
            assert len(b0) == len(b1) and b1[0] == pytest.approx(b0[0] + 100.0, abs=1e-3)
            shifted += 1
    assert shifted
    # no geoprocessing tool is needed for the projection (the fake would raise on any unknown tool)
    assert not a.gdbs


def test_launcher_text_and_escaping(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    odd = tmp_path / "it's a \\ folder"
    r = tools_impl.export_icm(a, Messages(a), demo_gpkg, str(odd), icm_method="ICM Exchange script",
                              icm_database="C:\\ICM\\it's.icmm", icm_group="Group's")
    ex = r["exchange"]
    text = open(ex["launcher"], encoding="utf-8").read()
    assert os.path.basename(ex["launcher"]) == "demo_ICM_import.rb"
    lines = text.split("\n")
    assert lines[0].startswith("# WWNet -> InfoWorks ICM import, generated by Export To ICM on ")
    assert "ICMExchange.exe" in lines[1] and "Network > Run Ruby Script" in lines[2]
    data = re.search(r"^WWNET_DATA = '(.*)'$", text, re.M).group(1)
    assert "\\'" in data and "\\\\" not in data           # quote escaped; a backslash becomes a forward slash
    assert re.search(r"^WWNET_DATABASE = 'C:/ICM/it\\'s\.icmm' ", text, re.M)
    assert re.search(r"^WWNET_GROUP = 'Group\\'s' ", text, re.M)
    assert re.search(r"^WWNET_NETWORK = 'demo \d{4}-\d{2}-\d{2} \d{4}' ", text, re.M)
    assert text.rstrip().endswith("load File.join(WWNET_DATA, 'wwnet_icm_import.rb')")
    assert os.path.isfile(os.path.join(ex["folder"], "wwnet_icm_import.rb"))
    # plain path: forward slashes only
    plain = icm_export.launcher_text("C:\\m\\x.gpkg", "C:\\out\\x_ICM_exchange", "", "WWNet", "x 2026-12-02 1430",
                                     "2026-12-02 14:30")
    assert "WWNET_DATA = 'C:/out/x_ICM_exchange'" in plain and "WWNET_DATABASE = ''" in plain
    assert "WWNET_NETWORK = 'x 2026-12-02 1430'" in plain
    odd = icm_export.launcher_text("a.gpkg", "/o", "host:40000/db\\x", "G\\r'p", "n", "t")
    assert "WWNET_DATABASE = 'host:40000/db\\\\x'" in odd and "WWNET_GROUP = 'G\\\\r\\'p'" in odd


def test_write_exchange_removes_stale_tables_and_names_network(demo_gpkg, tmp_path):
    import datetime
    _pump_model(demo_gpkg)
    d = icm_export.build(demo_gpkg)
    geo = icm_export.exchange_geometry(demo_gpkg, d)
    folder = str(tmp_path / "ex")
    now = datetime.datetime(2026, 12, 2, 14, 30, 5)
    res = icm_export.write_exchange(folder, d, geo, gpkg_path=demo_gpkg, srid=7850, stem="demo", version="9.9",
                                    now=now)
    assert res["network_name"] == "demo 2026-12-02 1430" and set(res["tables"]) >= {"hw_pump", "hw_head_discharge"}
    m = manifest(folder)
    assert m["exported_at"] == "2026-12-02T14:30:05" and m["wwnet_version"] == "9.9"
    assert m["tables"] == "hw_node,hw_head_discharge,hw_conduit,hw_pump,hw_subcatchment"
    assert m["count_hw_head_discharge"] == "2" and m["count_hw_pump"] == "2"
    d2 = icm_export.build(demo_gpkg)
    d2["pumps"], d2["head_discharge"] = [], []
    icm_export.write_exchange(folder, d2, geo, gpkg_path=demo_gpkg, srid=7850, stem="demo", version="9.9", now=now)
    assert not os.path.exists(os.path.join(folder, "hw_pump.tsv"))
    assert not os.path.exists(os.path.join(folder, "hw_head_discharge.tsv"))
    assert manifest(folder)["tables"] == "hw_node,hw_conduit,hw_subcatchment" and "count_hw_pump" not in manifest(folder)


def test_extra_node_positions(demo_gpkg):
    _pump_model(demo_gpkg)
    d = icm_export.build(demo_gpkg)
    geo = icm_export.exchange_geometry(demo_gpkg, d)
    ww, dn = geo["node_xy"]["WW"], geo["node_xy"]["PS1_DEL"]
    assert dn == pytest.approx((ww[0] + icm_export.DELIVERY_OFFSET_M, ww[1]))
    assert geo["srid"] == 7850


def test_methods_through_export_icm(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    both = export(a, demo_gpkg, tmp_path, "both")
    assert both["gdb"] and both["exchange"] and os.path.isfile(both["nodes_csv"])
    assert os.path.join(both["gdb"], "ICM_Nodes") in a.memory
    info = [t for k, t in a.log if k == "info"]
    assert any("ICM Exchange folder" in t and both["exchange"]["launcher"] in t and "ICMExchange.exe" in t
               for t in info)
    assert any(k == "warn" and "set WWNET_DATABASE in" in t and both["exchange"]["launcher"] in t for k, t in a.log)
    notes = open(both["notes"], encoding="utf-8").read()
    assert "ICM Exchange (no ODIC)" in notes and "Network > Run Ruby Script" in notes
    assert "wwn_outfall" in notes and "_ICM_validation.csv" in notes and "Open Data Import Centre" in notes

    a2 = fake_arcpy([])
    ex_only = export(a2, demo_gpkg, tmp_path, "ex", icm_method="ICM Exchange script", icm_database="C:/x/y.icmm")
    assert ex_only["gdb"] is None and ex_only["nodes_csv"] is None and ex_only["exchange"]
    assert not a2.gdbs and not any("ICM_" in str(k) for k in a2.memory)
    assert sorted(f for f in os.listdir(tmp_path / "ex")) == ["demo_ICM_connectivity.csv", "demo_ICM_exchange",
                                                              "demo_ICM_import_notes.txt"]
    assert not any(k == "warn" and "WWNET_DATABASE" in t for k, t in a2.log)
    assert "C:/x/y.icmm" in open(ex_only["exchange"]["launcher"], encoding="utf-8").read()
    notes2 = open(ex_only["notes"], encoding="utf-8").read()
    assert "ICM Exchange (no ODIC)" in notes2 and "Colebrook" not in notes2

    a3 = fake_arcpy([])
    odic = export(a3, demo_gpkg, tmp_path, "odic", icm_method="ODIC (file geodatabase)")
    assert odic["exchange"] is None and odic["gdb"] in a3.gdbs
    assert not os.path.exists(tmp_path / "odic" / "demo_ICM_exchange")
    assert "ICM Exchange (no ODIC)" not in open(odic["notes"], encoding="utf-8").read()

    with pytest.raises(RuntimeError, match="Unknown ICM import method"):
        export(a3, demo_gpkg, tmp_path, "bad", icm_method="Smoke signals")


def test_report_only_ignores_exchange(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    r = export(a, demo_gpkg, tmp_path, "rep", report_only=True, icm_method="ICM Exchange script")
    assert not os.path.exists(tmp_path / "rep" / "demo_ICM_exchange")
    assert r["gdb"] is None and r.get("exchange") is None


def test_dem_fill_reaches_exchange(fake_arcpy, demo_gpkg, tmp_path):
    con = sqlite3.connect(demo_gpkg)
    nid = con.execute("SELECT node_id FROM wwn_nodes ORDER BY node_id LIMIT 1").fetchone()[0]
    con.execute("UPDATE wwn_nodes SET surface_level=NULL WHERE node_id=?", (nid,))
    con.commit()
    con.close()
    a = fake_arcpy([])
    a.dem_fn = lambda x, y: "33,5"
    r = export(a, demo_gpkg, tmp_path, icm_method="ICM Exchange script", dem="C:/d/dem")
    h, rows = read_tsv(r["exchange"]["tables"]["hw_node"])
    row = next(x for x in rows if x[0] == nid)
    assert row[h.index("ground_level:n")] != "" and row[h.index("user_text_6:s")] == "DEM"


def _load_pyt():
    pyt = Path(__file__).resolve().parents[1] / "WWNet.pyt"
    loader = importlib.machinery.SourceFileLoader("wwnet_pyt_icm_exchange", str(pyt))
    spec = importlib.util.spec_from_loader("wwnet_pyt_icm_exchange", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_pyt_parameters_and_enabling(fake_arcpy, demo_gpkg, tmp_path):
    fake_arcpy([])
    mod = _load_pyt()
    tool = mod.ExportToICM()
    params = tool.getParameterInfo()
    names = [p.name for p in params]
    assert names[-4:] == ["icm_method", "icm_database", "icm_group", "out_gpkg"]
    pm, pdb, pg = (params[names.index(n)] for n in ("icm_method", "icm_database", "icm_group"))
    assert pm.displayName == "ICM import method" and pm.value == "Both"
    assert list(pm.filter.list) == list(icm_export.ICM_METHODS)
    assert pdb.displayName == "ICM database (optional)" and pdb.parameterType == "Optional"
    assert pg.displayName == "ICM model group" and pg.value == "WWNet"
    assert {pm.category, pdb.category, pg.category} == {"ICM Exchange"}
    p = mod._Params(params)
    tool.update(p)
    assert pdb.enabled is not False and pg.enabled is not False
    pm.value = "ODIC (file geodatabase)"
    tool.update(p)
    assert pdb.enabled is False and pg.enabled is False
    pm.value = "ICM Exchange script"
    tool.update(p)
    assert pdb.enabled is True and pg.enabled is True
    # run() passes the three values through
    seen = {}
    monkey = NS(export_icm=lambda *args, **kw: seen.update(kw))
    mod.impl = monkey
    p["gpkg"].value, p["out_folder"].value = demo_gpkg, str(tmp_path)
    pdb.value, pg.value = "C:/m.icmm", "Grp"
    assert tool.run(p, None) == demo_gpkg
    assert seen["icm_method"] == "ICM Exchange script" and seen["icm_database"] == "C:/m.icmm"
    assert seen["icm_group"] == "Grp"


def test_command_line_uses_the_icm_2024_exchange_exe():
    """The user's ICM Exchange (ICM Ultimate 2024 install folder, confirmed 2026-12-02): the line is ready to paste."""
    launcher = r"C:\out\demo_ICM_exchange\demo_ICM_import.rb"
    assert icm_export.command_line(launcher) == \
        r'"C:\Program Files\Autodesk\InfoWorks ICM Ultimate 2024\ICMExchange.exe" "C:\out\demo_ICM_exchange\demo_ICM_import.rb"'
    text = icm_export.launcher_text("m.gpkg", "C:/out/demo_ICM_exchange", "", "WWNet", "demo", "now")
    assert r"InfoWorks ICM Ultimate 2024\ICMExchange.exe" in text.splitlines()[1]
