# -*- coding: utf-8 -*-
"""WWNet ArcGIS Pro Python toolbox (Pro 3.3+). Thin wrappers: logic is in wwnet_arcgis/."""
import os
import sys

import arcpy

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from wwnet_arcgis import vendor as _vendor  # noqa: E402
_vendor.activate(_HERE)  # no-install bundle: <toolbox>/vendor (wwnet_native) first on sys.path

from wwnet_arcgis import updater as _updater  # noqa: E402
from wwnet_arcgis import tools_impl as impl  # noqa: E402
from wwnet_arcgis import pumpdata as _pumpdata  # noqa: E402  (stdlib only; used by getParameterInfo / updateParameters)

MULTILINE = "{E5456E51-0C41-4797-9EE4-5269820C6F0E}"

# Toolsets. Pro lists toolsets and tools alphabetically, so the numbers give the workflow order; a backslash
# makes a toolset inside a toolset.
CAT_MODEL = "1 Model"
CAT_IMPORT = "2 Import"
CAT_IMPORT_STEPS = "2 Import\\Single steps"
CAT_EDIT = "3 Edit"
CAT_LOADS = "4 Loads"
CAT_ANALYSIS = "5 Analysis"
CAT_RESULTS = "6 Results"
CAT_EXPORT = "7 Export"
CAT_CALC = "Calculators"
CAT_SETUP = "Setup"

# Parameter categories (collapsed groups in the tool dialog)
PC_SEWER_OPTIONS = "Sewer options"
PC_PRESSURE_OPTIONS = "Pressure options"
PC_REGISTER = "Pump station register"
PC_SEWER_FIELDS = "Sewer field mapping"
PC_PRESSURE_FIELDS = "Pressure field mapping"
PC_OPTIONS = "Options"

ADD_NEW = "Add model layers to map"               # tools that create a model
ADD_REFRESH = "Add / refresh model layers on map"  # tools that change a model already in the map


def _impl():
    """Fresh ``wwnet_arcgis.tools_impl`` for this tool run (drops cached WWNet modules first), so files
    updated by *Update WWNet* take effect without restarting ArcGIS Pro."""
    return _updater.fresh_impl()


def _text(p):
    return p.valueAsText if p.value is not None else None


def _p(name, label, datatype, direction="Input", required=True, multi=False, default=None,
       values=None, filetype=None, category=None):
    p = arcpy.Parameter(displayName=label, name=name, datatype=datatype,
                        parameterType="Required" if required else "Optional",
                        direction=direction, multiValue=multi)
    if default is not None:
        p.value = default
    if values is not None:
        p.filter.type = "ValueList"
        p.filter.list = list(values)
    if filetype:
        p.filter.list = list(filetype)
    if category:
        p.category = category
    return p


def _model_param(label="WWNet model"):
    """The model: browse to a .gpkg, or leave the model shown in the active map (filled in on open)."""
    return _p("gpkg", label, "DEFile", filetype=["gpkg"])


def _model_out():
    """Derived output = the model, so tools chain in ModelBuilder (Import > Check > Design > Simulate)."""
    return _p("out_gpkg", "Model (output)", "DEFile", "Output", required=False)


class _Params(object):
    """Parameters by name."""

    def __init__(self, parameters):
        self.by = {p.name: p for p in parameters}

    def __getitem__(self, name):
        return self.by[name]

    def __contains__(self, name):
        return name in self.by

    def text(self, name, default=None):
        p = self.by.get(name)
        return p.valueAsText if p is not None and p.value is not None else default

    def val(self, name, default=None):
        p = self.by.get(name)
        return p.value if p is not None and p.value is not None else default

    def flag(self, name, default=False):
        return bool(self.val(name, default))

    def num(self, name, default=None):
        v = self.val(name, default)
        return None if v is None else float(v)

    def fresh(self, name):
        """True when the parameter has a value the user has not validated yet (just changed)."""
        p = self.by.get(name)
        return p is not None and p.value is not None and not p.hasBeenValidated


def _map_layer(param):
    """The map layer of a layer parameter (its value, or the active map's layer of that name); None if unknown."""
    v = param.value
    if v is None:
        return None
    if hasattr(v, "dataSource"):
        return v
    try:
        from wwnet_arcgis import maplayers
        lyr = maplayers.find_layer(arcpy, param.valueAsText)
    except Exception:  # noqa: BLE001 - no active map (script / ModelBuilder)
        return None
    return lyr if lyr is not None and hasattr(lyr, "getSelectionSet") else None


def _source(param):
    """Layer object when the value is (or names) a map layer, so its selection and definition query apply; else
    its text (a path); None if empty."""
    if param.value is None:
        return None
    lyr = _map_layer(param)
    return lyr if lyr is not None else param.valueAsText


def _selection_count(param):
    """Features selected in a layer parameter's map layer; None when unknown (a path, not in the map)."""
    lyr = _map_layer(param)
    if lyr is None or not hasattr(lyr, "getSelectionSet"):
        return None
    sel = lyr.getSelectionSet()
    return len(sel) if sel else 0


def _check_sewer_selection(p, layer="sewer_layer", flag="use_selected"):
    """Dialog warning on the selection switch when the gravity sewer read would not be what the user expects:
    nothing selected (the whole layer is read) or a selection that the unticked switch ignores."""
    if p.val(layer) is None:
        return
    n = _selection_count(p[layer])
    if n is None:
        return
    if p.flag(flag, True) and n == 0:
        p[flag].setWarningMessage("Nothing is selected in the gravity sewer layer: the WHOLE layer will be imported. "
                                  "Select the sewers of the area first (the chambers and connection points around "
                                  "them are found automatically).")
    elif not p.flag(flag, True) and n > 0:
        p[flag].setWarningMessage(f"{n:,} gravity sewer(s) are selected but this is unticked: the selection is "
                                  "ignored and the whole layer will be imported.")


class _Tool(object):
    """Base: label / description / category from class attributes; the vendor folder is re-activated
    before every run (Pro restores sys.path); the model parameter defaults to the model in the map."""
    label = ""
    description = ""
    category = ""

    def __init__(self):
        self.label, self.description, self.category = type(self).label, type(self).description, type(self).category
        self.canRunInBackground = False

    def getParameterInfo(self):
        return []

    def isLicensed(self):
        return True

    def updateParameters(self, parameters):
        p = _Params(parameters)
        if "gpkg" in p and p["gpkg"].direction == "Input" and p["gpkg"].value is None \
                and not getattr(p["gpkg"], "altered", False):
            try:
                from wwnet_arcgis import maplayers
                found = maplayers.default_model(arcpy)
                if found:
                    p["gpkg"].value = found
            except Exception:  # noqa: BLE001 - validation must never fail
                pass
        try:
            self.update(p)
        except Exception:  # noqa: BLE001
            pass

    def update(self, p):
        pass

    def updateMessages(self, parameters):
        try:
            self.check(_Params(parameters))
        except Exception:  # noqa: BLE001 - validation must never fail
            pass

    def check(self, p):
        """Dialog messages (setWarningMessage / setErrorMessage) after Pro's own validation."""

    def execute(self, parameters, messages):
        _vendor.activate(_HERE)  # Pro restores sys.path before each tool run
        global impl
        impl = _impl()           # fresh modules: files changed by Update WWNet apply without a restart
        p = _Params(parameters)
        out = self.run(p, impl.Messages(arcpy))
        if "out_gpkg" in p and out:
            p["out_gpkg"].value = out

    def run(self, p, msgs):
        raise NotImplementedError


def _runs_list(p, *names):
    """Fill run value lists ('label (run_id)', newest first) when the model changes."""
    from wwnet_arcgis import gpkg
    if not p.val("gpkg") or not (p.fresh("gpkg") or any(not p[n].filter.list for n in names)):
        return []
    titles = gpkg.run_titles(p.text("gpkg"))
    for n in names:
        p[n].filter.list = titles
    return titles


# ---------------------------------------------------------------------- Model

class NewModel(_Tool):
    label = "New Model"
    description = "Create an empty WWNet GeoPackage (EPSG:7850) and add it to the map."
    category = CAT_MODEL

    def getParameterInfo(self):
        return [_p("out_gpkg", "Output GeoPackage", "DEFile", "Output", filetype=["gpkg"]),
                _p("add_to_map", ADD_NEW, "GPBoolean", required=False, default=True),
                _p("overwrite", "Overwrite if it exists", "GPBoolean", required=False, default=False)]

    def run(self, p, msgs):
        return impl.new_model(arcpy, msgs, p.text("out_gpkg"), p.flag("add_to_map", True), p.flag("overwrite"))


class AddModelToMap(_Tool):
    label = "Add Model To Map"
    description = ("Add the layers of a WWNet GeoPackage to the active map (WWNet group): model layers, and the "
                   "Design / Simulation results and Issues layers once they hold data. Upgrades older models.")
    category = CAT_MODEL

    def getParameterInfo(self):
        return [_p("gpkg", "WWNet model", "DEFile", filetype=["gpkg"]),
                _p("symbolize", "Apply symbology", "GPBoolean", required=False, default=True)]

    def updateParameters(self, parameters):   # no map default: the point is adding a model that is not there
        return

    def run(self, p, msgs):
        impl.add_model_to_map(arcpy, msgs, p.text("gpkg"), p.flag("symbolize", True))


class ModelSettings(_Tool):
    label = "Model Settings"
    description = ("Show and change the model's loading settings: ADWF per connection (L/day), peaking factor "
                   "(GSDF = ADWF x factor) and the default diurnal profile. Lists the profiles in the model.")
    category = CAT_LOADS

    def getParameterInfo(self):
        return [_model_param(),
                _p("adwf_per_connection_lpd", "ADWF per connection (L/day)", "GPDouble", required=False),
                _p("peaking_factor", "Peaking factor (GSDF = ADWF x factor)", "GPDouble", required=False),
                _p("default_profile", "Default diurnal profile", "GPString", required=False,
                   values=[impl.NONE_PROFILE]),
                _model_out()]

    def update(self, p):
        if not p.val("gpkg") or not p.fresh("gpkg"):
            return
        from wwnet_arcgis import gpkg
        path = p.text("gpkg")
        m = gpkg.meta(path)
        p["default_profile"].filter.list = [impl.NONE_PROFILE] + gpkg.profile_ids(path)
        for name, key in (("adwf_per_connection_lpd", "adwf_per_connection_lpd"),
                          ("peaking_factor", "peaking_factor")):
            if not getattr(p[name], "altered", False):
                try:
                    p[name].value = float(m.get(key))
                except (TypeError, ValueError):
                    pass
        if not getattr(p["default_profile"], "altered", False):
            p["default_profile"].value = m.get("default_profile") or impl.NONE_PROFILE

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.model_settings(msgs, path, p.num("adwf_per_connection_lpd"), p.num("peaking_factor"),
                            p.text("default_profile"))
        return path


# ---------------------------------------------------------------------- Import / edit / loads

class ImportSewerData(_Tool):
    label = "Import Sewer Data"
    description = ("Convert Water Corporation (WA) gravity sewer GIS layers (access chambers, connection points, "
                   "gravity sewers) into a new WWNet GeoPackage (EPSG:7850) with connection point loads, check it "
                   "and add it to the map. Import warnings and check issues go to the model's Issues layer.")
    category = CAT_IMPORT_STEPS
    _LAYER_NAME = {"ac": "ac_layer", "cp": "cp_layer", "sewer": "sewer_layer"}

    def getParameterInfo(self):
        from wwnet_arcgis import sewer_import as si
        sw = _p("sewer_layer", "Gravity sewers", "GPFeatureLayer")
        sw.filter.list = ["Polyline"]
        ac = _p("ac_layer", "Sewer access chambers", "GPFeatureLayer")
        ac.filter.list = ["Point"]
        cp = _p("cp_layer", "Sewer connection points (optional)", "GPFeatureLayer", required=False)
        cp.filter.list = ["Point"]
        params = [sw, ac, cp,
                  _p("use_selected", "Use selected features only", "GPBoolean", required=False, default=True),
                  _p("out_gpkg", "Output GeoPackage", "DEFile", "Output", filetype=["gpkg"]),
                  _p("add_to_map", ADD_NEW, "GPBoolean", required=False, default=True),
                  _p("load_cps", "Create loads from connection points", "GPBoolean", required=False, default=True,
                     category=PC_SEWER_OPTIONS),
                  _p("cp_radius", "Connection point search distance (m)", "GPDouble", required=False, default=10.0,
                     category=PC_SEWER_OPTIONS),
                  _p("snap", "Snap tolerance (m)", "GPDouble", required=False, default=0.5, category=PC_SEWER_OPTIONS),
                  _p("grade_source", "Grade source", "GPString", required=False, default="levels",
                     values=["levels", "field"], category=PC_SEWER_OPTIONS),
                  _p("tee_join", "Tee join distance (m)", "GPDouble", required=False, default=0.5,
                     category=PC_SEWER_OPTIONS),
                  _p("import_is", "Import IS (inspection shaft) sewers", "GPBoolean", required=False, default=False,
                     category=PC_SEWER_OPTIONS)]
        for role, layer_key, label, required in si.FIELD_ROLES:
            f = _p("f_" + role, label, "Field", required=required, category=PC_SEWER_FIELDS)
            f.parameterDependencies = [self._LAYER_NAME[layer_key]]  # Pro requires parameter NAMES
            params.append(f)
        return params

    def update(self, p):
        _sewer_field_defaults(p)
        _enable_cp_options(p)

    def check(self, p):
        _check_sewer_selection(p)

    def run(self, p, msgs):
        from wwnet_arcgis import sewer_import as si
        fields = {role: (p.text("f_" + role) or "") for role, _k, _l, _q in si.FIELD_ROLES}
        impl.import_sewer_data(arcpy, msgs, _source(p["ac_layer"]), _source(p["cp_layer"]),
                               _source(p["sewer_layer"]), p.text("out_gpkg"), fields, p.num("snap", 0.5),
                               p.text("grade_source", "levels"), p.flag("use_selected", True),
                               p.flag("add_to_map", True),
                               load_connection_points=p.flag("load_cps", True), cp_load_search_m=p.num("cp_radius"),
                               tee_tolerance=p.num("tee_join"), import_is_sewers=p.flag("import_is"))


def _sewer_field_defaults(p):
    """Fill the sewer field mapping (f_<role>) from a just-chosen source layer's field names."""
    from wwnet_arcgis import sewer_import as si
    for layer_key, pname in ImportSewerData._LAYER_NAME.items():
        if not p.fresh(pname):
            continue
        try:
            found = impl.sewer_field_defaults(arcpy, _source(p[pname]))
        except Exception:  # noqa: BLE001
            continue
        for role, k, _l, _q in si.FIELD_ROLES:
            if k == layer_key:
                p["f_" + role].value = found.get(role) or None


def _pressure_field_defaults(p, prefix):
    """Fill the pressure field mapping (<prefix><role>) from a just-chosen pump station / main layer."""
    from wwnet_arcgis import pressure_import as pi
    for layer_key, pname in ImportPressureData._LAYER_NAME.items():
        if not p.fresh(pname):
            continue
        try:
            found = impl.pressure_field_defaults(arcpy, _source(p[pname]), layer_key)
        except Exception:  # noqa: BLE001
            continue
        for role, k, _l, _q in pi.FIELD_ROLES:
            if k == layer_key:
                p[prefix + role].value = found.get(role) or None


def _enable_cp_options(p):
    """Connection point load options only apply with a connection point layer (the radius only with loads on)."""
    has_cp = p.val("cp_layer") is not None
    p["load_cps"].enabled = has_cp
    p["cp_radius"].enabled = has_cp and p.flag("load_cps", True)


class ImportNetworkData(_Tool):
    label = "Import Network Data"
    description = ("Import everything in one run: Water Corporation (WA) gravity sewers (Import Sewer Data), then "
                   "optionally the pump stations and pressure mains (Import Pressure Data), then join dangling "
                   "sewer ends within the distance (Join Dangling Sewer Ends), then optionally the pump station "
                   "register workbook (Import Pump Station Data). The model is added to the map once at the end. "
                   "Pressure data is imported before the join so the inlet sewer's dead end at each pump station "
                   "becomes its wet well first. Each step can still be re-run on its own with its own tool.")
    category = CAT_IMPORT
    _PRESSURE_OPTIONS = ("ps_search", "ps_snap", "ps_discharge", "ps_wet_well", "ps_include_n")

    def getParameterInfo(self):
        sew = {p.name: p for p in ImportSewerData().getParameterInfo()}
        pres = {p.name: p for p in ImportPressureData().getParameterInfo()}
        sew["out_gpkg"].name = "model_gpkg"
        sew["model_gpkg"] = sew.pop("out_gpkg")
        sew["model_gpkg"].displayName = "Output GeoPackage (the model)"
        for old, new in (("search", "ps_search"), ("snap", "ps_snap"), ("discharge", "ps_discharge"),
                         ("wet_well", "ps_wet_well"), ("include_n", "ps_include_n")):
            pres[old].name = new
            pres[new] = pres.pop(old)
        for n in ("ps_layer", "main_layer"):
            pres[n].parameterType = "Optional"
            pres[n].displayName += " (optional)"
        pf = []
        for name, p in list(pres.items()):
            if name.startswith("f_"):
                p.name = "p" + name                       # pf_<role>: sewer and pressure roles share names
                p.category = PC_PRESSURE_FIELDS
                p.parameterType = "Optional"              # required only with pressure layers (check())
                pf.append(p)
        sf = [p for name, p in sew.items() if name.startswith("f_")]
        for n in self._PRESSURE_OPTIONS:
            pres[n].category = PC_PRESSURE_OPTIONS
        reg = _p("register", "Pump station register (.xlsx, optional)", "DEFile", required=False,
                 filetype=["xlsx", "xlsm"])
        cfg = _p("register_config", "Register template (TOML, optional)", "DEFile", required=False,
                 filetype=["toml"], category=PC_REGISTER)
        join = _p("join_dangling", "Join dangling sewer ends", "GPBoolean", required=False, default=True)
        dist = _p("join_distance", "Join distance (m)", "GPDouble", required=False, default=5.0)
        sel = sew["use_selected"]                         # one switch for every source layer
        add = _p("add_to_map", ADD_NEW, "GPBoolean", required=False, default=True)
        main = [sew["sewer_layer"], sew["ac_layer"], sew["cp_layer"], pres["ps_layer"], pres["main_layer"], reg, sel,
                join, dist, sew["model_gpkg"], add]
        sewer_opts = [sew[n] for n in ("load_cps", "cp_radius", "snap", "grade_source", "tee_join", "import_is")]
        return (main + sewer_opts + [pres[n] for n in self._PRESSURE_OPTIONS] + [cfg] + sf + pf
                + [_model_out()])

    def update(self, p):
        _sewer_field_defaults(p)
        _pressure_field_defaults(p, "pf_")
        _enable_cp_options(p)
        p["join_distance"].enabled = p.flag("join_dangling", True)
        p["register_config"].enabled = p.val("register") is not None
        pressure = p.val("ps_layer") is not None or p.val("main_layer") is not None
        for n in self._PRESSURE_OPTIONS:
            p[n].enabled = pressure

    def check(self, p):
        _check_sewer_selection(p)
        ps, main = p.val("ps_layer") is not None, p.val("main_layer") is not None
        if ps and not main:
            p["main_layer"].setErrorMessage("Give the pressure mains as well (or neither pressure layer).")
        elif main and not ps:
            p["ps_layer"].setErrorMessage("Give the pump stations as well (or neither pressure layer).")
        if ps and not p.text("pf_ps_id"):
            p["pf_ps_id"].setErrorMessage("Choose the pump station ID field (Pressure field mapping).")

    def run(self, p, msgs):
        from wwnet_arcgis import pressure_import as pi
        from wwnet_arcgis import sewer_import as si
        fields = {role: (p.text("f_" + role) or "") for role, _k, _l, _q in si.FIELD_ROLES}
        pfields = {role: (p.text("pf_" + role) or "") for role, _k, _l, _q in pi.FIELD_ROLES}
        res = impl.import_network_data(
            arcpy, msgs, _source(p["ac_layer"]), _source(p["cp_layer"]), _source(p["sewer_layer"]),
            p.text("model_gpkg"), fields, p.num("snap", 0.5), p.text("grade_source", "levels"),
            p.flag("use_selected", True), load_connection_points=p.flag("load_cps", True),
            cp_load_search_m=p.num("cp_radius"), tee_tolerance=p.num("tee_join"),
            ps_layer=_source(p["ps_layer"]), main_layer=_source(p["main_layer"]), pressure_fields=pfields,
            pressure_use_selected=p.flag("use_selected", True), search_distance=p.val("ps_search"),
            pressure_snap=p.val("ps_snap"), discharge_distance=p.val("ps_discharge"),
            wet_well_distance=p.val("ps_wet_well"), include_not_in_use=p.flag("ps_include_n"),
            register=p.text("register"), register_config=p.text("register_config"),
            join_dangling=p.flag("join_dangling", True), join_distance=p.num("join_distance", 5.0),
            add_to_map=p.flag("add_to_map", True), import_is_sewers=p.flag("import_is"))
        return res["path"]


class ImportDiurnalProfile(_Tool):
    label = "Import Diurnal Profile"
    description = ("Import a diurnal flow profile (time as hh:mm or minutes, factor; any interval, header optional) "
                   "from a CSV / TXT file, or from text pasted out of InfoWorks ICM (tab-separated Time / Factor). "
                   "The mean factor is checked, not silently changed.")
    category = CAT_LOADS

    def getParameterInfo(self):
        pasted = _p("pasted", "Or paste profile text (Time<TAB>Factor)", "GPString", required=False)
        pasted.controlCLSID = MULTILINE
        return [_model_param(), _p("profile_id", "Profile id", "GPString"),
                _p("csv", "Profile CSV / TXT file", "DEFile", required=False, filetype=["csv", "txt"]),
                _p("description", "Description", "GPString", required=False),
                _p("set_default", "Set as the model's default profile", "GPBoolean", required=False, default=True),
                _p("normalise", "Normalise to mean 1", "GPBoolean", required=False, default=False),
                pasted, _model_out()]

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.import_profile(msgs, path, p.text("profile_id"), p.text("csv"), p.text("description", ""),
                            p.flag("set_default", True), p.flag("normalise"), p.text("pasted"))
        return path


class AssignProfile(_Tool):
    label = "Assign Profile"
    description = ("Set the diurnal profile of the node loads of the selected nodes, the selected node loads or "
                   "sub-catchments, or all of them. '(model default)' clears it so the default profile applies.")
    category = CAT_LOADS

    def getParameterInfo(self):
        return [_model_param(),
                _p("target", "Assign to", "GPString", default=list(impl.ASSIGN_TARGETS)[0],
                   values=list(impl.ASSIGN_TARGETS)),
                _p("profile", "Profile", "GPString", values=[impl.DEFAULT_PROFILE]), _model_out()]

    def update(self, p):
        if p.val("gpkg") and (p.fresh("gpkg") or len(p["profile"].filter.list) <= 1):
            from wwnet_arcgis import gpkg
            p["profile"].filter.list = [impl.DEFAULT_PROFILE] + gpkg.profile_ids(p.text("gpkg"))

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.assign_profile(arcpy, msgs, path, p.text("target"), p.text("profile"))
        return path


class ImportPressureData(_Tool):
    label = "Import Pressure Data"
    description = ("Add Water Corporation (WA) sewer pump stations and pressure mains (rising mains) to an existing "
                   "WWNet model made by Import Sewer Data: chains the main segments, links wet wells and discharge "
                   "nodes. Pump hydraulics are not in the GIS: enter them with Set Pump Station Data.")
    category = CAT_IMPORT_STEPS
    _LAYER_NAME = {"ps": "ps_layer", "main": "main_layer"}

    def getParameterInfo(self):
        from wwnet_arcgis import pressure_import as pi
        ps = _p("ps_layer", "Sewer pump stations", "GPFeatureLayer")
        ps.filter.list = ["Point"]
        mn = _p("main_layer", "Sewer pressure mains", "GPFeatureLayer")
        mn.filter.list = ["Polyline"]
        params = [_model_param(), ps, mn,
                  _p("use_selected", "Use selected features only", "GPBoolean", required=False, default=True),
                  _p("add_to_map", ADD_REFRESH, "GPBoolean", required=False, default=True),
                  _p("search", "Rising main search distance (m)", "GPDouble", required=False, default=30.0,
                     category=PC_PRESSURE_OPTIONS),
                  _p("snap", "Main segment snap tolerance (m)", "GPDouble", required=False, default=1.0,
                     category=PC_PRESSURE_OPTIONS),
                  _p("discharge", "Discharge join distance (m)", "GPDouble", required=False, default=1.0,
                     category=PC_PRESSURE_OPTIONS),
                  _p("wet_well", "Wet well search distance (m)", "GPDouble", required=False, default=1.0,
                     category=PC_PRESSURE_OPTIONS),
                  _p("include_n", "Include not-in-use (N) pump stations and mains", "GPBoolean", required=False,
                     default=False, category=PC_PRESSURE_OPTIONS)]
        for role, layer_key, label, required in pi.FIELD_ROLES:
            f = _p("f_" + role, label, "Field", required=required, category=PC_PRESSURE_FIELDS)
            f.parameterDependencies = [self._LAYER_NAME[layer_key]]  # Pro requires parameter NAMES
            params.append(f)
        return params + [_model_out()]

    def update(self, p):
        _pressure_field_defaults(p, "f_")

    def run(self, p, msgs):
        from wwnet_arcgis import pressure_import as pi
        path = p.text("gpkg")
        fields = {role: (p.text("f_" + role) or "") for role, _k, _l, _q in pi.FIELD_ROLES}
        impl.import_pressure_data(arcpy, msgs, path, _source(p["ps_layer"]), _source(p["main_layer"]), fields,
                                  p.flag("use_selected", True), p.val("search"), p.val("snap"), p.val("discharge"),
                                  p.val("wet_well"), p.flag("include_n"), p.flag("add_to_map", True))
        return path


PS_SEP = " \u2014 "
LEVEL_MODES = {"AHD": "AHD", "Depth above wet well invert": "depth"}
CURVE_ORDERS = {"flow,head": "flow_head", "head,flow": "head_flow"}
FLOW_UNITS = ["L/s", "m3/h", "m3/s"]


def _station_label(s):
    return f"{s['ps_id']}{PS_SEP}{s['notes']}" if s.get("notes") else str(s["ps_id"])


def _station_id(text):
    return None if not text else str(text).split(PS_SEP)[0].strip()


def _curve_text(curve):
    return "\n".join(f"{q:g}\t{h:g}" for q, h in curve) if curve else None


class SetPumpStationData(_Tool):
    label = "Set Pump Station Data"
    description = ("Enter the hydraulic data of a pump station from its data sheet (wet well size, stop / start / "
                   "overflow levels, pumps and pump curve), which the GIS does not hold. Choose a station created "
                   "by Import Pressure Data; its current values are filled in. The pump curve can be pasted from "
                   "the data sheet, Excel or InfoWorks ICM. The wet well node's invert is the incoming sewer invert: "
                   "when the real stop level is below it, enter the wet well floor level (m AHD); levels are then "
                   "checked against it and the node's invert is set to it (blank = unchanged).")
    category = CAT_EDIT

    def getParameterInfo(self):
        curve = _p("pump_curve", "Pump curve (paste: flow and head, one point per line)", "GPString", required=False)
        curve.controlCLSID = MULTILINE
        return [_model_param(),
                _p("station", "Pump station", "GPString", values=[]),
                _p("diameter_m", "Wet well diameter (m)", "GPDouble", required=False),
                _p("area_m2", "Wet well area (m2)", "GPDouble", required=False),
                _p("level_mode", "Levels are", "GPString", required=False, default="AHD", values=list(LEVEL_MODES)),
                _p("floor_level", "Wet well floor level (m AHD)", "GPDouble", required=False),
                _p("stop_level", "Stop level", "GPDouble", required=False),
                _p("start_level", "Start level", "GPDouble", required=False),
                _p("overflow_level", "Overflow level", "GPDouble", required=False),
                _p("emergency_m3", "Emergency storage (m3)", "GPDouble", required=False),
                _p("n_duty", "Duty pumps", "GPLong", required=False, default=1),
                _p("n_assist", "Assist pumps", "GPLong", required=False, default=0),
                _p("n_standby", "Standby pumps", "GPLong", required=False, default=0),
                _p("duty_rate", "Duty pump rate (L/s, used when no curve)", "GPDouble", required=False),
                curve,
                _p("curve_order", "Curve column order", "GPString", required=False, default="flow,head",
                   values=list(CURVE_ORDERS)),
                _p("flow_units", "Curve flow units", "GPString", required=False, default="L/s", values=FLOW_UNITS),
                _p("speed_pct", "Pump speed (%)", "GPDouble", required=False, default=100.0),
                _p("source_note", "Source note (e.g. Data sheet PS4 rev C)", "GPString", required=False),
                _p("replace_pumps", "Replace the station's existing pumps", "GPBoolean", required=False, default=True),
                _model_out()]

    def update(self, p):
        stations = []
        if p.val("gpkg") is not None:
            try:
                stations = _pumpdata.list_stations(p.text("gpkg"))
            except Exception:  # noqa: BLE001
                stations = []
        station = p["station"]
        if p.fresh("gpkg") or (p.val("gpkg") and not station.filter.list):
            station.filter.list = [_station_label(s) for s in stations]
            if station.value is not None and _station_id(station.valueAsText) not in [s["ps_id"] for s in stations]:
                station.value = None
        if station.value is None or station.hasBeenValidated:
            return
        sel = next((s for s in stations if s["ps_id"] == _station_id(station.valueAsText)), None)
        if sel is None:
            return
        p["diameter_m"].value = None                       # area is stored; the diameter is derived
        p["area_m2"].value = sel["wet_well_area_m2"]
        p["level_mode"].value = "AHD"                      # levels below are always AHD
        p["stop_level"].value = sel["stop_level"]
        p["start_level"].value = sel["start_level"]
        p["overflow_level"].value = sel["overflow_level"]
        p["emergency_m3"].value = sel["emergency_storage_m3"]
        counts = sel["pumps"]
        if sum(counts.values()):
            p["n_duty"].value, p["n_assist"].value, p["n_standby"].value = (
                counts.get("duty", 0), counts.get("assist", 0), counts.get("standby", 0))
        else:
            p["n_duty"].value, p["n_assist"].value, p["n_standby"].value = 1, 0, 0
        p["duty_rate"].value = sel["pump_rate_lps"]
        p["pump_curve"].value = _curve_text(sel["curve"])
        p["curve_order"].value = "flow,head"               # the curve is shown as L/s and m
        p["flow_units"].value = "L/s"

    def updateMessages(self, parameters):
        p = _Params(parameters)
        curve = p["pump_curve"]
        if curve.value is None or not str(curve.valueAsText).strip():
            return
        try:
            _pts, warns = _pumpdata.parse_curve(
                curve.valueAsText, order=CURVE_ORDERS.get(p.text("curve_order", "flow,head"), "flow_head"),
                flow_units=p.text("flow_units", "L/s"))
        except ValueError as exc:
            curve.setErrorMessage(str(exc))
            return
        if warns:
            curve.setWarningMessage(" ".join(warns))

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.set_pump_station_data(
            arcpy, msgs, path, _station_id(p.text("station")),
            wet_well_diameter_m=p.val("diameter_m"), wet_well_area_m2=p.val("area_m2"),
            level_mode=LEVEL_MODES.get(p.text("level_mode", "AHD"), "AHD"),
            wet_well_floor=p.num("floor_level"),
            stop=p.val("stop_level"), start=p.val("start_level"), overflow=p.val("overflow_level"),
            emergency_storage_m3=p.val("emergency_m3"),
            n_duty=int(p.val("n_duty", 1)), n_assist=int(p.val("n_assist", 0)), n_standby=int(p.val("n_standby", 0)),
            duty_rate_lps=p.val("duty_rate"), curve_text=p.text("pump_curve"),
            curve_order=CURVE_ORDERS.get(p.text("curve_order", "flow,head"), "flow_head"),
            flow_units=p.text("flow_units", "L/s"), speed_pct=float(p.val("speed_pct", 100.0)),
            source_note=p.text("source_note"), replace_pumps=p.flag("replace_pumps", True))
        return path


class SetPumpRunHours(_Tool):
    label = "Set Pump Run Hours"
    description = ("Enter a pump station's measured run hours per day (typical dry day, from SCADA) and, if known, "
                   "its measured duty pump rate. The tool shows the station's modelled and measured run hours, "
                   "measured and modelled local inflow and the flow factor, and refreshes the Pump station "
                   "calibration layer. Choose a station already entered to see and change its values. Calibrate "
                   "Pump Run Times lists every station.")
    category = CAT_EDIT

    def getParameterInfo(self):
        return [_model_param(),
                _p("station", "Pump station", "GPString", values=[]),
                _p("hours", "Run hours per day", "GPDouble", required=False),
                _p("rate", "Measured pump rate (L/s)", "GPDouble", required=False),
                _p("notes", "Notes", "GPString", required=False),
                _p("remove", "Remove this station's entry", "GPBoolean", required=False, default=False),
                _model_out()]

    def update(self, p):
        for name in ("hours", "rate", "notes"):                  # nothing to enter when removing the entry
            p[name].enabled = not p.flag("remove")
        stations = []
        if p.val("gpkg") is not None:
            try:
                stations = _pumpdata.list_stations(p.text("gpkg"))
            except Exception:  # noqa: BLE001
                stations = []
        station = p["station"]
        if p.fresh("gpkg") or (p.val("gpkg") and not station.filter.list):
            station.filter.list = [_station_label(s) for s in stations]
            if station.value is not None and _station_id(station.valueAsText) not in [s["ps_id"] for s in stations]:
                station.value = None
        if station.value is None or station.hasBeenValidated:
            return
        from wwnet_arcgis import calibration as _cal
        try:
            entry = _cal.read_measured(p.text("gpkg")).get(_station_id(station.valueAsText))
        except Exception:  # noqa: BLE001
            entry = None
        p["hours"].value = entry["hours"] if entry else None
        p["rate"].value = entry["rate_lps"] if entry else None
        p["notes"].value = entry["notes"] if entry else None
        p["remove"].value = False

    def check(self, p):
        if p.flag("remove"):
            return
        hours, rate = p["hours"], p["rate"]
        if hours.value is not None and not 0 < float(hours.value) <= 24:
            hours.setErrorMessage("Run hours per day must be above 0 and at most 24.")
        elif hours.value is None and p.val("station") is not None:
            hours.setWarningMessage("Enter the run hours per day, or tick 'Remove this station's entry'.")
        if rate.value is not None and not float(rate.value) > 0:
            rate.setErrorMessage("The pump rate must be above 0 L/s.")

    def run(self, p, msgs):
        path = p.text("gpkg")
        remove = p.flag("remove")
        if p.val("hours") is None and not remove:
            msgs.warn("ERROR: enter the run hours per day (or tick 'Remove this station's entry').")
            return path
        impl.set_pump_run_hours(arcpy, msgs, path, _station_id(p.text("station")), p.num("hours"), p.num("rate"),
                                p.text("notes"), remove)
        return path


class ImportPumpStationData(_Tool):
    label = "Import Pump Station Data"
    description = ("Import pump station data from the pump station register workbook (.xlsx): wet well floor and "
                   "ground level, stop / start / overflow levels, wet well area, emergency storage and the design "
                   "pump rate, read from the Level Settings, Civil and Motor and Pump Attributes sheets and matched "
                   "on the pump station ID (the SAP functional location). The column map is in the TOML template "
                   "(blank = the bundled watercorp_pump_register.toml). Tick 'Preview only' to check without "
                   "writing. Re-run after Import Sewer Data (overwrite): it rebuilds the model.")
    category = CAT_IMPORT_STEPS

    def getParameterInfo(self):
        return [_model_param(),
                _p("register", "Pump station register (.xlsx)", "DEFile", filetype=["xlsx", "xlsm"]),
                _p("config", "Register template (TOML, optional)", "DEFile", required=False, filetype=["toml"]),
                _p("preview", "Preview only (write nothing)", "GPBoolean", required=False, default=False),
                _model_out()]

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.import_pump_station_data(arcpy, msgs, path, p.text("register"), p.text("config"), p.flag("preview"))
        return path


DEMAND_GROUND = {"Dry ground": "dry", "Wet ground (high groundwater)": "wet"}
DEMAND_SPLIT = {"Lower code (as built, e.g. R20 of R20/40)": "lower",
                "Higher code (as permitted, e.g. R40 of R20/40)": "higher"}
DEMAND_REGION = {"From the model location": "auto", "South of 26°S (DS 50 Table 4.1)": "south",
                 "North of 26°S (DS 50 Table 4.2)": "north"}


class CalculateExistingDemand(_Tool):
    label = "Calculate Existing Demand"
    description = ("Existing dry weather flow from land use: each Local Planning Scheme zone polygon (DPLH-071) is "
                   "classified from its Zone (rules in dplh_land_use.toml: residential, commercial, industrial, "
                   "hotel/motel or zero flow for roads, open space, conservation, rural); residential zones take "
                   "the R-code of the R-Codes layer (DPLH-070). DS 50 Tables 4.1-4.3 give the flow per net "
                   "hectare. The area is shared out to the nearest model sewers (their upstream node), summed "
                   "per node and written as sub-catchments LU-<node>-<class>, which Run Design and Run Simulation "
                   "load. The Land use loading layer shows each polygon's class, R-code, area loaded, ADWF, nodes "
                   "and flags. Unmatched zones are flagged and loaded as R15. Split-coded R-codes (R20/40) use "
                   "the lower or the higher code (parameter).")
    category = CAT_LOADS

    def getParameterInfo(self):
        zl = _p("zones_layer", "Local Planning Scheme zones and reserves (DPLH-071)", "GPFeatureLayer")
        zl.filter.list = ["Polygon"]
        zf = _p("zone_field", "Zone field", "Field")
        zf.parameterDependencies = ["zones_layer"]
        rl = _p("rcodes_layer", "Local Planning Scheme R-Codes (DPLH-070)", "GPFeatureLayer", required=False)
        rl.filter.list = ["Polygon"]
        rf = _p("rcode_field", "R-code field", "Field", required=False)
        rf.parameterDependencies = ["rcodes_layer"]
        return [_model_param(), zl, zf, rl, rf,
                _p("split_code", "Split-coded R-codes (e.g. R20/40)", "GPString", required=False,
                   default=list(DEMAND_SPLIT)[0], values=list(DEMAND_SPLIT)),
                _p("use_selected", "Use selected features only", "GPBoolean", required=False, default=True),
                _p("preview", "Preview only (write nothing)", "GPBoolean", required=False, default=False),
                _p("add_to_map", ADD_REFRESH, "GPBoolean", required=False, default=True),
                _p("max_distance", "Maximum distance from a model sewer (m)", "GPDouble",
                   required=False, default=150.0, category=PC_OPTIONS),
                _p("ground", "DS 50 ground condition", "GPString", required=False, default="Dry ground",
                   values=list(DEMAND_GROUND), category=PC_OPTIONS),
                _p("region", "DS 50 region", "GPString", required=False, default="From the model location",
                   values=list(DEMAND_REGION), category=PC_OPTIONS),
                _p("replace_cp", "Replace connection point loads", "GPBoolean", required=False, default=True,
                   category=PC_OPTIONS),
                _p("config", "Zone rules (TOML, optional)", "DEFile", required=False,
                   filetype=["toml"], category=PC_OPTIONS),
                _p("polygon_cell", "Sub-catchment polygon cell (m)", "GPDouble", required=False, default=5.0,
                   category=PC_OPTIONS),
                _p("polygon_gap", "Sub-catchment polygon gap fill (m)", "GPDouble", required=False, default=10.0,
                   category=PC_OPTIONS),
                _model_out()]

    def check(self, p):
        for name in ("polygon_cell", "polygon_gap"):
            if p.val(name) is not None and float(p.val(name)) < 0:
                p[name].setErrorMessage("Must be zero or more (cell 0 = no sub-catchment polygons).")

    def update(self, p):
        from wwnet_arcgis import demand_import as di
        from wwnet_arcgis import sewer_import as si
        p["polygon_gap"].enabled = p.num("polygon_cell", 5.0) != 0       # cell 0 = no polygons
        for layer, field, pick in (("zones_layer", "zone_field", di.default_zone_field),
                                   ("rcodes_layer", "rcode_field", di.default_rcode_field)):
            if p.fresh(layer) and not getattr(p[field], "altered", False):
                try:
                    p[field].value = pick(si.layer_field_names(arcpy, _source(p[layer]))) or None
                except Exception:  # noqa: BLE001
                    pass

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.calculate_existing_demand(
            arcpy, msgs, path, _source(p["zones_layer"]), p.text("zone_field"), _source(p["rcodes_layer"]),
            p.text("rcode_field"), p.flag("use_selected", True), p.num("max_distance", 150.0),
            DEMAND_GROUND.get(p.text("ground", "Dry ground"), "dry"),
            DEMAND_REGION.get(p.text("region", "From the model location"), "auto"), p.flag("replace_cp", True),
            p.text("config"), p.flag("preview"), p.flag("add_to_map", True),
            DEMAND_SPLIT.get(p.text("split_code", ""), "lower"), p.num("polygon_cell", 5.0),
            p.num("polygon_gap", 10.0))
        return path


class JoinDanglingEnds(_Tool):
    label = "Join Dangling Sewer Ends"
    description = ("Repair dangling downstream ends (junction / inspection shaft / inspection opening nodes that "
                   "receive a sewer but have no outgoing sewer, which InfoWorks ICM and SWMM treat wrongly): each "
                   "is joined to the nearest sewer within the maximum distance, splitting that sewer at a new tee "
                   "node (inverts by grade, surface level interpolated). Preview first, then untick 'Preview only'. "
                   "Edits the GeoPackage: close attribute tables and remove its layers from the map first.")
    category = CAT_EDIT

    def getParameterInfo(self):
        return [_model_param(),
                _p("max_distance", "Maximum join distance (m)", "GPDouble", required=False, default=5.0),
                _p("preview", "Preview only (write nothing)", "GPBoolean", required=False, default=True),
                _model_out()]

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.join_dangling_ends(arcpy, msgs, path, p.num("max_distance", 5.0), p.flag("preview", True))
        return path


# ---------------------------------------------------------------------- Analysis

class CalibratePumpRunTimes(_Tool):
    label = "Calibrate Pump Run Times"
    description = ("Compare every pump station's modelled run hours per day with the measured hours entered with "
                   "Set Pump Run Hours. Over a dry day the pumped volume equals the inflow volume, so measured "
                   "inflow = run hours x duty pump rate / 24, whatever the diurnal pattern. Modelled hours use the "
                   "same ADWF as Export To ICM, plus flow pumped in from upstream stations. Where hours were "
                   "entered, the flow factor of the station's own catchment = measured local inflow / modelled "
                   "local inflow (upstream stations' measured pumping removed). Results go to the Pump station "
                   "calibration layer.")
    category = CAT_ANALYSIS

    def getParameterInfo(self):
        return [_model_param(),
                _p("preview", "Preview only (write nothing)", "GPBoolean", required=False, default=False),
                _p("show_layer", "Show the Pump station calibration layer on the map", "GPBoolean", required=False,
                   default=True),
                _p("factor_min", "Flag factors below", "GPDouble", required=False, default=0.6, category=PC_OPTIONS),
                _p("factor_max", "Flag factors above", "GPDouble", required=False, default=1.5, category=PC_OPTIONS),
                _model_out()]

    def check(self, p):
        lo, hi = p.num("factor_min"), p.num("factor_max")
        if lo is not None and hi is not None and lo >= hi:
            p["factor_max"].setErrorMessage("Must be above 'Flag factors below'.")

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.calibrate_pump_run_times(arcpy, msgs, path, p.num("factor_min", 0.6), p.num("factor_max", 1.5),
                                      p.flag("preview"), p.flag("show_layer", True))
        return path


class CheckModel(_Tool):
    label = "Check Model"
    description = ("Check the model's topology and data (inverts, grades, connectivity, loads). Issues are listed "
                   "and shown in the model's Issues layer (click a point to see it in the attribute table).")
    category = CAT_ANALYSIS

    def getParameterInfo(self):
        return [_model_param(),
                _p("show_layer", "Show the Issues layer on the map", "GPBoolean", required=False, default=True),
                _model_out()]

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.check_model(arcpy, msgs, path, p.flag("show_layer", True))
        return path


class RunDesign(_Tool):
    label = "Run Design"
    description = ("Steady DS 50 design: GSDF accumulation, Colebrook-White capacity and the DS 50 checks. "
                   "Results go to the model's Design results layer (kept in the GeoPackage).")
    category = CAT_ANALYSIS

    def getParameterInfo(self):
        return [_model_param(),
                _p("show_layer", "Show the Design results layer on the map", "GPBoolean", required=False,
                   default=True),
                _p("select_failed", "Select failed conduits", "GPBoolean", required=False, default=True),
                _model_out()]

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.run_design(arcpy, msgs, path, p.flag("show_layer", True), p.flag("select_failed", True))
        return path


class RunSimulation(_Tool):
    label = "Run Simulation"
    description = ("Run the embedded EPA SWMM dynamic-wave engine: dry weather flow from node loads and "
                   "sub-catchments with their diurnal profiles. The run is stored with its label; the Simulation "
                   "results layers show peak d/D (green < 0.5, yellow < 0.75, orange < 1.0, red surcharged).")
    category = CAT_ANALYSIS

    def getParameterInfo(self):
        return [_model_param(),
                _p("label", "Run label (e.g. existing x1.0)", "GPString", required=False),
                _p("duration_h", "Duration (h)", "GPDouble", required=False, default=48.0),
                _p("warmup_h", "Warm-up (h)", "GPDouble", required=False, default=24.0),
                _p("flow_scale", "Flow scale", "GPDouble", required=False, default=1.0),
                _p("series_selected", "Store time series for the selected conduits", "GPBoolean", required=False,
                   default=True),
                _p("show_layer", "Show the Simulation results layers on the map", "GPBoolean", required=False,
                   default=True),
                _p("roughness", "Roughness", "GPString", required=False, default="ks", values=["ks", "manning"],
                   category=PC_OPTIONS),
                _p("manning_n", "Manning n", "GPDouble", required=False, default=0.013,
                   category=PC_OPTIONS),
                _p("export_inp", "Export SWMM .inp (optional)", "DEFile", "Output", required=False,
                   filetype=["inp"], category=PC_OPTIONS),
                _model_out()]

    def update(self, p):
        p["manning_n"].enabled = (p.text("roughness", "ks") == "manning")

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.run_simulation(arcpy, msgs, path, p.num("duration_h", 48.0), p.num("warmup_h", 24.0),
                            p.text("roughness", "ks"), p.num("manning_n", 0.013), p.num("flow_scale", 1.0),
                            p.flag("show_layer", True), p.text("export_inp"), p.text("label", ""),
                            p.flag("series_selected", True))
        return path


class Trace(_Tool):
    label = "Trace"
    description = ("Trace upstream / downstream from a node or a conduit (leave the start blank to use the one "
                   "selected on the map), select the traced features and report the connections, ADWF and design "
                   "GSDF arriving at the start.")
    category = CAT_ANALYSIS

    def getParameterInfo(self):
        return [_model_param(),
                _p("start", "Start node or conduit id (blank = selected on the map)", "GPString", required=False),
                _p("direction", "Direction", "GPString", default="Upstream",
                   values=["Upstream", "Downstream", "Both"]),
                _p("select", "Select traced features on the map", "GPBoolean", required=False, default=True)]

    def run(self, p, msgs):
        impl.trace(arcpy, msgs, p.text("gpkg"), p.text("start"), p.text("direction", "Upstream"),
                   p.flag("select", True))


# ---------------------------------------------------------------------- Results / export

class ShowSimulationRun(_Tool):
    label = "Show Simulation Run"
    description = "Show a stored simulation run (the latest 10 are kept) in the Simulation results layers."
    category = CAT_RESULTS

    def getParameterInfo(self):
        return [_model_param(), _p("run", "Run", "GPString", values=[]),
                _p("show_layer", "Show the Simulation results layers on the map", "GPBoolean", required=False,
                   default=True)]

    def update(self, p):
        titles = _runs_list(p, "run")
        if titles and p["run"].value is None:
            p["run"].value = titles[0]

    def run(self, p, msgs):
        impl.show_simulation_run(arcpy, msgs, p.text("gpkg"), p.text("run", "latest"), p.flag("show_layer", True))


class CompareSimulationRuns(_Tool):
    label = "Compare Simulation Runs"
    description = ("Compare two stored runs per conduit (B minus A): change in peak flow and peak d/D, newly "
                   "surcharged and relieved conduits, in messages and the Simulation comparison layer.")
    category = CAT_RESULTS

    def getParameterInfo(self):
        return [_model_param(), _p("run_a", "Run A (baseline)", "GPString", values=[]),
                _p("run_b", "Run B", "GPString", values=[]),
                _p("show_layer", "Show the Simulation comparison layer on the map", "GPBoolean", required=False,
                   default=True)]

    def update(self, p):
        titles = _runs_list(p, "run_a", "run_b")
        if len(titles) >= 2 and p["run_a"].value is None and p["run_b"].value is None:
            p["run_a"].value, p["run_b"].value = titles[1], titles[0]

    def run(self, p, msgs):
        impl.compare_simulation_runs(arcpy, msgs, p.text("gpkg"), p.text("run_a", "previous"),
                                     p.text("run_b", "latest"), p.flag("show_layer", True))


class PlotHydrograph(_Tool):
    label = "Plot Hydrograph"
    description = ("Flow against time for conduits with a stored series in a run (the 5 nearest the outlet, plus "
                   "the conduits selected when the run was made): peaks in the messages, optional CSV, and a "
                   "line chart on the model's time series table.")
    category = CAT_RESULTS

    def getParameterInfo(self):
        return [_model_param(), _p("run", "Run", "GPString", values=[]),
                _p("ids", "Conduits / nodes", "GPString", multi=True, required=False, values=[]),
                _p("out_csv", "Output CSV (optional)", "DEFile", "Output", required=False, filetype=["csv"]),
                _p("chart", "Create a chart", "GPBoolean", required=False, default=True)]

    def update(self, p):
        from wwnet_arcgis import engine, gpkg
        titles = _runs_list(p, "run")
        if titles and p["run"].value is None:
            p["run"].value = titles[0]
        if p.val("gpkg") and p.val("run") and (p.fresh("run") or p.fresh("gpkg") or not p["ids"].filter.list):
            p["ids"].filter.list = gpkg.series_ids(p.text("gpkg"), engine.run_key(p.text("run")))

    def run(self, p, msgs):
        ids = p.val("ids")
        ids = [str(v) for v in (ids if isinstance(ids, (list, tuple)) else str(ids).split(";"))] if ids else []
        impl.plot_hydrograph(arcpy, msgs, p.text("gpkg"), p.text("run", "latest"), ids, p.text("out_csv"),
                             p.flag("chart", True))


class ExportToICM(_Tool):
    label = "Export To ICM"
    description = ("Write the model's nodes, gravity sewers, rising mains, pumps and sub-catchments for InfoWorks ICM: "
                   "an ICM Exchange folder (tables + a Ruby launcher that builds the network) and / or a file "
                   "geodatabase + CSV for the Open Data Import Centre, and report which sewers have no path to an "
                   "outfall (and why).")
    category = CAT_EXPORT

    def getParameterInfo(self):
        from wwnet_arcgis import icm_export as ie
        labels = list(ie.OUT_SR)
        return [_model_param(), _p("out_folder", "Output folder", "DEFolder"),
                _p("out_sr", "Coordinate system (match your ICM network)", "GPString", required=False,
                   default=labels[0], values=labels),
                _p("dem", "DEM to fill missing ground levels (optional)", ["GPRasterLayer", "DERasterDataset"],
                   required=False),
                _p("gravity_only", "Gravity sewers only (wet wells as outfalls)",
                   "GPBoolean", required=False, default=False),
                _p("report_only", "Connectivity report only (no ICM files)",
                   "GPBoolean", required=False, default=False),
                _p("icm_method", "ICM import method", "GPString", required=False, default=ie.ICM_METHODS[0],
                   values=ie.ICM_METHODS, category="ICM Exchange"),
                _p("icm_database", "ICM database (optional)", "GPString", required=False, category="ICM Exchange"),
                _p("icm_group", "ICM model group", "GPString", required=False, default="WWNet",
                   category="ICM Exchange"), _model_out()]

    def update(self, p):
        from wwnet_arcgis import icm_export as ie
        exchange = p.text("icm_method", ie.ICM_METHODS[0]) != ie.METHOD_ODIC
        for name in ("icm_database", "icm_group"):
            p[name].enabled = exchange

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.export_icm(arcpy, msgs, path, p.text("out_folder"),
                        p.text("out_sr") or "GDA2020 / MGA zone 50 (EPSG:7850)", dem=p.text("dem"),
                        gravity_only=p.flag("gravity_only"), report_only=p.flag("report_only"),
                        icm_method=p.text("icm_method") or "Both", icm_database=p.text("icm_database") or "",
                        icm_group=p.text("icm_group") or "WWNet")
        return path


class ImportICMValidation(_Tool):
    label = "Import ICM Validation"
    description = ("Put the validation messages of an ICM Exchange import on the model's Issues layer. Run the "
                   "launcher written by Export To ICM (method ICM Exchange script); ICM writes "
                   "<name>_ICM_validation.csv into the same folder. Each message is placed at its node, sewer, "
                   "rising main, pump or sub-catchment (source 'icm' in the Issues layer; importing again replaces "
                   "the earlier messages, other issues are kept). Tick 'Preview only' to check without writing.")
    category = CAT_EXPORT

    def getParameterInfo(self):
        return [_model_param(),
                _p("csv_path", "ICM validation file (.csv)", "DEFile", filetype=["csv"]),
                _p("preview", "Preview only (write nothing)", "GPBoolean", required=False, default=False),
                _p("show_layer", "Show the Issues layer on the map", "GPBoolean", required=False, default=True),
                _model_out()]

    def check(self, p):
        path = p.text("csv_path")
        if not path:
            return
        if not path.lower().endswith("_icm_validation.csv"):
            p["csv_path"].setWarningMessage("This is not an '<name>_ICM_validation.csv' file written by the ICM "
                                            "Exchange script.")
        elif not os.path.isfile(os.path.join(os.path.dirname(path), "hw_node.tsv")):
            p["csv_path"].setWarningMessage("hw_node.tsv is not next to this file: ICM ids cannot be mapped to the "
                                            "model. Keep the validation file in the ICM Exchange folder.")

    def run(self, p, msgs):
        path = p.text("gpkg")
        impl.import_icm_validation(arcpy, msgs, path, p.text("csv_path"), p.flag("preview"),
                                   p.flag("show_layer", True))
        return path


# ---------------------------------------------------------------------- Calculators

class PipeCapacity(_Tool):
    label = "Pipe Capacity"
    description = ("Colebrook-White capacity of a circular gravity sewer of any DN; with a flow, the depth at that "
                   "flow and (DN150 to DN600) the DS 50 checks.")
    category = CAT_CALC

    def getParameterInfo(self):
        return [_p("dn", "Diameter DN (mm)", "GPLong", default=225),
                _p("grade", "Grade (1 in x)", "GPDouble", default=300.0),
                _p("ks", "Roughness ks (mm)", "GPDouble", required=False, default=1.0),
                _p("flow", "Design flow (L/s, optional)", "GPDouble", required=False),
                _p("full_flow", "Full-bore capacity (L/s)", "GPDouble", "Output", required=False)]

    def run(self, p, msgs):
        res = impl.pipe_capacity(msgs, p.val("dn"), p.val("grade"), p.val("ks"), p.val("flow"))
        p["full_flow"].value = res["full_flow_lps"]


# ---------------------------------------------------------------------- Setup

class VerifySetup(_Tool):
    label = "Verify Setup"
    description = ("Show where the WWNet engine (wwnet_native) is loaded from, whether it imports and whether it "
                   "provides every function the toolbox uses.")
    category = CAT_SETUP

    def getParameterInfo(self):
        return []

    def run(self, p, msgs):
        impl.verify_setup(msgs)


class SelfTest(_Tool):
    label = "Self Test"
    description = ("Run every WWNet tool against the bundled demo model in a scratch folder and write one report "
                   "file to paste back when something does not work.")
    category = CAT_SETUP

    def getParameterInfo(self):
        return [_p("include_map", "Also test map steps (adds and removes layers in the active map)", "GPBoolean",
                   required=False, default=False),
                _p("out_folder", "Output folder (optional; default: a temp folder)", "DEFolder", required=False)]

    def run(self, p, msgs):
        from wwnet_arcgis import selftest  # after _impl(): the module cache was purged, so this is fresh
        selftest.run(arcpy, msgs, _HERE, out_dir=p.text("out_folder"), include_map=p.flag("include_map"))


class UpdateWWNet(_Tool):
    label = "Update WWNet"
    description = ("Apply a downloaded WWNet update zip (the CI artifact wwnet-arcgis-update) in place: no "
                   "extracting, no Unblock, and no restart of ArcGIS Pro for Python changes.")
    category = CAT_SETUP

    def getParameterInfo(self):
        return [_p("zip_file", "Downloaded update zip", "DEFile", filetype=["zip"])]

    def updateParameters(self, parameters):
        return

    def execute(self, parameters, messages):
        """Not the base execute: the update must not import (and so lock) the modules it replaces."""
        _vendor.activate(_HERE)
        p = _Params(parameters)
        res = _updater.apply_update(p.text("zip_file"), _HERE, log=arcpy.AddMessage)
        arcpy.AddMessage(f"Update version: {res['version'] or 'unknown'}")
        upd = res["updated"]
        arcpy.AddMessage(f"{len(upd)} file(s) updated, {res['unchanged']} unchanged.")
        for rel in upd[:30]:
            arcpy.AddMessage(f"  updated: {rel}")
        if len(upd) > 30:
            arcpy.AddMessage(f"  ... and {len(upd) - 30} more")
        if res["binaries"]:
            arcpy.AddWarning(f"{len(res['binaries'])} engine / binary file(s) in the zip were NOT installed "
                             f"({', '.join(res['binaries'][:5])}): engine changes need the full bundle "
                             "(wwnet-arcgis-bundle-win-py311).")
        for rel in res["skipped"]:
            arcpy.AddWarning(f"Skipped: {rel}")
        for rel in res.get("removed", []):
            arcpy.AddMessage(f"  removed obsolete: {rel}")
        if res["backup"]:
            arcpy.AddMessage(f"Previous versions of changed files saved in: {res['backup']}")
        if "WWNet.pyt" in upd:
            arcpy.AddMessage("WWNet.pyt changed: right-click the WWNet toolbox in the Catalog pane > Refresh "
                             "to see new or changed tool parameters")
        arcpy.AddMessage("Python code changes take effect on the next tool run (no restart needed)")


class Toolbox(object):
    def __init__(self):
        self.label = "WWNet"
        self.alias = "wwnet"
        self.tools = [NewModel, AddModelToMap,                                                    # 1 Model
                      ImportNetworkData, ImportSewerData, ImportPressureData, ImportPumpStationData,  # 2 Import
                      JoinDanglingEnds, SetPumpStationData, SetPumpRunHours,                       # 3 Edit
                      CalculateExistingDemand, ImportDiurnalProfile, AssignProfile, ModelSettings,  # 4 Loads
                      CheckModel, RunDesign, RunSimulation, Trace, CalibratePumpRunTimes,          # 5 Analysis
                      ShowSimulationRun, CompareSimulationRuns, PlotHydrograph,                    # 6 Results
                      ExportToICM, ImportICMValidation,                                            # 7 Export
                      PipeCapacity,
                      VerifySetup, SelfTest, UpdateWWNet]
