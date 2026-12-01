"""Parameter hover help: HELP covers every parameter of every tool, and the .pyt.xml metadata is well formed."""
import importlib.machinery
import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import package
from wwnet_arcgis import tool_help

TOOLBOX = Path(__file__).resolve().parents[1]
PYT = TOOLBOX / "WWNet.pyt"
REMOVED = {"ps_use_selected"}      # removed in the parallel change (merged into use_selected): no help written


def load_pyt():
    loader = importlib.machinery.SourceFileLoader("wwnet_pyt_help", str(PYT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("wwnet_pyt_help", loader))
    loader.exec_module(mod)
    return mod


@pytest.fixture
def pyt(fake_arcpy):
    fake_arcpy([])
    return load_pyt()


def _needs_help(p) -> bool:
    if p.name in REMOVED:
        return False
    if p.direction == "Input":
        return True
    # real outputs the user picks (out_gpkg of New Model / Import Sewer Data, export_inp, out_csv ...); not the
    # optional derived model output or Pipe Capacity's full-bore result
    return not (p.parameterType == "Optional" and p.name in ("out_gpkg", "full_flow"))


def test_every_parameter_has_help(pyt):
    tools = [cls() for cls in pyt.Toolbox().tools]
    assert len(tools) == 24
    for tool in tools:
        cls = type(tool).__name__
        params = tool.getParameterInfo()
        names = {p.name for p in params}
        help_ = tool_help.HELP.get(cls, {})
        for p in params:
            if _needs_help(p):
                assert (help_.get(p.name) or "").strip(), f"{cls}.{p.name} has no help"
        extra = set(help_) - names
        assert not extra, f"{cls}: help for unknown parameters {sorted(extra)}"
        assert not set(help_) & REMOVED
    assert set(tool_help.HELP) <= {type(t).__name__ for t in tools}


def test_metadata_xml_parses():
    files = tool_help.metadata_files(PYT)
    assert files
    for fname, data in files.items():
        assert data.startswith(b"<?xml")
        root = ET.fromstring(data)
        cls = fname[len("WWNet."):-len(".pyt.xml")]
        tool = root.find("tool")
        assert tool.get("name") == cls
        params = tool.findall("parameters/param")
        assert [p.get("name") for p in params] == list(tool_help.HELP[cls])
        for p in params:
            ref = p.find("dialogReference")
            assert ref is not None and "<SPAN>" in ref.text and ref.text.strip()
        assert tool.find("summary").text
        assert root.find("dataIdInfo/idCitation/resTitle").text == tool.get("displayname")


def test_html_escaping_and_paragraphs():
    xml = tool_help.metadata_xml({"name": "T", "label": "A & B", "description": "x < y"},
                                 {"p": "one <b>&\n\ntwo"})
    root = ET.fromstring(xml)
    ref = root.find("tool/parameters/param/dialogReference").text
    assert ref == '<DIV STYLE="text-align:Left;"><P><SPAN>one &lt;b&gt;&amp;</SPAN></P><P><SPAN>two</SPAN></P></DIV>'
    assert root.find("dataIdInfo/idPurp").text == "x < y"


def test_python_only_bundle_has_metadata():
    files = package.collect(python_only=True)
    assert "WWNet.ImportSewerData.pyt.xml" in files
    assert set(tool_help.metadata_files(PYT)) <= set(files)


def test_tool_classes_match_loaded_module(pyt):
    found = {t["name"]: t for t in tool_help.tool_classes(PYT)}
    classes = list(pyt.Toolbox().tools)
    assert len(found) == len(classes) == 24
    for cls in classes:
        assert found[cls.__name__]["label"] == cls.label
        assert found[cls.__name__]["description"] == cls.description
