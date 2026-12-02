"""ICM Ruby import package (core/icm_ruby.py): rows, files, and the generated scripts run against a fake ICM."""
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from wwnet.core import demand, icm_ruby, native

RUBY_DIR = Path(__file__).resolve().parent / "ruby"
FORBIDDEN = ("subprocess", "windll", "anthropic", "CryptProtectData")
ruby = pytest.mark.skipif(shutil.which("ruby") is None, reason="ruby not installed")


def _model_json():
    return json.dumps({
        "nodes": [
            {"node_id": "A", "geom": [0, 0], "node_type": "ac", "invert_level": 10.0, "surface_level": 13.0,
             "chamber_diameter_mm": 1050},
            {"node_id": "B", "geom": [50, 0], "node_type": "ac", "invert_level": 9.5, "surface_level": 12.8},
            {"node_id": "WW", "geom": [100, 0], "node_type": "wet_well", "invert_level": 9.0, "surface_level": 12.5},
            {"node_id": "OUT1", "geom": [100, 80], "node_type": "outfall", "invert_level": 8.0,
             "status": "existing"}],
        "conduits": [
            {"conduit_id": "C1", "us_node_id": "A", "ds_node_id": "B", "dn": 225, "geom": [[0, 0], [50, 0]],
             "us_invert": 10.0, "ds_invert": 9.5, "length_m": 50.0},
            {"conduit_id": "C2", "us_node_id": "B", "ds_node_id": "WW", "dn": 225, "internal_diameter_mm": 220.0,
             "geom": [[50, 0], [75, 5], [100, 0]], "us_invert": 9.5, "ds_invert": 9.0, "ks_mm": 1.5},
            {"conduit_id": "C3", "us_node_id": "B", "ds_node_id": "OUT1", "dn": 150, "geom": [[50, 0], [100, 80]],
             "us_invert": 9.5, "ds_invert": 8.0}],
        "pump_stations": [
            {"ps_id": "PS1", "wet_well_node_id": "WW", "discharge_node_id": "OUT1", "rising_main_id": "RM1",
             "geom": [100, 0], "pump_rate_lps": 12.0, "start_level": 10.5, "stop_level": 9.5,
             "wet_well_area_m2": 7.0}],
        "pumps": [{"pump_id": "P1", "ps_id": "PS1", "role": "duty"},
                  {"pump_id": "P2", "ps_id": "PS1", "role": "standby"}],
        "rising_mains": [
            {"rm_id": "RM1", "ps_id": "PS1", "discharge_node_id": "OUT1", "dn": 100, "geom": [[100, 0], [100, 80]],
             "roughness_type": "hw_c", "roughness": 120.0, "length_m": 80.0}],
        "subcatchments": [
            {"subcatchment_id": "LU-A-1", "outlet_node_id": "A", "net_area_ha": 2.0, "land_use": "residential",
             "adwf_lps": 0.5},
            {"subcatchment_id": "LU-A-2", "outlet_node_id": "A", "net_area_ha": 0.5, "land_use": "commercial",
             "adwf_lps": 0.2}],
        "node_loads": [{"load_id": "L1", "node_id": "A", "adwf_lps": 0.1}]})


@pytest.fixture(scope="module")
def gpkg(tmp_path_factory):
    mod = native.get()
    if mod is None or not hasattr(mod, "write_model"):
        pytest.skip("wwnet_native not available")
    path = tmp_path_factory.mktemp("icmruby") / "demo.gpkg"
    mod.write_model(str(path), _model_json())
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE wwn_land_use_catchments (fid INTEGER PRIMARY KEY AUTOINCREMENT, geom MULTIPOLYGON, "
                "node_id TEXT NOT NULL UNIQUE, label TEXT, area_ha REAL, label_x REAL, label_y REAL)")
    small = [(0, 0), (0, 5), (5, 5), (5, 0), (0, 0)]
    big = [(-10, -10), (-10, 30), (30, 30), (30, -10), (-10, -10)]
    blob = demand.multipolygon_blob([[small], [big]])
    con.execute("INSERT INTO wwn_land_use_catchments (geom, node_id, label, area_ha, label_x, label_y) "
                "VALUES (?,?,?,?,?,?)", (blob, "A", "R20 2.00 ha", 2.5, 4.0, 6.0))
    con.commit()
    con.close()
    return str(path)


def by(rows, key):
    return {r[key]: r for r in rows}


def test_rows(gpkg):
    d = icm_ruby.rows_from_gpkg(gpkg, 180.0)
    nodes = by(d["nodes"], "node_id")
    assert set(nodes) == {"A", "B", "WW", "OUT1", "PS1_DEL"}
    assert nodes["OUT1"]["exists_ok"] == 1 and nodes["OUT1"]["node_type"] == "Outfall"
    assert nodes["A"]["exists_ok"] is None and nodes["A"]["node_type"] == "Manhole"
    assert nodes["A"]["x"] == 0.0 and nodes["A"]["ground_level"] == 13.0 and nodes["A"]["chamber_floor"] == 10.0
    assert nodes["WW"]["chamber_area"] == 7.0
    dl = nodes["PS1_DEL"]
    assert dl["node_type"] == "Break" and dl["x"] == 101.0 and dl["y"] == 0.0 and dl["chamber_floor"] == 9.0

    links = {(c["us_node_id"], c["ds_node_id"]): c for c in d["conduits"]}
    assert [c["link_suffix"] for c in d["conduits"] if c["us_node_id"] == "B"] == ["1", "2"]
    c2 = links[("B", "WW")]
    assert c2["conduit_width"] == 220.0 and c2["bottom_roughness_CW"] == 1.5 and c2["point_array"] == [
        50, 0, 75, 5, 100, 0]
    assert links[("A", "B")]["bottom_roughness_CW"] == 1.0 and links[("A", "B")]["conduit_length"] == 50.0
    rm = links[("PS1_DEL", "OUT1")]
    assert rm["solution_model"] == "ForceMain" and rm["us_headloss_type"] == "None"
    assert rm["roughness_type"] == "HW" and rm["bottom_roughness_HW"] == 120.0 and rm["bottom_roughness_CW"] is None
    assert rm["us_invert"] == 9.0 and rm["ds_invert"] == 8.0 and rm["conduit_width"] == 100.0
    assert rm["point_array"][:2] == [101.0, 0.0]

    assert len(d["pumps"]) == 1
    p = d["pumps"][0]
    assert (p["us_node_id"], p["ds_node_id"], p["link_type"]) == ("WW", "PS1_DEL", "Fixpmp")
    assert p["discharge"] == 12.0 and p["switch_on_level"] == 10.5 and p["switch_off_level"] == 9.5

    assert len(d["subcatchments"]) == 1
    s = d["subcatchments"][0]
    assert s["subcatchment_id"] == s["node_id"] == "A" and s["system_type"] == "foul"
    assert s["population"] == pytest.approx(0.5 * 86400 / 180.0, abs=0.01)
    assert s["trade_flow"] == 0.2 and s["additional_foul_flow"] == 0.1 and s["total_area"] == 2.5
    assert s["contributing_area"] == 0.0 and s["connectivity"] == 100.0
    assert s["wastewater_profile"] == 1 and s["trade_profile"] == 1
    assert s["boundary_array"] == [-10, -10, -10, 30, 30, 30, 30, -10]       # largest ring, closing point dropped
    assert (s["x"], s["y"]) == (4.0, 6.0) and s["user_text_1"] == "R20 2.00 ha"
    assert d["counts"] == {"nodes": 5, "conduits": 4, "pumps": 1, "subcatchments": 1}


def test_package_files_and_text(gpkg, tmp_path):
    r = icm_ruby.write_package(gpkg, tmp_path, scenario="Concept 1", per_capita_lpd=180.0)
    folder = Path(r["folder"])
    assert folder.name == "demo_ICM_ruby"
    names = {p.name for p in folder.iterdir()}
    assert names == {"nodes.tsv", "conduits.tsv", "pumps.tsv", "subcatchments.tsv", "import_to_icm.rb",
                     "wwnet_icm_probe.rb", "README.txt"}
    assert len(r["files"]) == 7
    lines = (folder / "nodes.tsv").read_text().splitlines()
    assert lines[0].split("\t") == icm_ruby.NODE_COLUMNS and len(lines) == 6
    out = {l.split("\t")[0]: l.split("\t") for l in lines[1:]}
    assert out["OUT1"][icm_ruby.NODE_COLUMNS.index("exists_ok")] == "1"
    assert "\r" not in (folder / "conduits.tsv").read_text()
    for p in folder.iterdir():
        txt = p.read_text()
        for bad in FORBIDDEN:
            assert bad not in txt, (p.name, bad)
    for bad in FORBIDDEN:
        assert bad not in Path(icm_ruby.__file__).read_text()
    assert "SCENARIO = 'Concept 1'" in (folder / "import_to_icm.rb").read_text()


def test_tsv_formatting():
    t = icm_ruby.tsv_text(["a", "b", "c", "d"], [{"a": 1.5000001, "b": "x\ty\nz", "c": [0.0, 1.25], "d": None}])
    assert t == "a\tb\tc\td\n1.5\tx y z\t0 1.25\t\n"


@pytest.fixture(scope="module")
def pkg(gpkg, tmp_path_factory):
    return Path(icm_ruby.write_package(gpkg, tmp_path_factory.mktemp("pkg"))["folder"])


def run_fake(script, seed="hw_node:OUT1", env=None):
    import os
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run(["ruby", str(RUBY_DIR / "run_fake.rb"), str(script), seed], capture_output=True, text=True,
                       env=e, timeout=60)
    assert p.returncode == 0, p.stderr + p.stdout
    line = [x for x in p.stdout.splitlines() if x.startswith("FAKE_SUMMARY ")][0]
    return json.loads(line[len("FAKE_SUMMARY "):]), p.stdout


@ruby
def test_ruby_syntax(pkg):
    for name in ("import_to_icm.rb", "wwnet_icm_probe.rb"):
        p = subprocess.run(["ruby", "-c", str(pkg / name)], capture_output=True, text=True)
        assert p.returncode == 0, p.stderr


@ruby
def test_import_runs_on_fake_icm(pkg):
    s, out = run_fake(pkg / "import_to_icm.rb")
    assert "Concept" in s["scenarios"] and s["current"] == "Concept"
    assert s["committed"] == 1 and s["rolled_back"] == 0
    assert s["units"] is True                                                  # restored afterwards
    c = s["created"]
    assert c["hw_node"] == ["A", "B", "PS1_DEL", "WW"]                       # OUT1 is pre-existing
    assert c["hw_conduit"] == ["A.1", "B.1", "B.2", "PS1_DEL.1"]
    assert c["hw_pump"] == ["WW.1"] and c["hw_subcatchment"] == ["A"]
    lens = s["point_array_lengths"]
    assert lens["hw_conduit:B.1"] == 6 and lens["hw_conduit:A.1"] == 4 and lens["hw_pump:WW.1"] == 4
    f = s["fields"]
    assert f["hw_pump:WW.1"]["discharge"] == pytest.approx(0.012)           # 12 L/s x 0.001
    assert f["hw_pump:WW.1"]["link_type"] == "Fixpmp"
    assert f["hw_conduit:PS1_DEL.1"]["solution_model"] == "ForceMain"
    assert f["hw_conduit:B.1"]["conduit_width"] == 220.0
    assert f["hw_subcatchment:A"]["trade_flow"] == pytest.approx(0.0002)
    assert f["hw_subcatchment:A"]["additional_foul_flow"] == pytest.approx(0.0001)
    assert f["hw_subcatchment:A"]["population"] == pytest.approx(240.0)
    assert len(f["hw_subcatchment:A"]["boundary_array"]) == 8
    # the pre-existing outfall was not modified
    assert s["seeded"]["hw_node"] == [["OUT1", 0, 99.0]]
    log = (pkg / "import_log.txt").read_text()
    assert "nodes: 4 created, 0 updated, 1 skipped" in log and "discharge=0.001" in log


@ruby
def test_import_rolls_back_on_failure(pkg):
    s, out = run_fake(pkg / "import_to_icm.rb", env={"FAKE_FAIL_ID": "WW.1"})
    assert s["committed"] == 0 and s["rolled_back"] == 1
    assert "IMPORT FAILED" in out and "hw_pump WW.1" in out


@ruby
def test_import_without_network(pkg):
    s, out = run_fake(pkg / "import_to_icm.rb", env={"FAKE_NO_NETWORK": "1"})
    assert s["begun"] == 0 and "No network is open" in out


@ruby
def test_probe_always_rolls_back(pkg):
    s, out = run_fake(pkg / "wwnet_icm_probe.rb", seed="")
    assert s["committed"] == 0 and s["rolled_back"] == 1 and s["begun"] == 1
    log = (pkg / "probe_log.txt").read_text()
    assert "[OK]" in log and "Transaction rolled back" in log and "boundary_array" in log
    assert "use_user_units=false" in log
    s, out = run_fake(pkg / "wwnet_icm_probe.rb", seed="", env={"FAKE_ANSWER": "No"})
    assert s["begun"] == 0 and s["committed"] == 0
