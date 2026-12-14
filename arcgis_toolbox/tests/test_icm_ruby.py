"""Tests of the ICM Exchange Ruby import library, run against a strict fake of the ICM API (tests/ruby/fake_icm.rb)."""
import csv
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TOOLBOX = Path(__file__).resolve().parents[1]
LIB = TOOLBOX / "icm_ruby" / "wwnet_icm_import.rb"
FAKE = TOOLBOX / "tests" / "ruby" / "fake_icm.rb"

RUBY = shutil.which("ruby")
pytestmark = pytest.mark.skipif(RUBY is None, reason="ruby not installed")

STEM = "Demo"


def tsv(header, rows):
    lines = ["\t".join(header)] + ["\t".join(r) for r in rows]
    return "\n".join(lines) + "\n"


def make_fixture(root, node_rows=None):
    data = root / f"{STEM}_ICM_exchange"
    data.mkdir()
    manifest = [
        ("format", "wwnet-icm-exchange 1"), ("stem", STEM), ("gpkg", "x.gpkg"), ("srid", "7850"),
        ("exported_at", "2026-12-02T14:30:00"), ("wwnet_version", "0"),
        ("tables", "hw_node,hw_head_discharge,hw_conduit,hw_pump,hw_subcatchment"),
        ("count_hw_node", "4"), ("count_hw_head_discharge", "2"), ("count_hw_conduit", "3"),
        ("count_hw_pump", "1"), ("count_hw_subcatchment", "2"),
        ("total_population", "150"), ("total_trade_flow_m3s", "0.001"),
        ("total_additional_foul_flow_m3s", "0.0005"), ("total_adwf_lps", "1.5"),
        ("multipart_boundaries", "0"), ("user_fields", ""),
    ]
    (data / "manifest.tsv").write_text(tsv(["key", "value"], [list(m) for m in manifest]), encoding="utf-8")
    nodes = node_rows or [
        ["N1", "Manhole", "Foul", "100.5", "200.25", "10.5", "", "Stored", "9.5", "", "", "A1", "note", "u1"],
        ["N2", "Manhole", "Foul", "110.5", "210.25", "10.0", "", "", "8.5", "", "", "", "", ""],
        ["N3", "Outfall", "Foul", "120.5", "220.25", "9.0", "", "", "7.5", "", "", "", "", ""],
        ["N4", "Manhole", "Foul", "130.5", "230.25", "9.0", "", "", "7.0", "", "", "", "", ""],
    ]
    (data / "hw_node.tsv").write_text(tsv(
        ["node_id:s", "node_type:s", "system_type:s", "x:n", "y:n", "ground_level:n", "flood_level:n",
         "flood_type:s", "chamber_floor:n", "chamber_area:n", "shaft_area:n", "asset_id:s", "notes:s",
         "user_text_1:s"], nodes), encoding="utf-8")
    (data / "hw_head_discharge.tsv").write_text(tsv(
        ["head_discharge_id:s", "head:n", "discharge:n"],
        [["PS1", "0", "0"], ["PS1", "5.5", "0.02"], ["PS1", "9", "0.03"], ["PS2", "0", "0"], ["PS2", "4", "0.01"]]),
        encoding="utf-8")
    (data / "hw_conduit.tsv").write_text(tsv(
        ["us_node_id:s", "link_suffix:s", "ds_node_id:s", "shape:s", "us_invert:n", "ds_invert:n", "conduit_length:n",
         "conduit_width:n", "point_array:a", "user_text_1:s"],
        [["N1", "1", "N2", "CIRC", "9.5", "8.5", "14.1", "225", "100.5 200.25 105 205 110.5 210.25", "C1"],
         ["N2", "1", "N3", "CIRC", "8.5", "7.5", "14.1", "225", "110.5 210.25 120.5 220.25", "C2"],
         ["N3", "1", "N9", "CIRC", "7.5", "7.0", "10", "225", "", "C3"]]), encoding="utf-8")
    (data / "hw_pump.tsv").write_text(tsv(
        ["us_node_id:s", "link_suffix:s", "ds_node_id:s", "link_type:s", "switch_on_level:n", "discharge:n",
         "head_discharge_id:s"],
        [["N2", "P", "N3", "ROTODYN", "7.9", "0.02", "PS1"]]), encoding="utf-8")
    (data / "hw_subcatchment.tsv").write_text(tsv(
        ["subcatchment_id:s", "node_id:s", "total_area:n", "population:n", "trade_flow:n", "additional_foul_flow:n",
         "boundary_array:a", "user_text_1:s"],
        [["S1", "N1", "0.5", "100", "0.001", "0.0005", "0 0 10 0 10 10 0 10", "lbl"],
         ["S2", "N2", "0.25", "50", "", "", "", ""]]), encoding="utf-8")
    shutil.copy(LIB, data / "wwnet_icm_import.rb")
    return data


def make_launcher(data, database="C:/db/test.icmm", group="WWNet", network="Demo net"):
    launcher = data / f"{STEM}_ICM_import.rb"
    launcher.write_text(
        f"WWNET_DATA = '{data.as_posix()}'\n"
        f"WWNET_DATABASE = '{database}'\n"
        f"WWNET_GROUP = '{group}'\n"
        f"WWNET_NETWORK = '{network}'\n"
        "load File.join(WWNET_DATA, 'wwnet_icm_import.rb')\n", encoding="utf-8")
    return launcher


def run_ruby(launcher, tmp_path, **env):
    dump = tmp_path / "dump.json"
    e = {k: v for k, v in os.environ.items() if not k.startswith("FAKE_ICM_")}
    e["FAKE_ICM_DUMP"] = str(dump)
    e.update({k: str(v) for k, v in env.items()})
    p = subprocess.run([RUBY, "-r", str(FAKE), str(launcher)], capture_output=True, text=True, env=e,
                       encoding="utf-8", timeout=120)
    data = json.loads(dump.read_text(encoding="utf-8")) if dump.exists() else None
    return p, data


@pytest.fixture
def fx(tmp_path):
    data = make_fixture(tmp_path)
    return tmp_path, data, make_launcher(data)


def log_text(data):
    return (data / f"{STEM}_ICM_import_log.txt").read_text(encoding="utf-8")


def val(row, field):
    return row["values"][field]["value"]


def test_ruby_syntax_ok():
    p = subprocess.run([RUBY, "-c", str(LIB)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "Syntax OK" in p.stdout


def test_exchange_run_rows_and_conversions(fx):
    tmp, data, launcher = fx
    p, d = run_ruby(launcher, tmp)
    assert p.returncode == 0, p.stdout + p.stderr
    assert [g["name"] for g in d["groups"]] == ["WWNet"]            # group created when missing
    assert len(d["networks"]) == 1
    net = d["networks"][0]
    assert net["name"] == "Demo net" and net["group"] == "WWNet"
    assert net["commits"] == [f"WWNet export {STEM}"]
    assert net["events"] == ["begin", "commit"]
    assert d["opened_path"] == "C:/db/test.icmm"
    rows = net["rows"]
    assert [len(rows[t]) for t in ("hw_node", "hw_head_discharge", "hw_conduit", "hw_pump", "hw_subcatchment")] \
        == [4, 2, 3, 1, 2]
    n1 = rows["hw_node"][0]
    assert val(n1, "node_id") == "N1" and n1["values"]["node_id"]["class"] == "String"
    assert val(n1, "x") == 100.5 and n1["values"]["x"]["class"] == "Float"
    assert val(n1, "ground_level") == 10.5
    assert "flood_level" not in n1["values"]                       # blank cells are not set
    assert "chamber_area" not in n1["values"]
    n2 = rows["hw_node"][1]
    assert "flood_type" not in n2["values"] and "asset_id" not in n2["values"]
    c1 = rows["hw_conduit"][0]
    assert val(c1, "point_array") == [100.5, 200.25, 105.0, 205.0, 110.5, 210.25]
    assert c1["values"]["point_array"]["class"] == "Array"
    assert val(c1, "conduit_width") == 225.0 and c1["values"]["conduit_width"]["class"] == "Float"
    assert "point_array" not in rows["hw_conduit"][2]["values"]
    s1, s2 = rows["hw_subcatchment"]
    assert val(s1, "boundary_array") == [0.0, 0.0, 10.0, 0.0, 10.0, 10.0, 0.0, 10.0]
    assert "boundary_array" not in s2["values"] and "trade_flow" not in s2["values"]
    assert val(rows["hw_pump"][0], "head_discharge_id") == "PS1"


def test_head_discharge_blobs(fx):
    tmp, data, launcher = fx
    p, d = run_ruby(launcher, tmp)
    hd = d["networks"][0]["rows"]["hw_head_discharge"]
    assert [val(r, "head_discharge_id") for r in hd] == ["PS1", "PS2"]
    assert hd[0]["blob"] == [{"head": 0.0, "discharge": 0.0}, {"head": 5.5, "discharge": 0.02},
                             {"head": 9.0, "discharge": 0.03}]
    assert hd[1]["blob"] == [{"head": 0.0, "discharge": 0.0}, {"head": 4.0, "discharge": 0.01}]


def test_network_name_taken_gets_suffix(fx):
    tmp, data, launcher = fx
    p, d = run_ruby(launcher, tmp, FAKE_ICM_EXISTING_NETWORK="Demo net", FAKE_ICM_EXISTING_GROUP="WWNet")
    assert p.returncode == 0, p.stdout
    assert d["groups"][0]["children"] == ["Demo net", "Demo net (2)"]
    assert [n["name"] for n in d["networks"]] == ["Demo net (2)"]
    assert "Demo net (2)" in log_text(data)


def test_validation_csv(fx):
    tmp, data, launcher = fx
    run_ruby(launcher, tmp)
    raw = (data / f"{STEM}_ICM_validation.csv").read_bytes().decode("utf-8")
    assert raw.startswith("type,code,object_type,object_id,field,message\r\n")
    assert '"odd, text with ""quotes"" and comma"' in raw
    rows = list(csv.reader(raw.splitlines(keepends=True) and raw.split("\r\n")[:-1]))
    assert rows[0] == ["type", "code", "object_type", "object_id", "field", "message"]
    body = rows[1:]
    assert ["error", "101", "Conduit", "N3.1", "ds_node_id", "node N9 does not exist"] in body
    assert ["warning", "202", "Node", "N4", "", "node has no links"] in body
    assert any(r[0] == "information" and r[5] == 'odd, text with "quotes" and comma' for r in body)
    log = log_text(data)
    assert "type error: 1" in log and "type warning: 1" in log and "code 101: 1" in log


def test_log_counts_and_totals(fx):
    tmp, data, launcher = fx
    p, d = run_ruby(launcher, tmp)
    log = log_text(data)
    assert log in p.stdout.replace("\r", "") or "hw_node: 4 written" in p.stdout
    assert "hw_node: 4 written, 0 refused" in log
    assert "hw_head_discharge: 2 written, 0 refused" in log
    assert "hw_conduit: 3 written" in log and "hw_pump: 1 written" in log and "hw_subcatchment: 2 written" in log
    assert re.search(r"population: ICM 150, manifest 150, relative difference 0", log)
    assert re.search(r"trade_flow: ICM 0\.001, manifest 0\.001", log)
    assert re.search(r"additional_foul_flow: ICM 0\.0005, manifest 0\.0005", log)
    assert "Elapsed:" in log and "Refused fields:" in log


def test_totals_difference_reported(tmp_path):
    data = make_fixture(tmp_path)
    m = data / "manifest.tsv"
    m.write_text(m.read_text(encoding="utf-8").replace("total_population\t150", "total_population\t300"),
                 encoding="utf-8")
    p, d = run_ruby(make_launcher(data), tmp_path)
    assert re.search(r"population: ICM 150, manifest 300, relative difference -0\.5", log_text(data))


def test_ui_mode(fx):
    tmp, data, launcher = fx
    p, d = run_ruby(launcher, tmp, FAKE_ICM_UI="1")
    assert p.returncode == 0, p.stdout + p.stderr
    assert d["ui"] is True
    assert d["networks"] == [] and d["groups"] == [] and d["opened_path"] is None
    rows = d["ui_network"]["rows"]
    assert len(rows["hw_node"]) == 4 and len(rows["hw_subcatchment"]) == 2
    assert d["ui_network"]["events"] == ["begin", "commit"]
    log = log_text(data)
    assert "UI mode" in log and "Committed" not in log
    assert (data / f"{STEM}_ICM_validation.csv").exists()          # the fake offers validate


def test_rejected_field_reported_once_rows_still_written(fx):
    tmp, data, launcher = fx
    p, d = run_ruby(launcher, tmp, FAKE_ICM_REJECT_FIELDS="hw_node.flood_type,hw_conduit.shape")
    assert p.returncode == 0
    rows = d["networks"][0]["rows"]
    assert len(rows["hw_node"]) == 4 and len(rows["hw_conduit"]) == 3
    assert all("flood_type" not in r["values"] for r in rows["hw_node"])
    assert "shape" not in rows["hw_conduit"][0]["values"]
    assert "ground_level" in rows["hw_node"][0]["values"]
    log = log_text(data)
    assert len(re.findall(r"Field refused by ICM: hw_node\.flood_type", log)) == 1
    assert len(re.findall(r"Field refused by ICM: hw_conduit\.shape", log)) == 1
    assert "rejected by the fake" in log
    assert re.search(r"^\s+hw_node\.flood_type:", log, re.M)       # also in the summary


def test_refused_row_counted(tmp_path):
    data = make_fixture(tmp_path)
    nodes = [["N1", "Manhole", "Foul", "1", "2", "3", "", "", "", "", "", "", "", ""],
             ["BAD", "Manhole", "Foul", "1", "2", "3", "", "", "", "", "", "", "", ""],
             ["N3", "Manhole", "Foul", "1", "2", "3", "", "", "", "", "", "", "", ""]]
    make_fixture_nodes = data / "hw_node.tsv"
    make_fixture_nodes.write_text(tsv(
        ["node_id:s", "node_type:s", "system_type:s", "x:n", "y:n", "ground_level:n", "flood_level:n",
         "flood_type:s", "chamber_floor:n", "chamber_area:n", "shaft_area:n", "asset_id:s", "notes:s",
         "user_text_1:s"], nodes), encoding="utf-8")
    p, d = run_ruby(make_launcher(data), tmp_path)
    assert p.returncode == 0
    ids = [val(r, "node_id") for r in d["networks"][0]["rows"]["hw_node"]]
    assert ids == ["N1", "N3"]
    log = log_text(data)
    assert "hw_node: 2 written, 1 refused" in log
    assert re.search(r"hw_node BAD: .*BAD id", log)
    assert d["networks"][0]["events"] == ["begin", "commit"]


def test_blank_database_message_nothing_written(tmp_path):
    data = make_fixture(tmp_path)
    p, d = run_ruby(make_launcher(data, database=""), tmp_path)
    assert p.returncode != 0
    assert "WWNET_DATABASE is blank" in p.stdout
    assert "Traceback" not in p.stderr and "from " not in p.stderr
    assert d["networks"] == [] and d["groups"] == [] and d["opened_path"] is None


def test_missing_manifest_message(tmp_path):
    data = make_fixture(tmp_path)
    (data / "manifest.tsv").unlink()
    p, d = run_ruby(make_launcher(data), tmp_path)
    assert p.returncode != 0
    assert "manifest.tsv not found" in p.stdout
    assert p.stderr.strip() == ""


def test_missing_data_folder_message(tmp_path):
    data = make_fixture(tmp_path)
    launcher = make_launcher(data)
    shutil.copy(LIB, tmp_path / "lib.rb")
    launcher.write_text(
        f"WWNET_DATA = '{(tmp_path / 'nope').as_posix()}'\nWWNET_DATABASE = 'x'\n"
        f"load '{(tmp_path / 'lib.rb').as_posix()}'\n", encoding="utf-8")
    p, d = run_ruby(launcher, tmp_path)
    assert p.returncode != 0
    assert "folder not found" in p.stdout and p.stderr.strip() == ""


def test_crlf_and_bom_tables_tolerated(tmp_path):
    data = make_fixture(tmp_path)
    f = data / "hw_node.tsv"
    f.write_bytes(b"\xef\xbb\xbf" + f.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
    p, d = run_ruby(make_launcher(data), tmp_path)
    rows = d["networks"][0]["rows"]["hw_node"]
    assert len(rows) == 4 and val(rows[0], "node_id") == "N1" and val(rows[0], "user_text_1") == "u1"


FORBIDDEN = [
    (r"\bfilter_map\b", "filter_map"), (r"\.then\b", "then"), (r"\byield_self\b", "yield_self"),
    (r"\.slice\(", "Hash#slice"), (r"\.except\(", "Hash#except"), (r"\bdelete_prefix\b", "delete_prefix"),
    (r"\bdelete_suffix\b", "delete_suffix"), (r"\b_1\b", "numbered params"), (r"\bit\.", "it"),
    (r"\bin\s*\{", "pattern matching"), (r"\bcase\b.*\bin\b\s*\[", "pattern matching"),
    (r"def\s+\w+(\(.*\))?\s*=", "endless method"), (r"\.intersection\b", "intersection"),
    (r"\.union\b", "union"), (r"\.tally\b", "tally"), (r"\(\s*\.\.\.\s*\)", "arg forwarding"),
    (r"\bsystem\s*[\(\s]['\"]", "system"), (r"\bsystem\(", "system"), (r"`", "backticks"), (r"%x", "%x"),
    (r"\bIO\.popen\b", "IO.popen"), (r"\bOpen3\b", "Open3"), (r"\bspawn\b", "spawn"),
    (r"(^|[^\w.])exec\b", "exec"), (r"^\s*require\b", "require"), (r"\brequire_relative\b", "require_relative"),
    (r"\bKernel\.(system|exec|spawn)", "Kernel shell"),
]


def code_lines():
    out = []
    for i, line in enumerate(LIB.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        out.append((i, re.sub(r"'[^']*'|\"[^\"]*\"", "''", line)))
    return out


@pytest.mark.parametrize("pattern,name", FORBIDDEN)
def test_no_forbidden_construct(pattern, name):
    hits = [(i, l) for i, l in code_lines() if re.search(pattern, l)]
    assert not hits, f"forbidden {name}: {hits}"


def test_no_rescue_directly_in_do_block():
    """`do ... rescue ... end` without begin is Ruby 2.5+: a rescue must not sit at the do-block's own depth."""
    lines = LIB.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if re.search(r"\bdo(\s*\|[^|]*\|)?\s*$", line):
            indent = len(line) - len(line.lstrip())
            for j in range(i + 1, len(lines)):
                s = lines[j]
                if s.strip() and len(s) - len(s.lstrip()) <= indent:
                    if re.match(r"\s*(rescue|ensure)\b", s) and len(s) - len(s.lstrip()) == indent:
                        pytest.fail(f"rescue directly in do-block at line {j + 1}")
                    break
