"""End to end: Export To ICM (ICM Exchange method) -> the shipped Ruby library against the strict fake ICM API.

The fake refuses any field not in the contract (docs/ICM_EXCHANGE.md), so this catches the Python writer and the
Ruby reader drifting apart. Real ICM behaviour is NOT tested here."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import test_icm_exchange
from test_icm_exchange import manifest
from test_icm_export import _pump_model
from wwnet_arcgis import tools_impl
from wwnet_arcgis.messages import Messages

FAKE = Path(__file__).resolve().parent / "ruby" / "fake_icm.rb"
RUBY = shutil.which("ruby")
pytestmark = pytest.mark.skipif(RUBY is None, reason="ruby not installed")
flows_world = test_icm_exchange.flows_world          # pytest fixture (demo_flows + Calculate Existing Demand)


def export_and_run(a, gpkg, tmp_path):
    r = tools_impl.export_icm(a, Messages(a), gpkg, str(tmp_path / "out"), icm_method="ICM Exchange script",
                              icm_database="C:/models/scratch.icmm", icm_group="WWNet test")
    ex = r["exchange"]
    dump = tmp_path / "dump.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith("FAKE_ICM_")}
    env["FAKE_ICM_DUMP"] = str(dump)
    p = subprocess.run([RUBY, "-r", str(FAKE), ex["launcher"]], capture_output=True, text=True, env=env,
                       encoding="utf-8", timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(dump.read_text(encoding="utf-8"))
    log = Path(ex["folder"], f"{manifest(ex['folder'])['stem']}_ICM_import_log.txt").read_text(encoding="utf-8")
    return r, d, log


def check_clean_run(r, d, log):
    m = manifest(r["exchange"]["folder"])
    assert d["opened_path"] == "C:/models/scratch.icmm"
    assert [g["name"] for g in d["groups"]] == ["WWNet test"]
    net = d["networks"][0]
    assert net["commits"] == [f"WWNet export {m['stem']}"]
    for t in m["tables"].split(","):
        assert len(net["rows"].get(t, [])) == int(m[f"count_{t}"]), t
    assert "Refused fields:\n  none" in log
    assert "Refused rows:\n  none" in log
    assert "Unparsable numbers" not in log
    assert os.path.isfile(os.path.join(r["exchange"]["folder"], f"{m['stem']}_ICM_validation.csv"))
    return net["rows"]


def test_demo_export_imports_cleanly(fake_arcpy, demo_gpkg, tmp_path):
    r, d, log = export_and_run(fake_arcpy([]), demo_gpkg, tmp_path)
    rows = check_clean_run(r, d, log)
    assert len(rows["hw_node"]) == len(r["nodes"]) and len(rows["hw_conduit"]) == len(r["conduits"])
    c = rows["hw_conduit"][0]["values"]
    assert c["point_array"]["class"] == "Array" and len(c["point_array"]["value"]) >= 4


def test_pump_model_with_curve_imports_cleanly(fake_arcpy, demo_gpkg, tmp_path):
    _pump_model(demo_gpkg, curve=True)
    r, d, log = export_and_run(fake_arcpy([]), demo_gpkg, tmp_path)
    rows = check_clean_run(r, d, log)
    assert rows["hw_pump"] and rows["hw_head_discharge"]
    first = rows["hw_head_discharge"][0]
    curve = first["values"]["head_discharge_id"]["value"]
    pts = [h for h in r["head_discharge"] if h["head_discharge_id"] == curve]
    blob = first["blob"]
    assert len(blob) == len(pts) >= 2
    assert blob[-1]["head"] == pytest.approx(pts[-1]["head"])
    assert blob[-1]["discharge"] == pytest.approx(pts[-1]["discharge"] / 1000.0)     # L/s -> m3/s


def test_subcatchments_with_polygons_import_with_matching_totals(flows_world, tmp_path):
    a, gp = flows_world
    r, d, log = export_and_run(a, gp, tmp_path)
    rows = check_clean_run(r, d, log)
    subs = rows["hw_subcatchment"]
    assert subs and any("boundary_array" in s["values"] for s in subs)
    pop = sum(s["values"].get("population", {}).get("value", 0.0) for s in subs)
    assert pop == pytest.approx(r["loading"]["population"], rel=1e-6)
    assert "population: ICM" in log and "Totals over hw_subcatchment" in log
