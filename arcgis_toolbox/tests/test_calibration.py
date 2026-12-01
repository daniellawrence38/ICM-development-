"""Pump run time calibration: catchments, calibrate, measured file, table, tool."""
import csv
import importlib.machinery
import importlib.util
from types import SimpleNamespace as NS
import sqlite3
from pathlib import Path

import pytest

from wwnet_arcgis import calibration as cal, gpkg, shared, symbology, tools_impl
from wwnet_arcgis.messages import Messages
from xlsx_fixture import write_xlsx

TOOLBOX = Path(__file__).resolve().parents[1]
SRS = 7850

# Cascade: A1 -> A2 -> WWA (PSA, 12 L/s) pumps into B2;  B1 -> B2 -> WWB (PSB, 18 L/s) pumps to the outfall OUT.
# Loads (L/s): A1 2, A2 1 (L_A = 3);  B1 4, B2 2 (L_B = 6);  N1 0.5 drains to an outfall with no pump station.
# Modelled: T_A = 3 (6 h/day), T_B = 6 + 3 = 9 (12 h/day).
LOADS = {"A1": 2.0, "A2": 1.0, "B1": 4.0, "B2": 2.0, "N1": 0.5}
NODES = {"A1": (0, 0), "A2": (100, 0), "WWA": (200, 0), "B1": (0, 100), "B2": (100, 100), "WWB": (200, 100),
         "OUT": (300, 100), "N1": (0, 200), "N2": (100, 200)}


def _blobs():
    return shared.core("repair")


@pytest.fixture
def model(tmp_path):
    path = str(tmp_path / "cal.gpkg")
    gpkg.create_model(path)
    r = _blobs()
    con = sqlite3.connect(path)
    for nid, xy in NODES.items():
        t = "wet_well" if nid.startswith("WW") else "outfall" if nid in ("OUT", "N2") else "ac"
        con.execute("INSERT INTO wwn_nodes (geom, node_id, node_type, surface_level, invert_level, status) "
                    "VALUES (?,?,?,?,?, 'existing')", (r.point_blob(xy, SRS), nid, t, 30.0, 25.0))

    def conduit(cid, us, ds, notes=None):
        con.execute("INSERT INTO wwn_conduits (geom, conduit_id, us_node_id, ds_node_id, dn, us_invert, ds_invert, "
                    "length_m, status, notes) VALUES (?,?,?,?,225,26.0,25.5,100,'existing',?)",
                    (r.line_blob([NODES[us], NODES[ds]], SRS), cid, us, ds, notes))
    for cid, us, ds in (("C1", "A1", "A2"), ("C2", "A2", "WWA"), ("C3", "B1", "B2"), ("C4", "B2", "WWB"),
                        ("C5", "N1", "N2")):
        conduit(cid, us, ds)
    conduit("OVF", "A2", "B1", "overflow pipe")            # must not connect A's catchment to B's
    for ps, ww, dn, rm, rate in (("PSA", "WWA", "B2", "RMA", 12.0), ("PSB", "WWB", "OUT", "RMB", 18.0)):
        con.execute("INSERT INTO wwn_pump_stations (geom, ps_id, wet_well_node_id, discharge_node_id, rising_main_id, "
                    "pump_rate_lps, status) VALUES (?,?,?,?,?,?, 'existing')",
                    (r.point_blob(NODES[ww], SRS), ps, ww, dn, rm, rate))
        con.execute("INSERT INTO wwn_rising_mains (rm_id, ps_id, discharge_node_id, dn, length_m, status) "
                    "VALUES (?,?,?,150,300,'existing')", (rm, ps, dn))
    for i, (nid, lps) in enumerate(LOADS.items()):
        con.execute("INSERT INTO wwn_node_loads (load_id, node_id, adwf_lps, source) VALUES (?,?,?, 'manual')",
                    (f"L{i}", nid, lps))
    con.commit()
    con.close()
    return path


def _edit(path, *sql):
    con = sqlite3.connect(path)
    for s in sql:
        con.execute(s)
    con.commit()
    con.close()


def _q(path, sql, *a):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, a).fetchall()
    finally:
        con.close()


def _row(res, ps):
    return next(r for r in res["rows"] if r["ps_id"] == ps)


# ------------------------------------------------------------------ catchments

def test_catchments_cascade(model):
    cat = cal.catchments(model)
    a, b = cat["stations"]["PSA"], cat["stations"]["PSB"]
    assert sorted(a["local_nodes"]) == ["A1", "A2", "WWA"] and sorted(b["local_nodes"]) == ["B1", "B2", "WWB"]
    assert a["local_lps"] == pytest.approx(3.0) and b["local_lps"] == pytest.approx(6.0)
    assert a["downstream"] == "PSB" and b["downstream"] is None and b["upstream"] == ["PSA"]
    assert a["total_lps"] == pytest.approx(3.0) and b["total_lps"] == pytest.approx(9.0)
    assert a["hours"] == pytest.approx(6.0) and b["hours"] == pytest.approx(12.0)
    assert cat["order"] == ["PSA", "PSB"]
    assert cat["not_pumped"]["count"] == 1 and cat["not_pumped"]["adwf_lps"] == pytest.approx(0.5)
    assert cat["not_pumped"]["nodes"] == ["N1"] and not cat["warnings"]
    assert not a["flags"] and not b["flags"]


def test_catchments_match_the_icm_export_adwf(model):
    from wwnet_arcgis import icm_export
    rows = icm_export.build(model)["subcatchments"]
    cat = cal.catchments(model)
    assert sum(r["wwn_adwf_lps"] for r in rows) == pytest.approx(
        sum(s["local_lps"] for s in cat["stations"].values()) + cat["not_pumped"]["adwf_lps"])


def test_discharge_from_rising_main_and_wet_well_discharge(model):
    _edit(model, "UPDATE wwn_pump_stations SET discharge_node_id=NULL WHERE ps_id='PSA'")
    assert cal.catchments(model)["stations"]["PSA"]["downstream"] == "PSB"       # from the rising main
    _edit(model, "UPDATE wwn_pump_stations SET discharge_node_id='WWB' WHERE ps_id='PSA'")
    assert cal.catchments(model)["stations"]["PSA"]["downstream"] == "PSB"       # discharge IS the wet well


def test_abandoned_station_and_conduit_skipped(model):
    _edit(model, "UPDATE wwn_pump_stations SET status='abandoned' WHERE ps_id='PSA'")
    cat = cal.catchments(model)
    assert list(cat["stations"]) == ["PSB"] and cat["stations"]["PSB"]["upstream"] == []
    assert cat["not_pumped"]["count"] == 3                                      # A1, A2 and N1 are not pumped now


def test_split_node_warned_and_kept_in_first_station(model):
    _edit(model, "INSERT INTO wwn_nodes (geom, node_id, node_type, status) SELECT geom, 'X', 'ac', 'existing' "
                 "FROM wwn_nodes WHERE node_id='A1'",
          "INSERT INTO wwn_conduits (conduit_id, us_node_id, ds_node_id, dn, status) VALUES "
          "('CX1','X','WWA',225,'existing'), ('CX2','X','WWB',225,'existing')")
    cat = cal.catchments(model)
    assert "X" in cat["stations"]["PSA"]["local_nodes"] and "X" not in cat["stations"]["PSB"]["local_nodes"]
    assert any("split flow" in w and "PSB" in w for w in cat["warnings"])


def test_station_cycle_warned(model):
    _edit(model, "UPDATE wwn_pump_stations SET discharge_node_id='A1' WHERE ps_id='PSB'")
    cat = cal.catchments(model)
    assert any("cycle" in w for w in cat["warnings"])
    assert all("CYCLE" in s["flags"] for s in cat["stations"].values())


def test_no_pump_rate_and_curve_flags(model):
    _edit(model, "UPDATE wwn_pump_stations SET pump_rate_lps=NULL",
          "INSERT INTO wwn_pumps (pump_id, ps_id, role, curve_json) VALUES ('P1','PSB','duty','[[0,30],[20,10]]')")
    cat = cal.catchments(model)
    assert cat["stations"]["PSA"]["flags"] == ["NO_PUMP_RATE"] and cat["stations"]["PSA"]["hours"] is None
    assert cat["stations"]["PSB"]["flags"] == ["RATE_FROM_CURVE_UNKNOWN"]
    assert cat["stations"]["PSB"]["total_lps"] == pytest.approx(9.0)             # flows still cascade


def test_over_capacity_flag(model):
    _edit(model, "UPDATE wwn_pump_stations SET pump_rate_lps=2.5 WHERE ps_id='PSA'")
    s = cal.catchments(model)["stations"]["PSA"]
    assert "OVER_CAPACITY" in s["flags"] and s["hours"] == pytest.approx(28.8)


# ------------------------------------------------------------------ calibrate

def test_factors_hand_computed(model):
    cat = cal.catchments(model)
    res = cal.calibrate(cat, {"PSA": {"hours": 7.2}, "PSB": {"hours": 15.0, "days": 20}})
    a, b = _row(res, "PSA"), _row(res, "PSB")
    assert a["measured_lps"] == pytest.approx(3.6) and a["local_measured_lps"] == pytest.approx(3.6)
    assert a["factor"] == pytest.approx(1.2) and a["rate_source"] == "model (register design flow)"
    assert b["measured_lps"] == pytest.approx(11.25) and b["upstream_measured_lps"] == pytest.approx(3.6)
    assert b["local_measured_lps"] == pytest.approx(7.65) and b["factor"] == pytest.approx(1.275)
    assert b["measured_days"] == 20 and b["modelled_hours"] == pytest.approx(12.0) and b["flags"] == ""
    assert a["band"] == "above 1.1" and b["band"] == "above 1.1"
    s = res["summary"]
    assert s["with_factor"] == 2 and s["overall_factor"] == pytest.approx((3.6 + 7.65) / 9.0)
    assert cal.node_factors(cat, res) == {"A1": 1.2, "A2": 1.2, "WWA": 1.2, "B1": 1.275, "B2": 1.275, "WWB": 1.275}


def test_upstream_without_data_uses_modelled(model):
    res = cal.calibrate(cal.catchments(model), {"PSB": {"hours": 15.0}})
    a, b = _row(res, "PSA"), _row(res, "PSB")
    assert a["flags"] == "NO_DATA" and a["factor"] is None and a["band"] == "no data"
    assert b["upstream_measured_lps"] == pytest.approx(3.0) and b["local_measured_lps"] == pytest.approx(8.25)
    assert b["factor"] == pytest.approx(8.25 / 6.0) and "UPSTREAM_MODELLED" in b["flags"]


def test_negative_local_high_hours_and_out_of_range(model):
    cat = cal.catchments(model)
    res = cal.calibrate(cat, {"PSA": {"hours": 24.0}, "PSB": {"hours": 8.0}})
    a, b = _row(res, "PSA"), _row(res, "PSB")
    assert "HIGH_RUN_HOURS" in a["flags"] and "FACTOR_OUT_OF_RANGE" in a["flags"]      # k = 12 / 3 = 4
    assert b["local_measured_lps"] == pytest.approx(6.0 - 12.0) and b["factor"] is None
    assert "NEGATIVE_LOCAL" in b["flags"] and b["band"] == "not computed"
    assert cal.node_factors(cat, res) == {}                                   # nothing safe to apply
    assert cal.node_factors(cat, res, include_flagged=True)["A1"] == pytest.approx(4.0)
    res = cal.calibrate(cat, {"PSA": {"hours": 6.0}}, {"factor_min": 0.6, "factor_max": 1.5})
    assert _row(res, "PSA")["factor"] == pytest.approx(1.0) and _row(res, "PSA")["flags"] == ""
    res = cal.calibrate(cat, {"PSA": {"hours": 3.0}}, {"factor_min": 0.4})        # 0.5: inside a looser minimum
    assert "FACTOR_OUT_OF_RANGE" not in _row(res, "PSA")["flags"]
    res = cal.calibrate(cat, {"PSA": {"hours": 3.0}})
    assert "FACTOR_OUT_OF_RANGE" in _row(res, "PSA")["flags"]


def test_no_local_load(model):
    _edit(model, "DELETE FROM wwn_node_loads WHERE node_id IN ('A1', 'A2')")
    res = cal.calibrate(cal.catchments(model), {"PSA": {"hours": 5.0}})
    a = _row(res, "PSA")
    assert "NO_LOCAL_LOAD" in a["flags"] and a["factor"] is None


def test_unmatched_ids(model):
    res = cal.calibrate(cal.catchments(model), {"PSA": {"hours": 6.0}, "S999": {"hours": 4.0}})
    assert res["unmatched"] == ["S999"] and any("S999" in w for w in res["warnings"])
    assert res["summary"]["unmatched"] == ["S999"]


def test_measured_rate_overrides_and_missing_rate(model):
    _edit(model, "UPDATE wwn_pump_stations SET pump_rate_lps=NULL WHERE ps_id='PSA'")
    cat = cal.catchments(model)
    res = cal.calibrate(cat, {"PSA": {"hours": 6.0}})
    a = _row(res, "PSA")
    assert "NO_PUMP_RATE" in a["flags"] and a["factor"] is None and a["measured_lps"] is None
    res = cal.calibrate(cat, {"PSA": {"hours": 6.0, "rate_lps": 10.0}})
    a = _row(res, "PSA")
    assert a["rate_source"] == "measured" and a["measured_lps"] == pytest.approx(2.5)
    assert a["factor"] == pytest.approx(2.5 / 3.0, abs=1e-4) and "NO_PUMP_RATE" not in a["flags"]
    res = cal.calibrate(cal.catchments(model), {"PSA": {"hours": 6.0, "rate_lps": 9.0}, "PSB": {"hours": 12.0}})
    assert _row(res, "PSA")["modelled_hours"] == 8.0                          # 24 x 3 / the measured 9 L/s
    assert _row(res, "PSB")["upstream_measured_lps"] == pytest.approx(2.25)   # 6 h x 9 L/s / 24


# ------------------------------------------------------------------ input and template

def test_template_written_and_read_back(model, tmp_path):
    cat = cal.catchments(model)
    p = tmp_path / "t.csv"
    assert cal.write_template(str(p), cat) == 2
    rows = list(csv.DictReader(open(p, newline="", encoding="utf-8")))
    assert [r["ps_id"] for r in rows] == ["PSA", "PSB"] and rows[1]["modelled_hours"] == "12.00"
    assert rows[0]["model_pump_rate_lps"] == "12" and rows[0]["run_hours_per_day"] == ""
    measured, warn = cal.read_file(str(p))
    assert measured == {} and not warn                                         # blank = skipped
    rows[0]["run_hours_per_day"], rows[1]["run_hours_per_day"], rows[1]["days"] = "7.2", "15", "12"
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    measured, warn = cal.read_file(str(p))
    assert measured == {"PSA": {"hours": 7.2, "rate_lps": None, "days": None},
                        "PSB": {"hours": 15.0, "rate_lps": None, "days": 12}}


def test_read_csv_headers_case_and_bad_rows(tmp_path):
    p = tmp_path / "m.csv"
    p.write_text("﻿PS_ID, Run_Hours_Per_Day ,Pump_Rate_LPS\nps1,7.5,20\nPS2,abc,\nPS3,30,\n,5,\nPS4,4,\n",
                 encoding="utf-8")
    measured, warn = cal.read_file(str(p))
    assert measured == {"ps1": {"hours": 7.5, "rate_lps": 20.0, "days": None},
                        "PS4": {"hours": 4.0, "rate_lps": None, "days": None}}
    assert len(warn) == 2 and "not a number" in warn[0] and "outside 0 to 24" in warn[1]
    p.write_text("a,b\n1,2\n")
    with pytest.raises(ValueError, match="ps_id and run_hours_per_day"):
        cal.read_file(str(p))


def test_read_xlsx_with_text_values(tmp_path):
    p = tmp_path / "m.xlsx"
    write_xlsx(p, {"Sheet1": {1: {"A": "PS_ID", "B": "Run hours per day", "C": "Pump rate lps", "D": "Days"},
                              2: {"A": "'PSA", "B": "'7.2", "C": "'12.5", "D": 10},
                              3: {"A": "psb", "B": 15.0}}})
    measured, warn = cal.read_file(str(p))
    assert measured == {"PSA": {"hours": 7.2, "rate_lps": 12.5, "days": 10},
                        "psb": {"hours": 15.0, "rate_lps": None, "days": None}} and not warn


def test_match_ids_case_and_sap_suffix(model):
    cat = cal.catchments(model)
    m = cal.match_ids({"psa": {"hours": 1}, "PSB-001": {"hours": 2}, "zzz": {"hours": 3}}, cat)
    assert sorted(m) == ["PSA", "PSB", "zzz"]


# ------------------------------------------------------------------ table

def test_write_result_and_rewrite(model):
    cat = cal.catchments(model)
    res = cal.calibrate(cat, {"PSA": {"hours": 7.2}, "PSB": {"hours": 15.0}})
    assert cal.write_result(model, res["rows"], "2026-12-01T00:00:00Z") == 2
    r = _q(model, "SELECT ps_id, downstream_ps, upstream_ps, local_nodes, factor, band, run_at FROM wwn_ps_calibration "
                  "ORDER BY ps_id")
    assert r == [("PSA", "PSB", "", 3, 1.2, "above 1.1", "2026-12-01T00:00:00Z"),
                 ("PSB", None, "PSA", 3, 1.275, "above 1.1", "2026-12-01T00:00:00Z")]
    assert _q(model, "SELECT geometry_type_name, srs_id FROM gpkg_geometry_columns WHERE table_name=?", cal.TABLE) \
        == [("POINT", SRS)]
    assert _q(model, "SELECT identifier, min_x, max_x FROM gpkg_contents WHERE table_name=?", cal.TABLE) \
        == [(cal.TITLE, 200.0, 200.0)]
    geoms = dict(_q(model, "SELECT ps_id, geom FROM wwn_ps_calibration"))
    assert geoms["PSA"] == dict(_q(model, "SELECT ps_id, geom FROM wwn_pump_stations"))["PSA"]
    cal.write_result(model, cal.calibrate(cat, {"PSA": {"hours": 6.0}})["rows"])           # rewritten, not appended
    assert _q(model, "SELECT count(*), max(measured_hours) FROM wwn_ps_calibration") == [(2, 6.0)]
    assert _q(model, "SELECT count(*) FROM gpkg_contents WHERE table_name=?", cal.TABLE) == [(1,)]


# ------------------------------------------------------------------ the measured table

def test_set_clear_overwrite_and_validation(model):
    assert cal.read_measured(model) == {}                                      # no table yet
    cal.set_measured(model, "PSA", 7.2)
    cal.set_measured(model, "PSB", 15, rate_lps=17.5, notes="Jan-Mar 2026")
    m = cal.read_measured(model)
    assert m["PSA"]["hours"] == 7.2 and m["PSA"]["rate_lps"] is None and m["PSA"]["entered_at"]
    assert m["PSB"]["hours"] == 15.0 and m["PSB"]["rate_lps"] == 17.5 and m["PSB"]["notes"] == "Jan-Mar 2026"
    assert _q(model, "SELECT data_type, identifier FROM gpkg_contents WHERE table_name=?", cal.RUN_HOURS_TABLE) \
        == [("attributes", cal.RUN_HOURS_TITLE)]
    cal.set_measured(model, "PSA", 8.0)                                        # overwrite, not a second row
    assert _q(model, "SELECT count(*) FROM wwn_ps_run_hours") == [(2,)] and cal.read_measured(model)["PSA"]["hours"] == 8.0
    assert cal.clear_measured(model, "PSA") is True and cal.clear_measured(model, "PSA") is False
    assert list(cal.read_measured(model)) == ["PSB"]
    for bad in (0, -1, 24.5, "x", None):
        with pytest.raises(ValueError, match="Run hours"):
            cal.set_measured(model, "PSA", bad)
    cal.set_measured(model, "PSA", 24)                                         # 24 is allowed
    with pytest.raises(ValueError, match="pump rate"):
        cal.set_measured(model, "PSA", 5, rate_lps=0)
    with pytest.raises(ValueError, match="not in the model"):
        cal.set_measured(model, "NOPE", 5)


def test_calibrate_from_the_stored_entries(model):
    cal.set_measured(model, "PSA", 7.2)
    cal.set_measured(model, "PSB", 15.0)
    res = cal.calibrate(cal.catchments(model), cal.read_measured(model))
    assert _row(res, "PSB")["factor"] == pytest.approx(1.275)


# ------------------------------------------------------------------ the tools

def run(fake_arcpy, model, **kw):
    a = fake_arcpy([])
    res = tools_impl.calibrate_pump_run_times(a, Messages(a), model, **kw)
    return a, res, [t for _, t in a.log]


def run_set(fake_arcpy, model, ps, hours=None, **kw):
    a = fake_arcpy([])
    res = tools_impl.set_pump_run_hours(a, Messages(a), model, ps, hours, **kw)
    return a, res, [t for _, t in a.log]


def _tables(model):
    return {r[0] for r in _q(model, "SELECT name FROM sqlite_master")}


def test_calibrate_tool_end_to_end(fake_arcpy, model):
    cal.set_measured(model, "PSA", 7.2)
    cal.set_measured(model, "PSB", 15.0)
    a, res, log = run(fake_arcpy, model)
    assert ("PSA: modelled 6.0 h/day (3.0 L/s in), measured 7.2 h/day -> local 3.6 vs modelled 3.0 L/s, factor 1.20"
            in log)
    assert ("PSB: modelled 12.0 h/day (9.0 L/s in incl. 3.0 from PSA), measured 15.0 h/day -> local 7.7 vs "
            "modelled 6.0 L/s, factor 1.27") in log
    assert any(t.startswith("Not pumped") and "1 loaded node(s), 0.50 L/s" in t for t in log)
    assert any(t.startswith("2 station(s): 2 with measured data, 2 with a flow factor") for t in log)
    assert any(t.startswith("Wrote 2 station(s)") for t in log)
    assert _q(model, "SELECT count(*) FROM wwn_ps_calibration") == [(2,)]
    assert res["result"]["summary"]["with_factor"] == 2


def test_calibrate_tool_shows_stations_without_entries_and_flags_warn(fake_arcpy, model):
    a, res, log = run(fake_arcpy, model)
    assert "PSB: modelled 12.0 h/day (9.0 L/s in incl. 3.0 from PSA), no measured data [NO_DATA]" in log
    assert any("No measured run hours entered yet" in t for t in log)
    cal.set_measured(model, "PSA", 22)
    a, res, log = run(fake_arcpy, model)
    line = next(t for t in log if t.startswith("PSA:"))
    assert "[HIGH_RUN_HOURS, FACTOR_OUT_OF_RANGE]" in line and ("warn", line) in a.log
    assert ("info", next(t for t in log if t.startswith("PSB:"))) in a.log     # NO_DATA is only information


def test_calibrate_tool_preview_writes_nothing(fake_arcpy, model):
    cal.set_measured(model, "PSA", 6)
    a, res, log = run(fake_arcpy, model, preview=True)
    assert log[-1].startswith("Preview only") and res["result"] is not None
    assert "wwn_ps_calibration" not in _tables(model)


def test_calibrate_tool_factor_limits_and_errors(fake_arcpy, model, tmp_path):
    cal.set_measured(model, "PSA", 7.2)
    a, res, log = run(fake_arcpy, model, factor_max=1.1, preview=True)
    assert "FACTOR_OUT_OF_RANGE" in _row(res["result"], "PSA")["flags"]
    a, res, log = run(fake_arcpy, str(tmp_path / "nope.gpkg"))
    assert res is None and log[0].startswith("ERROR: model GeoPackage not found")
    _edit(model, "DELETE FROM wwn_pump_stations")
    a, res, log = run(fake_arcpy, model)
    assert res is None and "no pump stations" in log[0]


def test_set_pump_run_hours_end_to_end(fake_arcpy, model):
    a, res, log = run_set(fake_arcpy, model, "PSA", 7.2, notes="dry weeks")
    assert log[0] == "PSA: measured run hours 7.2 h/day stored."
    assert ("PSA: modelled 6.0 h/day (3.0 L/s in), measured 7.2 h/day -> local 3.6 vs modelled 3.0 L/s, factor 1.20"
            in log)
    assert not any(t.startswith("PSB:") for t in log)                           # only this station's line
    assert "PSA pumps to: PSB." in log
    assert _q(model, "SELECT ps_id, factor FROM wwn_ps_calibration ORDER BY ps_id") == [("PSA", 1.2), ("PSB", None)]
    a, res, log = run_set(fake_arcpy, model, "PSB", 15.0, rate_lps=18.0)
    assert "PSB is fed by: PSA." in log and any("factor 1.27" in t for t in log)
    assert _q(model, "SELECT factor FROM wwn_ps_calibration WHERE ps_id='PSB'") == [(1.275,)]
    a, res, log = run_set(fake_arcpy, model, "PSA", remove=True)
    assert log[0] == "PSA: measured run hours removed." and any("no measured data" in t for t in log)
    assert _q(model, "SELECT factor FROM wwn_ps_calibration WHERE ps_id='PSA'") == [(None,)]
    a, res, log = run_set(fake_arcpy, model, "PSA", remove=True)
    assert "nothing removed" in log[0]


def test_set_pump_run_hours_errors_are_warnings(fake_arcpy, model, tmp_path):
    for ps, h in (("PSA", 0), ("PSA", 25), ("NOPE", 5)):
        a, res, log = run_set(fake_arcpy, model, ps, h)
        assert res is None and log[0].startswith("ERROR:") and a.log[0][0] == "warn"
    assert "wwn_ps_run_hours" not in _tables(model) or _q(model, "SELECT count(*) FROM wwn_ps_run_hours") == [(0,)]
    a, res, log = run_set(fake_arcpy, str(tmp_path / "nope.gpkg"), "PSA", 5)
    assert res is None and log[0].startswith("ERROR: model GeoPackage not found")


def test_set_pump_run_hours_locked_model(fake_arcpy, model):
    con = sqlite3.connect(model)
    con.execute("BEGIN EXCLUSIVE")
    try:
        a = fake_arcpy([])
        import wwnet_arcgis.calibration as c
        orig = c.sqlite3.connect
        c.sqlite3.connect = lambda path, timeout=15, **kw: orig(path, timeout=0.2, **kw)
        try:
            res = tools_impl.set_pump_run_hours(a, Messages(a), model, "PSA", 5.0)
        finally:
            c.sqlite3.connect = orig
    finally:
        con.rollback()
        con.close()
    assert res is None and any(t.startswith("ERROR: The model GeoPackage is locked") for _, t in a.log)


# ------------------------------------------------------------------ styling and the .pyt

def test_symbology_registered_and_tolerant():
    assert symbology._STYLERS["wwn_ps_calibration"] is symbology.style_ps_calibration

    class Boom:
        @property
        def symbology(self):
            raise RuntimeError("no renderer")

    assert symbology.apply("wwn_ps_calibration", Boom(), NS(warn=lambda t: None)) is False


@pytest.fixture
def pyt(fake_arcpy):
    fake_arcpy([])
    loader = importlib.machinery.SourceFileLoader("wwnet_pyt_cal", str(TOOLBOX / "WWNet.pyt"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("wwnet_pyt_cal", loader))
    loader.exec_module(mod)
    return mod


def test_pyt_calibrate_tool(pyt):
    t = pyt.CalibratePumpRunTimes()
    assert t.label == "Calibrate Pump Run Times" and t.category == "5 Analysis"
    ps = t.getParameterInfo()
    assert [p.name for p in ps] == ["gpkg", "preview", "show_layer", "factor_min", "factor_max", "out_gpkg"]
    assert ps[1].displayName == "Preview only (write nothing)" and ps[3].category == "Options"
    assert pyt.CalibratePumpRunTimes in pyt.Toolbox().tools and pyt.SetPumpRunHours in pyt.Toolbox().tools
    ps[3].value, ps[4].value = 1.5, 1.2                     # min above max: dialog error
    t.updateMessages(ps)
    assert ps[4].message and "above" in ps[4].message


def test_pyt_set_run_hours_remove_greys_out_the_values(pyt, model):
    t = pyt.SetPumpRunHours()
    ps = t.getParameterInfo()
    by = {p.name: p for p in ps}
    by["gpkg"].value = model
    t.updateParameters(ps)
    assert all(by[n].enabled for n in ("hours", "rate", "notes"))
    by["remove"].value = True
    t.updateParameters(ps)
    assert not any(by[n].enabled for n in ("hours", "rate", "notes"))
    by["hours"].value = 30.0                                # ignored when removing: no dialog error
    t.updateMessages(ps)
    assert not by["hours"].message


def test_pyt_set_run_hours_dropdown_and_prefill(pyt, model):
    t = pyt.SetPumpRunHours()
    assert t.label == "Set Pump Run Hours" and t.category == "3 Edit"
    ps = t.getParameterInfo()
    assert [p.name for p in ps] == ["gpkg", "station", "hours", "rate", "notes", "remove", "out_gpkg"]
    assert ps[1].filter.type == "ValueList" and ps[2].parameterType == "Optional"
    cal.set_measured(model, "PSB", 15.0, rate_lps=17.5, notes="Jan")
    ps[0].value = model
    t.updateParameters(ps)
    assert ps[1].filter.list == ["PSA", "PSB"]
    ps[0].hasBeenValidated = True
    ps[1].value = "PSB"
    t.updateParameters(ps)
    v = {p.name: p.value for p in ps}
    assert (v["hours"], v["rate"], v["notes"], v["remove"]) == (15.0, 17.5, "Jan", False)
    ps[1].hasBeenValidated = False
    ps[1].value = "PSA"                                    # no entry: cleared fields
    t.updateParameters(ps)
    assert (ps[2].value, ps[3].value, ps[4].value) == (None, None, None)
    ps[1].hasBeenValidated = True
    ps[2].value = 9.0                                      # a user edit after validation is kept
    t.updateParameters(ps)
    assert ps[2].value == 9.0
    ps[0].value = "/nonexistent/x.gpkg"                    # unreadable model: no failure
    ps[0].hasBeenValidated = False
    t.updateParameters(ps)
    assert ps[1].filter.list == [] and ps[1].value is None


@pytest.fixture
def keep_modules():
    """execute() re-imports the WWNet modules (Update WWNet support); put the originals back for other tests."""
    import sys
    saved = {k: v for k, v in sys.modules.items() if k.startswith(("wwnet_arcgis", "wwnet_shared"))}
    yield
    for k in [k for k in sys.modules if k.startswith(("wwnet_arcgis", "wwnet_shared"))]:
        del sys.modules[k]
    sys.modules.update(saved)


def test_pyt_set_run_hours_messages_and_execute(pyt, model, keep_modules):
    t = pyt.SetPumpRunHours()
    ps = t.getParameterInfo()
    ps[2].value = 25.0
    t.updateMessages(ps)
    assert ps[2].message and "at most 24" in ps[2].message
    ps[2].value = 7.2
    ps[2].message = None
    ps[3].value = -1.0
    t.updateMessages(ps)
    assert ps[3].message and ps[2].message is None
    a = pyt.arcpy                                           # the fake the .pyt was loaded with
    ps[0].value, ps[1].value, ps[3].value = model, "PSA", None
    t.execute(ps, None)
    assert cal.read_measured(model)["PSA"]["hours"] == 7.2
    assert _q(model, "SELECT factor FROM wwn_ps_calibration WHERE ps_id='PSA'") == [(1.2,)]
    assert any("factor 1.20" in t for _, t in a.log)
    ps[2].value = None
    a.log.clear()
    t.execute(ps, None)                                     # no hours and no remove: an ERROR warning, nothing changed
    assert a.log[0][1].startswith("ERROR: enter the run hours") and cal.read_measured(model)["PSA"]["hours"] == 7.2
