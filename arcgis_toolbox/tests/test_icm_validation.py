"""Import ICM Validation: ICM validation CSV -> Issues layer (source 'icm'), resolved through the exchange tables."""
import importlib
import os
import sqlite3
import sys
from types import SimpleNamespace as NS

import pytest

from test_icm_exchange import _load_pyt, read_tsv
from test_icm_export import _pump_model
from wwnet_arcgis import icm_export, icm_validation as iv, tools_impl
from wwnet_arcgis.messages import Messages

HEADER = "type,code,object_type,object_id,field,message"


class Rec:
    def __init__(self):
        self.calls = []

    def info(self, t):
        self.calls.append(("info", t))

    def warn(self, t):
        self.calls.append(("warn", t))

    def error(self, t):
        self.calls.append(("error", t))

    def step(self, t):
        pass

    def start(self, t):
        pass

    def text(self, level=None):
        return "\n".join(t for lv, t in self.calls if level in (None, lv))


def write_csv(folder, lines, name="m_ICM_validation.csv", bom=True):
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8-sig" if bom else "utf-8", newline="") as fh:
        fh.write("\r\n".join([HEADER] + list(lines)) + "\r\n")
    return path


def export(a, gp, tmp_path, name="out"):
    r = tools_impl.export_icm(a, Messages(a), gp, str(tmp_path / name), icm_method="ICM Exchange script")
    return r["exchange"]["folder"], r


def run(a, gp, path, **kw):
    m = Rec()
    res = tools_impl.import_icm_validation(a, m, gp, path, **kw)
    return res, m


def sql(gp, q, *args):
    con = sqlite3.connect(gp)
    try:
        return con.execute(q, args).fetchall()
    finally:
        con.close()


def gpt(gp, table, key, kid, want=1):
    (blob,), = sql(gp, f"SELECT geom FROM {table} WHERE {key}=?", kid)
    return icm_export._gpkg_points(blob, want)


def mid(pts):
    return iv._mid_line(pts)


def icm_rows(gp):
    return sql(gp, "SELECT severity, code, object_type, object_id, message, geom IS NOT NULL FROM wwn_issues "
                   "WHERE source='icm' ORDER BY fid")


def one(issues, oid):
    return next(i for i in issues if i["object_id"] == oid)


# ------------------------------------------------------------------ the CSV

def test_read_csv_bom_crlf_and_quoting(tmp_path):
    p = write_csv(str(tmp_path), ['Error,1,Node,N01,ground_level,"Level, below ""floor"""',
                                  'warning,2,Node,N02,,plain'])
    rows = iv.read_validation_csv(p)
    assert rows[0] == {"type": "Error", "code": "1", "object_type": "Node", "object_id": "N01",
                       "field": "ground_level", "message": 'Level, below "floor"'}
    assert rows[1]["field"] == "" and len(rows) == 2
    plain = write_csv(str(tmp_path), ["Error,1,Node,N01,,x"], "b_ICM_validation.csv", bom=False)
    assert iv.read_validation_csv(plain)[0]["message"] == "x"


def test_read_csv_missing_columns_named(tmp_path):
    p = tmp_path / "x_ICM_validation.csv"
    p.write_text("type,code,message\r\nError,1,x\r\n", encoding="utf-8")
    with pytest.raises(ValueError, match="object_type, object_id, field"):
        iv.read_validation_csv(str(p))
    e = tmp_path / "e_ICM_validation.csv"
    e.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        iv.read_validation_csv(str(e))


def test_tool_error_for_bad_file(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    p = tmp_path / "x_ICM_validation.csv"
    p.write_text("type,code\r\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="object_type, object_id, field, message"):
        tools_impl.import_icm_validation(a, Rec(), demo_gpkg, str(p))
    with pytest.raises(RuntimeError, match="not found"):
        tools_impl.import_icm_validation(a, Rec(), demo_gpkg, str(tmp_path / "none.csv"))


def test_severity_mapping():
    assert [iv.severity(t) for t in ("Error", "ERROR", "Warning", "Information", "info", "", "Other")] \
        == ["error", "error", "warning", "info", "info", "info", "info"]


# ------------------------------------------------------------------ the demo model

def test_demo_resolution(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    folder, r = export(a, demo_gpkg, tmp_path)
    cond = next(c for c in r["conduits"] if c["wwn_conduit_id"] == "P02")
    link = f"{cond['us_node_id']}.{cond['link_suffix']}"
    sub = read_tsv(os.path.join(folder, "hw_subcatchment.tsv"))
    sub_id, sub_node = sub[1][0][0], sub[1][0][1]
    csv_path = write_csv(folder, [
        'Error,1001,Node,N01,ground_level,"Ground, level ""low"""',
        f"Warning,2002,Conduit,{link},conduit_width,Too narrow",
        f"Information,3003,Subcatchment,{sub_id},,Sub-catchment info",
        "Error,4004,Node,NOPE,,Unknown id",
        "Error,5005,Gizmo,N02,,Type not known but a node id",
    ])
    rows = iv.read_validation_csv(csv_path)
    issues, unresolved = iv.resolve(rows, demo_gpkg, folder)
    assert len(issues) == 5 and [u["object_id"] for u in unresolved] == ["NOPE"]
    n = one(issues, "N01")
    assert (n["x"], n["y"]) == gpt(demo_gpkg, "wwn_nodes", "node_id", "N01")[0]
    assert n["severity"] == "error" and n["code"] == "1001"
    assert n["message"] == 'Ground, level "low" (field ground_level)'
    c = one(issues, link)
    assert (c["x"], c["y"]) == pytest.approx(mid(gpt(demo_gpkg, "wwn_conduits", "conduit_id", "P02", 2)))
    assert c["severity"] == "warning" and c["message"] == "Too narrow (field conduit_width) [WWNet P02]"
    s = one(issues, sub_id)
    assert (s["x"], s["y"]) == gpt(demo_gpkg, "wwn_nodes", "node_id", sub_node)[0] and s["severity"] == "info"
    g = one(issues, "N02")
    assert (g["x"], g["y"]) == gpt(demo_gpkg, "wwn_nodes", "node_id", "N02")[0]
    u = one(issues, "NOPE")
    assert u["x"] is None and u["y"] is None


def test_points_are_from_the_geopackage_not_the_tsv(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    h, cells = read_tsv(os.path.join(folder, "hw_node.tsv"))
    for row in cells:                      # as if exported in GDA94: x / y no longer the GeoPackage's
        row[h.index("x:n")] = "1.0"
        row[h.index("y:n")] = "2.0"
    with open(os.path.join(folder, "hw_node.tsv"), "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join("\t".join(r) for r in [h] + cells) + "\n")
    p = write_csv(folder, ["Error,1,Node,N01,,x"])
    issues, _ = iv.resolve(iv.read_validation_csv(p), demo_gpkg, folder)
    assert (issues[0]["x"], issues[0]["y"]) == gpt(demo_gpkg, "wwn_nodes", "node_id", "N01")[0]


def test_missing_link_tables_warn_and_unresolved(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    folder, r = export(a, demo_gpkg, tmp_path)
    cond = r["conduits"][0]
    link = f"{cond['us_node_id']}.{cond['link_suffix']}"
    os.remove(os.path.join(folder, "hw_conduit.tsv"))
    p = write_csv(folder, [f"Error,1,Conduit,{link},,x"])
    res, m = run(a, demo_gpkg, p, preview=True)
    assert len(res["unresolved"]) == 1
    assert "hw_conduit.tsv not found" in m.text("warn") and "1 unresolved" in m.text("info")
    assert f"Conduit {link}" in m.text("warn")


# ------------------------------------------------------------------ pump model

def test_rising_main_pump_and_delivery_node(fake_arcpy, demo_gpkg, tmp_path):
    _pump_model(demo_gpkg)
    a = fake_arcpy([])
    folder, r = export(a, demo_gpkg, tmp_path)
    rm = next(c for c in r["conduits"] if c["wwn_conduit_id"] == "RM1")
    pump = next(p for p in r["pumps"] if p["wwn_pump_id"] == "PS1_P1")
    rm_id, pump_id = f"{rm['us_node_id']}.{rm['link_suffix']}", f"{pump['us_node_id']}.{pump['link_suffix']}"
    grav = next(c for c in r["conduits"] if c["wwn_conduit_id"] == "PSG1")
    grav_id = f"{grav['us_node_id']}.{grav['link_suffix']}"
    p = write_csv(folder, [f"Error,10,Conduit,{rm_id},,RM msg", f"Warning,11,Pump,{pump_id},,Pump msg",
                           "Error,12,Node,PS1_DEL,,Delivery msg", f"Error,13,Conduit,{grav_id},,Gravity msg"])
    issues, unresolved = iv.resolve(iv.read_validation_csv(p), demo_gpkg, folder)
    assert not unresolved
    rm_line = gpt(demo_gpkg, "wwn_rising_mains", "rm_id", "RM1", 2)
    if rm_line:
        assert (one(issues, rm_id)["x"], one(issues, rm_id)["y"]) == pytest.approx(mid(rm_line))
    assert one(issues, rm_id)["message"].endswith("[WWNet RM1]")
    ww = gpt(demo_gpkg, "wwn_nodes", "node_id", "WW")[0]
    d = one(issues, pump_id)
    assert (d["x"], d["y"]) == pytest.approx(ww) and d["message"].endswith("[WWNet PS1_P1]")
    dn = one(issues, "PS1_DEL")
    assert (dn["x"], dn["y"]) == pytest.approx(ww)
    assert one(issues, grav_id)["message"].endswith("[WWNet PSG1]")


def test_rising_main_without_line_uses_end_nodes(fake_arcpy, demo_gpkg, tmp_path):
    _pump_model(demo_gpkg)
    con = sqlite3.connect(demo_gpkg)
    con.execute("UPDATE wwn_rising_mains SET geom=NULL")
    con.commit()
    con.close()
    a = fake_arcpy([])
    folder, r = export(a, demo_gpkg, tmp_path)
    rm = next(c for c in r["conduits"] if c["wwn_conduit_id"] == "RM1")
    rm_id = f"{rm['us_node_id']}.{rm['link_suffix']}"
    p = write_csv(folder, [f"Error,10,Conduit,{rm_id},,RM msg"])
    issues, unresolved = iv.resolve(iv.read_validation_csv(p), demo_gpkg, folder)
    ww, dd = gpt(demo_gpkg, "wwn_nodes", "node_id", "WW")[0], gpt(demo_gpkg, "wwn_nodes", "node_id", "D")[0]
    assert not unresolved
    assert (issues[0]["x"], issues[0]["y"]) == pytest.approx(((ww[0] + dd[0]) / 2, (ww[1] + dd[1]) / 2))


# ------------------------------------------------------------------ store / tool

def test_store_replaces_only_icm_rows_and_rerun_replaces(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    con = sqlite3.connect(demo_gpkg)
    con.execute("INSERT INTO wwn_issues (run_at, severity, code, object_type, object_id, message, source) "
                "VALUES ('t','warning','X','node','N01','other','demand')")
    con.commit()
    con.close()
    p1 = write_csv(folder, ["Error,1,Node,N01,,a", "Warning,2,Node,N02,,b", "Error,3,Node,NOPE,,c"])
    res, m = run(a, demo_gpkg, p1)
    assert res["stored"] == 3
    rows = icm_rows(demo_gpkg)
    assert [r[0] for r in rows] == ["error", "warning", "error"] and [r[5] for r in rows] == [1, 1, 0]
    assert sql(demo_gpkg, "SELECT count(*) FROM wwn_issues WHERE source='demand'") == [(1,)]
    p2 = write_csv(folder, ["Information,9,Node,N03,,only"])
    run(a, demo_gpkg, p2)
    assert [r[1] for r in icm_rows(demo_gpkg)] == ["9"]
    assert sql(demo_gpkg, "SELECT count(*) FROM wwn_issues WHERE source='demand'") == [(1,)]
    text = m.text()
    assert "3 ICM validation message(s): 2 error(s), 1 warning(s), 0 information; 2 placed on the map; " \
           "1 unresolved" in text
    assert "ERROR: 1 Node N01: a" in text and "Not found in the model" in text and "Node NOPE" in text


def test_preview_writes_nothing(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    p = write_csv(folder, ["Error,1,Node,N01,,a"])
    res, m = run(a, demo_gpkg, p, preview=True)
    assert res["stored"] == 0 and len(res["issues"]) == 1 and icm_rows(demo_gpkg) == []
    assert "PREVIEW" in m.text("info")


def test_many_messages_limited_and_counted(fake_arcpy, demo_gpkg, tmp_path):
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    p = write_csv(folder, [f"Error,E{i % 2},Node,N01,,msg {i}" for i in range(40)])
    res, m = run(a, demo_gpkg, p, preview=True)
    assert len([t for lv, t in m.calls if lv == "warn" and t.startswith("ERROR: ")]) == 30
    assert "... 10 more error / warning message(s)" in m.text("info") and "E0 x 20, E1 x 20" in m.text("info")


def test_locked_geopackage_message(fake_arcpy, demo_gpkg, tmp_path, monkeypatch):
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    p = write_csv(folder, ["Error,1,Node,N01,,a"])

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(importlib.import_module("wwnet_arcgis.icm_validation"), "store", locked)
    res, m = run(a, demo_gpkg, p)
    assert res is None and "ERROR: The model GeoPackage is locked by ArcGIS Pro" in m.text("warn")


def test_show_layer_adds_issues_layer(fake_arcpy, demo_gpkg, tmp_path, monkeypatch):
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    p = write_csv(folder, ["Error,1,Node,N01,,a"])
    seen = []
    monkeypatch.setattr(tools_impl.maplayers, "ensure_layer", lambda arcpy, gp, table, msgs: seen.append(table))
    run(a, demo_gpkg, p, show_layer=False)
    assert seen == []
    run(a, demo_gpkg, p)
    assert seen == ["wwn_issues"]


def test_check_model_keeps_icm_rows(fake_arcpy, demo_gpkg, tmp_path):
    pytest.importorskip("wwnet_native")
    a = fake_arcpy([])
    folder, _ = export(a, demo_gpkg, tmp_path)
    run(a, demo_gpkg, write_csv(folder, ["Error,1,Node,N01,,a", "Warning,2,Node,N02,,b"]))
    before = icm_rows(demo_gpkg)
    tools_impl.check_model(a, Rec(), demo_gpkg, False)
    assert icm_rows(demo_gpkg) == before and len(before) == 2


# ------------------------------------------------------------------ toolbox wiring and Self Test

def test_pyt_tool_parameters_and_wiring(fake_arcpy, demo_gpkg, tmp_path):
    fake_arcpy([])
    mod = _load_pyt()
    tool = mod.ImportICMValidation()
    assert tool.label == "Import ICM Validation" and tool.category == "7 Export"
    labels = [t().label for t in mod.Toolbox().tools]
    assert labels.index("Import ICM Validation") == labels.index("Export To ICM") + 1
    params = tool.getParameterInfo()
    assert [p.name for p in params] == ["gpkg", "csv_path", "preview", "show_layer", "out_gpkg"]
    assert [p.displayName for p in params[:4]] == ["WWNet model", "ICM validation file (.csv)",
                                                   "Preview only (write nothing)",
                                                   "Show the Issues layer on the map"]
    assert params[1].parameterType == "Required" and list(params[1].filter.list) == ["csv"]
    assert params[2].value is False and params[3].value is True
    from wwnet_arcgis import tool_help
    assert set(tool_help.HELP["ImportICMValidation"]) >= {"gpkg", "csv_path", "preview", "show_layer"}
    src = open(mod.__file__ if hasattr(mod, "__file__") else os.path.join(os.path.dirname(__file__), "..", "WWNet.pyt"),
               encoding="utf-8").read()
    assert "ImportICMValidation" in src
    # dialog checks
    p = mod._Params(params)
    msgs = []
    p["csv_path"].setWarningMessage = lambda t: msgs.append(t)
    p["csv_path"].value = str(tmp_path / "other.csv")
    tool.check(p)
    assert msgs and "_ICM_validation.csv" in msgs[-1]
    p["csv_path"].value = str(tmp_path / "x_ICM_validation.csv")
    tool.check(p)
    assert "hw_node.tsv" in msgs[-1]
    (tmp_path / "hw_node.tsv").write_text("node_id:s\n", encoding="utf-8")
    n = len(msgs)
    tool.check(p)
    assert len(msgs) == n
    # run() passes the values through
    seen = {}
    mod.impl = NS(import_icm_validation=lambda *args: seen.update(args=args))
    p["gpkg"].value, p["preview"].value = demo_gpkg, True
    assert tool.run(p, "M") == demo_gpkg
    assert seen["args"][2:] == (demo_gpkg, str(tmp_path / "x_ICM_validation.csv"), True, True)


def test_selftest_step_passes(fake_arcpy, wwnet_exe, tmp_path):
    selftest = importlib.import_module("wwnet_arcgis.selftest")
    from conftest import TOOLBOX
    a = fake_arcpy([])
    res = selftest.run(a, Rec(), str(TOOLBOX), out_dir=str(tmp_path / "st"), exe=wwnet_exe)
    step = {s["name"]: s for s in res["steps"]}["ICM Exchange files (demo)"]
    assert step["status"] == "PASS", step
    names = [s["name"] for s in res["steps"]]
    assert names.index("ICM Exchange files (demo)") > names.index("export to ICM (pump station)")
    assert "resolved to model points" in open(res["report"], encoding="utf-8").read()
    assert "wwnet_arcgis" in sys.modules
