"""Parameter help for the WWNet toolbox, written as ArcGIS Pro tool metadata.

Pro shows a parameter's help ("dialog reference") when the user hovers its (i) icon. For a Python toolbox that
text lives in ``<toolbox stem>.<ToolClassName>.pyt.xml`` next to the .pyt. This module holds the text (HELP) and
builds those files (metadata_files); package.py puts them in the bundle. Standard library only: it never imports
arcpy or WWNet.pyt (the tool classes are read with ``ast``).
"""
from __future__ import annotations

import ast
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

TOOLBOX_STEM = "WWNet"
TOOLBOX_ALIAS = "wwnet"

_MODEL = ("The WWNet model GeoPackage (.gpkg). Blank = the model shown in the active map, filled in when the tool "
          "opens; browse to choose another.")
_MODEL_EXISTING = ("The existing WWNet model GeoPackage (.gpkg) to change. Blank = the model shown in the active "
                   "map, filled in when the tool opens.")
_ADD_MAP = "Add the layers to the active map when finished. Untick to run without touching the map."
_FIELD_AUTO = "Filled in automatically from the Water Corporation field names when the layer is chosen"


def _f(text: str, default: str) -> str:
    return f"{text} {_FIELD_AUTO} (default {default}); change it if your layer uses another name."


# ---- field mapping (Import Sewer Data: f_<role>; Import Network Data: f_<role> and pf_<role>) ---------------
SEWER_FIELDS = {
    "ac_id": _f("Access chamber ID field (required): the chamber ID that sewers refer to in their upstream and "
                "downstream chamber ID fields.", "PACID"),
    "ac_surface_level": _f("Access chamber lid (surface) level field, m AHD. Values of -99 or lower mean unknown "
                           "and are treated as missing.", "TOPLEV"),
    "chamber_type": _f("Access chamber type field (M / J / I ...). Decides which chambers become access chambers or "
                       "maintenance shafts and which are skipped (inspection shafts). If the layer has no such "
                       "field, every chamber is imported as an access chamber.", "CHAMBER_TY"),
    "cp_id": _f("Connection point ID field. Required when a connection point layer is given.", "ID"),
    "pipe_id": _f("Gravity sewer ID field (required).", "ID"),
    "us_node": _f("Field holding the upstream chamber ID of each sewer. Blank or all-zero IDs mean no chamber; "
                  "the end is then connected by geometry.", "US_MANHOLE_ID"),
    "ds_node": _f("Field holding the downstream chamber ID of each sewer. Blank or all-zero IDs mean no "
                  "chamber; the end is then connected by geometry.", "DS_MANHOLE_ID"),
    "us_invert": _f("Upstream invert level field, m AHD. Values of -99 or lower mean unknown; missing inverts are "
                    "estimated and reported.", "UPSTREAM"),
    "ds_invert": _f("Downstream invert level field, m AHD. Values of -99 or lower mean unknown; missing inverts "
                    "are estimated and reported.", "DOWNSTREAM"),
    "flow_grade": _f("Grade field, 1 in x. Used to estimate missing inverts, and for the grade-source option "
                     "'field'.", "FLOW_GRADE"),
    "length": _f("Sewer length field, m.", "LENGTH"),
    "diameter": _f("Sewer diameter field, mm. Values map to the nearest standard DN; the raw value is kept as the "
                   "internal diameter. A missing value is assumed to be DN150.", "HEIGHT"),
    "status": _f("Sewer status field. Only A (actual) sewers are imported; N (not in use) and D (dead) are "
                 "skipped.", "STATUS"),
    "sewer_type": _f("Sewer type (MAINTYPE) field, e.g. R- retic, M- main, O- overflow, E- inspection shaft "
                     "sewer. Drives the sewer type, overflow pipe flagging and the inspection shaft option.",
                     "MAINTYPE"),
    "purpose": _f("Sewer purpose field. Kept in the conduit notes.", "PURPOSE"),
    "material": _f("Sewer material field. Coded values (PVC, VC, AC, DI ...) are mapped to the model's material "
                   "list.", "MATERIAL"),
    "install_date": _f("Sewer install date field. Only the year is kept.", "DATEINST"),
    "planset": _f("Sewer plan set field. Kept in the conduit notes.", "PLANSET"),
}

PRESSURE_FIELDS = {
    "ps_id": _f("Pump station ID field (required whenever a pump station layer is given), the SAP functional "
                "location. Use Set / Import Pump Station Data with this ID later.", "SAP_ID"),
    "ps_alt_id": _f("Pump station fallback ID field, used when the ID field is empty.", "ID"),
    "ps_name": _f("Pump station name field.", "SAP_NAME"),
    "ps_name2": _f("Pump station second name field.", "PSNAME"),
    "ps_status": _f("Pump station status field. Only A (actual) stations are imported, plus N (not in use) when "
                    "that option is ticked.", "STATUS"),
    "main_id": _f("Pressure main segment ID field.", "ID"),
    "main_status": _f("Pressure main status field. Only A (actual) mains are imported, plus N (not in use) when "
                      "that option is ticked.", "STATUS"),
    "diameter": _f("Pressure main nominal diameter field, mm. Values of 0 or less (and -99 or lower) are treated "
                   "as missing.", "DIAMETER"),
    "internal_diameter": _f("Pressure main internal diameter field, mm. Values of 0 or less (and -99 or lower) "
                            "are treated as missing.", "INDIAM1"),
    "material": _f("Pressure main material field.", "MATERIAL"),
    "length": _f("Pressure main length field, m. Values of 0 or less (and -99 or lower) are treated as "
                 "missing.", "LENGTH"),
    "main_name": _f("Pressure main name field, e.g. SPS NO2.", "MAINNAME"),
}

# ---- shared parameter text ---------------------------------------------------------------------------------
_USE_SEL_SEWER = (
    "On (default): features selected in a source layer are the only ones read from it; a layer with nothing "
    "selected is read as follows. Gravity sewers: the whole layer. Access chambers and connection points: only "
    "those within the selected sewers' extent (plus any chamber or connection point the selected sewers refer to "
    "by ID), or the whole layer of chambers when no sewers are selected either. A definition query on a layer "
    "always applies. Off: selections are ignored and the layers are read without them.")
_USE_SEL_NETWORK = (
    "One switch for every source layer (sewers, access chambers, connection points, pump stations, pressure "
    "mains). On (default): features selected in a layer are the only ones read from it; a layer with nothing "
    "selected is read as follows. Gravity sewers: the whole layer (the dialog warns). Access chambers and "
    "connection points: only those within the sewers' extent (plus any the sewers refer to by ID); the whole "
    "chamber layer when no sewers are selected either. Pump stations and "
    "pressure mains: those within the model area. A definition query on a layer always applies. Off: "
    "selections are ignored.")
_USE_SEL_PRESSURE = (
    "On (default): selected pump stations and pressure mains are the only ones read from their layer; a layer "
    "with nothing selected is read for the features within the model area (the sewer model's extent, with the "
    "pump stations also allowing for the search distance). A definition query on a layer always applies. Off: "
    "selections are ignored and the model area is read.")

_LOAD_CPS = ("Make a load on the upstream node of the nearest sewer for each connection point, at the model's ADWF "
             "per connection (Model Settings). Untick to import the network without connection point loads.")
_CP_RADIUS = ("Largest distance (m) from a connection point to its nearest sewer. Connection points further away "
              "are reported as unassigned and carry no load. Default 10 m.")
_SNAP = ("Distance (m) within which a sewer end is connected to a chamber, connection point or another sewer end. "
         "Default 0.5 m; raise it if ends miss their chamber, lower it if separate ends are merged.")
_GRADE_SOURCE = ("'levels' (default): grade from the invert levels. 'field': grade from the grade field. Missing "
                 "inverts are estimated and reported either way; real values are never changed.")
_TEE_JOIN = ("A lone sewer end this close (m) to the middle of another sewer is treated as a T-junction and that "
             "sewer is split there. Default 0.5 m.")
_IMPORT_IS = ("Import inspection shaft (IS) sewers, the stubs with a free end and no upstream chamber. Off "
              "(default) leaves them out; IS-coded pipes connected at both ends are kept either way.")

_PS_SEARCH = ("How far (m) from a pump station point to look for the start of its pressure main. Default 30 m; "
              "raise it if the main starts further from the station point.")
_PS_SNAP = ("Pressure main segments are chained end to end when their ends are within this distance (m). "
            "Default 1 m.")
_PS_DISCHARGE = ("The far end of a pressure main joins a gravity node only if it is within this distance (m) of "
                 "it. Otherwise a new hanging junction is made at the end, to be connected by hand. Default 1 m; "
                 "raise it to allow looser joins.")
_PS_WET_WELL = ("The gravity sewer end at the pump station point becomes its wet well when within this distance "
                "(m). Further away, a new unconnected wet well node is made at the station point and the inlet "
                "sewer must be connected by hand. Default 1 m.")
_PS_INCLUDE_N = ("Also import pump stations and pressure mains with status N (not in use). Off (default): "
                 "only A (actual) features.")

_REGISTER = ("The pump station register workbook (.xlsx). Wet well floor and ground level, stop / start / "
             "overflow levels, wet well area, emergency storage and the design pump rate are read from its Level "
             "Settings, Civil and Motor and Pump Attributes sheets and matched on the pump station ID.")
_REGISTER_CONFIG = ("TOML template that maps the register's sheets and columns. Blank = the bundled "
                    "watercorp_pump_register.toml.")

_PS_SHARED = {
    "gpkg": _MODEL_EXISTING,
    "diameter_m": ("Wet well diameter (m). The area is calculated from it. Enter this or the area, not "
                   "conflicting values. Blank = leave the area as it is."),
    "area_m2": ("Wet well plan area (m2). Filled in from the model for the chosen station. Blank = unchanged."),
}

HELP: dict = {
    # ------------------------------------------------------------------ Model
    "NewModel": {
        "out_gpkg": "Path of the new GeoPackage (.gpkg is added if missing). The model is created in EPSG:7850 "
                    "(GDA2020 / MGA zone 50).",
        "add_to_map": _ADD_MAP,
        "overwrite": "Replace the GeoPackage if it already exists. Off (default): the tool stops instead.",
    },
    "AddModelToMap": {
        "gpkg": "The WWNet model GeoPackage (.gpkg) to add. Older models are upgraded.",
        "symbolize": "Apply the WWNet symbology to the layers. Untick to add plain layers.",
    },
    "ModelSettings": {
        "gpkg": _MODEL,
        "adwf_per_connection_lpd": ("Average dry weather flow per connection, L/day. Filled in from the model; "
                                    "blank or unchanged keeps the model's value."),
        "peaking_factor": ("Peaking factor: GSDF = ADWF x factor. Filled in from the model; blank or unchanged "
                           "keeps the model's value."),
        "default_profile": ("Diurnal profile used by node loads and sub-catchments that have none of their own. "
                            "'(none)' clears the default. The list shows the profiles stored in the model."),
    },
    "JoinDanglingEnds": {
        "gpkg": _MODEL_EXISTING,
        "max_distance": ("Largest distance (m) from a dangling downstream end to the sewer it is joined to. "
                         "Ends further away are listed as not joined. Default 5 m."),
        "preview": ("On (default): only report what would be joined. Untick to edit the GeoPackage; close its "
                    "attribute tables and remove its layers from the map first."),
    },
    # ------------------------------------------------------------------ Data
    "ImportNetworkData": {
        "ac_layer": ("Water Corporation sewer access chamber points. Fields are filled in from the Water "
                     "Corporation names when the layer is chosen."),
        "cp_layer": ("Water Corporation sewer connection points. Blank = no connection point loads are created."),
        "sewer_layer": "Water Corporation gravity sewer lines.",
        "model_gpkg": ("The new model GeoPackage (.gpkg). Everything is imported into it and it is added to the "
                       "map once at the end. If it exists, Overwrite the outputs of geoprocessing operations "
                       "must be on."),
        "use_selected": _USE_SEL_NETWORK,
        "ps_layer": ("Water Corporation sewer pump station points. Blank = no pump stations or pressure mains "
                     "are imported; give both layers or neither."),
        "main_layer": ("Water Corporation sewer pressure main lines. Blank = no pump stations or pressure mains "
                       "are imported; give both layers or neither."),
        "register": ("The pump station register workbook (.xlsx), imported last (after the wet wells exist). "
                     "Blank = skip. " + _REGISTER),
        "register_config": _REGISTER_CONFIG,
        "join_dangling": ("Join dangling downstream sewer ends to the nearest sewer within the join distance "
                          "after the pressure data is in. On by default."),
        "join_distance": "Largest distance (m) from a dangling end to the sewer it is joined to. Default 5 m.",
        "add_to_map": "Add the finished model to the active map once, at the end of the run.",
        "load_cps": _LOAD_CPS,
        "cp_radius": _CP_RADIUS,
        "snap": _SNAP,
        "grade_source": _GRADE_SOURCE,
        "tee_join": _TEE_JOIN,
        "import_is": _IMPORT_IS,
        "ps_search": _PS_SEARCH,
        "ps_snap": _PS_SNAP,
        "ps_discharge": _PS_DISCHARGE,
        "ps_wet_well": _PS_WET_WELL,
        "ps_include_n": _PS_INCLUDE_N,
        **{"f_" + k: v for k, v in SEWER_FIELDS.items()},
        **{"pf_" + k: v for k, v in PRESSURE_FIELDS.items()},
    },
    "ImportSewerData": {
        "ac_layer": ("Water Corporation sewer access chamber points. Fields are filled in from the Water "
                     "Corporation names when the layer is chosen."),
        "cp_layer": "Water Corporation sewer connection points. Blank = no connection point loads are created.",
        "sewer_layer": "Water Corporation gravity sewer lines.",
        "out_gpkg": ("The new model GeoPackage (.gpkg), EPSG:7850. If it exists, Overwrite the outputs of "
                     "geoprocessing operations must be on."),
        "use_selected": _USE_SEL_SEWER,
        "add_to_map": _ADD_MAP,
        "load_cps": _LOAD_CPS,
        "cp_radius": _CP_RADIUS,
        "snap": _SNAP,
        "grade_source": _GRADE_SOURCE,
        "tee_join": _TEE_JOIN,
        "import_is": _IMPORT_IS,
        **{"f_" + k: v for k, v in SEWER_FIELDS.items()},
    },
    "ImportPressureData": {
        "gpkg": ("The existing WWNet model GeoPackage (.gpkg) made by Import Sewer Data. Blank = the model shown "
                 "in the active map."),
        "ps_layer": "Water Corporation sewer pump station points.",
        "main_layer": "Water Corporation sewer pressure main lines.",
        "use_selected": _USE_SEL_PRESSURE,
        "add_to_map": "Add or refresh the pump station and rising main layers in the active map.",
        "search": _PS_SEARCH,
        "snap": _PS_SNAP,
        "discharge": _PS_DISCHARGE,
        "wet_well": _PS_WET_WELL,
        "include_n": _PS_INCLUDE_N,
        **{"f_" + k: v for k, v in PRESSURE_FIELDS.items()},
    },
    "SetPumpStationData": {
        "gpkg": _MODEL_EXISTING,
        "station": ("The pump station to edit, as created by Import Pressure Data. Its current values are filled "
                    "in below."),
        "diameter_m": _PS_SHARED["diameter_m"],
        "area_m2": _PS_SHARED["area_m2"],
        "level_mode": ("'AHD' (default): levels below are m AHD. 'Depth above wet well invert': they are depths "
                       "above the wet well floor (the node invert, or the floor level entered here)."),
        "floor_level": ("Wet well floor level (m AHD). The wet well node's invert is the incoming sewer invert, "
                        "which can be above the real floor. When given, the levels are checked against it and the "
                        "node's invert is set to it. Blank = unchanged."),
        "stop_level": "Pump stop level. Must be above the wet well floor and below the start level. Blank = unchanged.",
        "start_level": ("Pump start level. At least 0.1 m above the stop level (under 0.3 m warns of short "
                        "cycling) and below the overflow level. Blank = unchanged."),
        "overflow_level": "Wet well overflow level, above the start level. Blank = unchanged.",
        "emergency_m3": "Emergency storage volume (m3), not negative. Blank = unchanged.",
        "n_duty": "Number of duty pumps, at least 1. Used when the station's pumps are replaced.",
        "n_assist": "Number of assist pumps. Used when the station's pumps are replaced.",
        "n_standby": "Number of standby pumps. Used when the station's pumps are replaced.",
        "duty_rate": ("Duty pump rate (L/s), used for a fixed-rate pump when there is no curve. If neither a "
                      "curve nor a rate is given, an ideal pump is used and the tool warns."),
        "pump_curve": ("Pump curve pasted from the data sheet, Excel or InfoWorks ICM: one point per line, flow "
                       "and head separated by a tab, comma, semicolon or space. Header lines are ignored. Set "
                       "the column order and flow units below."),
        "curve_order": "Column order of the pasted curve: flow then head, or head then flow.",
        "flow_units": "Flow units of the pasted curve: L/s, m3/h or m3/s. Head is in m.",
        "speed_pct": "Pump speed as a percentage of the curve speed (affinity laws). Default 100.",
        "source_note": "Free text recorded in the station's notes with today's date, e.g. the data sheet and revision.",
        "replace_pumps": ("On (default): the station's pumps are replaced by the duty / assist / standby counts "
                          "and the curve or rate given. Off: only the wet well data is changed and a curve is "
                          "ignored."),
    },
    "SetPumpRunHours": {
        "gpkg": _MODEL_EXISTING,
        "station": ("The pump station, by its model ID (the SAP ID, or WW_<id> for a station without one). If it "
                    "already has an entry, its hours, rate and notes are filled in below."),
        "hours": ("Measured pump run hours per day on a typical dry day (above 0, at most 24), e.g. the median of "
                  "SCADA daily run hours over a dry summer period, all pumps of the station added together. The "
                  "diurnal pattern does not matter: over a day, hours x pump rate = the inflow volume."),
        "rate": ("Measured duty pump rate (L/s), e.g. from a rising main flow meter or a drawdown test. Blank = "
                 "the model's duty rate (the register's design flow). The flow factor is only as good as this "
                 "rate: a pump delivering below its design flow makes the factor read low."),
        "notes": "Free text kept with the entry, e.g. the period and source of the hours.",
        "remove": "Delete this station's entry (hours, rate and notes) instead of saving it.",
    },
    "ImportPumpStationData": {
        "gpkg": _MODEL_EXISTING,
        "register": _REGISTER,
        "config": _REGISTER_CONFIG,
        "preview": "Check the register and report the matches without writing to the model.",
    },
    "CalculateExistingDemand": {
        "gpkg": ("The existing WWNet model GeoPackage (.gpkg), with sewers imported. Blank = the model shown in "
                 "the active map."),
        "zones_layer": ("Local Planning Scheme zones and reserves (DPLH-071) polygons. Each is classified from its "
                        "zone text (residential, commercial, industrial, hotel / motel, or no flow)."),
        "zone_field": "Zone text field of the zones layer. Filled in from the layer's field names.",
        "rcodes_layer": ("Local Planning Scheme R-Codes (DPLH-070) polygons. Blank = every residential zone is "
                         "loaded as R15."),
        "rcode_field": "R-code field of the R-Codes layer. Filled in from the layer's field names.",
        "split_code": ("For split R-codes such as R20/40, the density to use: the lower code (as built) or the "
                       "higher code (as permitted)."),
        "use_selected": ("On (default): selected zone polygons only; with nothing selected, the polygons within "
                         "the model area. Off: selections are ignored."),
        "preview": "Report the loading without writing it to the model.",
        "add_to_map": "Add or refresh the Land use loading, Land use sub-catchments and Issues layers in the active map.",
        "max_distance": ("Largest distance (m) from a zone to a model sewer. Area further away is not loaded. "
                         "Default 150 m."),
        "ground": "DS 50 ground condition for the flow rates: dry ground (default) or wet ground (high groundwater).",
        "region": ("DS 50 region for the flow rates: south of 26 degrees S (Table 4.1), north of it (Table 4.2), "
                   "or chosen from the model's location (default)."),
        "replace_cp": ("Remove the connection point loads made by Import Sewer Data when writing the land use "
                       "loading, so flow is not counted twice. On by default; re-run Import Network Data to get "
                       "them back."),
        "config": "TOML with the zone classification rules. Blank = the bundled dplh_land_use.toml.",
        "polygon_cell": ("Grid cell (m) used to draw one polygon per loaded node: the land loaded onto it, for the "
                         "Land use sub-catchments layer and the ICM sub-catchment boundaries. Display only: loads "
                         "and areas do not change. Default 5 m; 0 = no polygons."),
        "polygon_gap": ("Gaps up to twice this width (m) between a node's loaded land, such as road reserves, are "
                        "split between the polygons either side so they join up. Default 10 m (roads up to 20 m); "
                        "0 = no gap fill."),
    },
    "ImportDiurnalProfile": {
        "gpkg": _MODEL,
        "profile_id": "Id to store the profile under. Importing an existing id replaces that profile.",
        "csv": ("CSV or TXT file of time (hh:mm or minutes) and factor, any interval, header optional. Blank = use "
                "the pasted text."),
        "description": "Optional description stored with the profile.",
        "set_default": "Make this the model's default diurnal profile. On by default.",
        "normalise": ("Scale the factors to a mean of 1. Off (default): the mean factor is reported and a "
                      "warning is given if it is not 1, but the values are not changed."),
        "pasted": ("Profile text pasted from InfoWorks ICM (tab-separated Time and Factor). Used only when no "
                   "file is chosen."),
    },
    "AssignProfile": {
        "gpkg": _MODEL,
        "target": ("What to assign the profile to: the node loads of the selected nodes, the selected node loads "
                   "or sub-catchments (selected in the map), or all node loads or all sub-catchments."),
        "profile": "Profile to assign. '(model default)' clears the assignment so the default profile applies.",
    },
    "ExportToICM": {
        "gpkg": _MODEL,
        "out_folder": ("Folder for the ICM Exchange folder, geodatabase, CSV files, connectivity report and import "
                       "notes. Created if missing."),
        "out_sr": "Coordinate system of the exported data. Match the ICM network it will be imported into.",
        "dem": ("DEM raster used to fill nodes with no surface level. Blank = leave them empty (reported). "
                "Not used by the connectivity report only option."),
        "gravity_only": ("Export gravity sewers only: wet wells become outfalls, and rising mains, pumps and "
                         "overflow pipes are left out."),
        "report_only": ("Write only the connectivity report CSV (sewers with no path to an outfall) and the "
                        "messages. No ICM files are written; runs in seconds."),
        "icm_method": ("How the network reaches ICM. ICM Exchange script (fast): tables and a Ruby "
                       "launcher that builds a new network with the ICM API; no geodatabase is written. ODIC (file "
                       "geodatabase): the geodatabase and CSV files for the Open Data Import Centre. Both: "
                       "everything."),
        "icm_database": ("The ICM database the launcher opens: a standalone .icmm path or a workgroup database. "
                         "Blank = set WWNET_DATABASE in the launcher before running. Not used by the ODIC method."),
        "icm_group": ("Model group the new network is created in (at the database root; created if missing). "
                      "Not used by the ODIC method."),
    },
    "ImportICMValidation": {
        "gpkg": _MODEL,
        "csv_path": ("The <name>_ICM_validation.csv written by the ICM Exchange script into the ICM Exchange "
                     "folder. Leave it in that folder: hw_conduit.tsv and hw_pump.tsv next to it map ICM link ids "
                     "back to the model's sewers, rising mains and pumps."),
        "preview": ("Read the file and report how many messages would be placed, and which ICM objects are not in "
                    "the model, without writing to the model."),
        "show_layer": "Add the Issues layer to the active map.",
    },
    # ------------------------------------------------------------------ Analysis
    "CheckModel": {
        "gpkg": _MODEL,
        "show_layer": "Add the Issues layer to the active map.",
    },
    "RunDesign": {
        "gpkg": _MODEL,
        "show_layer": "Show the Design results layer in the active map.",
        "select_failed": "Select the conduits that failed a DS 50 check on the Design results layer.",
    },
    "RunSimulation": {
        "gpkg": _MODEL,
        "label": "Name stored with the run, to find it later in Show / Compare Simulation Runs. Optional.",
        "duration_h": "Total simulated time (h), including the warm-up. Default 48.",
        "warmup_h": "Warm-up period (h) at the start, before results are reported. Default 24.",
        "flow_scale": "Multiplier applied to all inflows, e.g. 1.2 for 20 percent more flow. Default 1.",
        "series_selected": ("Also store flow and depth time series for the conduits selected in the map, for Plot "
                            "Hydrograph. The five conduits nearest the outlet are always stored."),
        "show_layer": "Show the Simulation results layers in the active map.",
        "roughness": ("'ks' (default): Colebrook-White roughness per conduit (blank = the ruleset value). "
                      "'manning': one Manning n for every conduit."),
        "manning_n": "Manning n used when roughness is 'manning'. Default 0.013.",
        "export_inp": "Also write the SWMM input file (.inp) used for the run. Optional.",
    },
    "Trace": {
        "gpkg": _MODEL,
        "start": ("Node or conduit id to trace from. Blank = the conduit or node selected in the map."),
        "direction": "Trace upstream (default), downstream, or both.",
        "select": "Select the traced nodes and conduits on the map.",
    },
    "CalibratePumpRunTimes": {
        "gpkg": _MODEL,
        "preview": "Report every station without writing the Pump station calibration table.",
        "show_layer": "Show the Pump station calibration layer (stations coloured by flow factor) in the active map.",
        "factor_min": ("Flow factors below this are flagged (default 0.6): usually a data problem (pump rate, wet "
                       "well match, overflow or bypass) rather than a per capita flow."),
        "factor_max": "Flow factors above this are flagged (default 1.5).",
    },
    # ------------------------------------------------------------------ Results
    "ShowSimulationRun": {
        "gpkg": _MODEL,
        "run": "Stored run to show (the latest 10 are kept). Defaults to the newest.",
        "show_layer": "Show the Simulation results layers in the active map.",
    },
    "CompareSimulationRuns": {
        "gpkg": _MODEL,
        "run_a": "Baseline run. Differences are B minus A.",
        "run_b": "Run to compare with the baseline. Defaults to the newest run.",
        "show_layer": "Show the Simulation comparison layer in the active map.",
    },
    "PlotHydrograph": {
        "gpkg": _MODEL,
        "run": "Stored run to read the time series from. Defaults to the newest.",
        "ids": ("Conduits with a stored series in the run. Blank = all of them. A series is stored for the five "
                "conduits nearest the outlet and the conduits selected when the run was made."),
        "out_csv": "Also write the series to a CSV file. Optional.",
        "chart": "Create a line chart of flow against time (best effort).",
    },
    # ------------------------------------------------------------------ Calculators
    "PipeCapacity": {
        "dn": "Nominal diameter (mm). Any DN; the DS 50 checks apply to DN150 to DN600 only.",
        "grade": "Grade as 1 in x (x = 300 is 1 in 300).",
        "ks": "Colebrook-White roughness (mm). Default 1.0; blank uses the ruleset value.",
        "flow": ("Design flow (L/s). Blank = full-bore capacity only. When given, the depth at that flow and the "
                 "DS 50 checks are reported."),
    },
    # ------------------------------------------------------------------ Setup
    "SelfTest": {
        "include_map": ("Also run the steps that add and remove layers in the active map. Off (default): only "
                        "tools that do not touch the map."),
        "out_folder": "Folder for the report file. Blank = a temporary folder.",
    },
    "UpdateWWNet": {
        "zip_file": ("The downloaded update zip (the wwnet-arcgis-update artifact). Python files are replaced "
                     "in place; engine binaries need the full bundle."),
    },
}


# ---- tool classes (parsed, not imported) ------------------------------------------------------------------
def tool_classes(pyt_path) -> list:
    """[{"name", "label", "description"}] for each class of the .pyt with a string ``label`` class attribute.
    The .pyt is parsed with ast only (no import, no arcpy)."""
    tree = ast.parse(Path(pyt_path).read_text(encoding="utf-8"))
    out = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        attrs = {}
        for st in node.body:
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) \
                    and st.targets[0].id in ("label", "description"):
                try:
                    v = ast.literal_eval(st.value)
                except ValueError:
                    continue
                if isinstance(v, str):
                    attrs[st.targets[0].id] = v
        if attrs.get("label"):
            out.append({"name": node.name, "label": attrs["label"], "description": attrs.get("description", "")})
    return out


# ---- XML ----------------------------------------------------------------------------------------------------
def _html(text: str) -> str:
    """Pro's help markup for plain text: one <P><SPAN> per blank-line separated paragraph."""
    paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", str(text).strip())]
    body = "".join(f"<P><SPAN>{escape(p)}</SPAN></P>" for p in paras if p)
    return f'<DIV STYLE="text-align:Left;">{body}</DIV>'


def metadata_xml(tool: dict, params_help: dict) -> bytes:
    """The .pyt.xml metadata of one tool: parameter dialog references plus the tool summary (UTF-8, with an
    XML declaration). Text is escaped by ElementTree, so the HTML is stored as escaped text as Pro writes it."""
    root = ET.Element("metadata", {"xml:lang": "en"})
    esri = ET.SubElement(root, "Esri")
    ET.SubElement(esri, "ArcGISFormat").text = "1.0"
    ET.SubElement(esri, "SyncOnce").text = "TRUE"
    t = ET.SubElement(root, "tool", {"name": tool["name"], "displayname": tool["label"],
                                     "toolboxalias": TOOLBOX_ALIAS, "xmlns": ""})
    params = ET.SubElement(t, "parameters")
    for name, text in params_help.items():
        p = ET.SubElement(params, "param", {"name": name, "expression": name})
        ET.SubElement(p, "dialogReference").text = _html(text)
    desc = tool.get("description", "")
    ET.SubElement(t, "summary").text = _html(desc)
    di = ET.SubElement(root, "dataIdInfo")
    ET.SubElement(ET.SubElement(di, "idCitation"), "resTitle").text = tool["label"]
    ET.SubElement(di, "idPurp").text = desc
    fmt = ET.SubElement(ET.SubElement(ET.SubElement(root, "distInfo"), "distributor"), "distorFormat")
    ET.SubElement(fmt, "formatName").text = "ArcToolbox Tool"
    ET.SubElement(ET.SubElement(root, "mdHrLv"), "ScopeCd", {"value": "005"})
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def metadata_files(pyt_path) -> dict:
    """{"WWNet.<Class>.pyt.xml": bytes} for every tool class of the .pyt that has an entry in HELP."""
    out = {}
    for tool in tool_classes(pyt_path):
        if tool["name"] in HELP:
            out[f"{TOOLBOX_STEM}.{tool['name']}.pyt.xml"] = metadata_xml(tool, HELP[tool["name"]])
    return out
