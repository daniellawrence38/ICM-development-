"""Processing algorithm: plan a concept sewer network (QGIS only; the planning itself is ``core.plan_concept``)."""
from __future__ import annotations

from qgis.core import (QgsProcessing, QgsProcessingAlgorithm, QgsProcessingException,
                       QgsProcessingParameterDefinition, QgsProcessingParameterEnum, QgsProcessingParameterFeatureSource,
                       QgsProcessingParameterField, QgsProcessingParameterFileDestination,
                       QgsProcessingParameterMultipleLayers, QgsProcessingParameterNumber,
                       QgsProcessingParameterRasterLayer, QgsProcessingParameterString, QgsRectangle)

from ..core import plan_concept
from ..core.plan_types import Outlet, PlanInputs, PlanParams
from . import qgis_io

GROUNDS = ("dry", "wet")
REGIONS = ("auto", "south", "north")
SPLITS = ("lower", "higher")


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def _bbox(polys):
    xs = [x for poly in polys for ring in poly for x, _y in ring]
    ys = [y for poly in polys for ring in poly for _x, y in ring]
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


class PlanConceptNetworkAlgorithm(QgsProcessingAlgorithm):
    LANDUSE = "LANDUSE"
    ZONE_FIELD = "ZONE_FIELD"
    RCODE_FIELD = "RCODE_FIELD"
    BOUNDARY = "BOUNDARY"
    DEM = "DEM"
    OUTLETS = "OUTLETS"
    OUTLET_ID_FIELD = "OUTLET_ID_FIELD"
    OUTLET_INVERT_FIELD = "OUTLET_INVERT_FIELD"
    EXCLUDE = "EXCLUDE"
    AVOID = "AVOID"
    AVOID_FACTOR = "AVOID_FACTOR"
    GRID_SPACING = "GRID_SPACING"
    MAX_DEPTH = "MAX_DEPTH"
    MIN_COVER = "MIN_COVER"
    GROUND = "GROUND"
    REGION = "REGION"
    SPLIT_CODE = "SPLIT_CODE"
    PS_STARTS = "PS_STARTS"
    PS_DEPTH = "PS_DEPTH"
    RM_VELOCITY = "RM_VELOCITY"
    NODE_PREFIX = "NODE_PREFIX"
    MAX_ITERATIONS = "MAX_ITERATIONS"
    CATCHMENT_CELL = "CATCHMENT_CELL"
    TIME_LIMIT = "TIME_LIMIT"
    OUTPUT = "OUTPUT"

    def __init__(self):
        super().__init__()
        self._out_path = None

    def createInstance(self):  # noqa: N802
        return PlanConceptNetworkAlgorithm()

    def name(self):
        return "plan_concept_network"

    def displayName(self):  # noqa: N802
        return "Plan concept network"

    def group(self):
        return "Concept planning"

    def groupId(self):  # noqa: N802
        return "concept"

    def shortHelpString(self):  # noqa: N802
        return (
            "Plans a concept (planning level) gravity sewer scheme for proposed land use, to DS 50 loading and "
            "sizing, and writes it as a WWNet GeoPackage.\n\n"
            "Inputs: proposed land use polygons (a zone text field, matched by the DPLH zone rules, and an optional "
            "R-code field), a DEM in EPSG:7850 (GDA2020 / MGA zone 50; reproject with Raster > Projections > Warp "
            "if needed), and one or more outlet points. An outlet with an id in the id field is treated as an "
            "existing chamber (its id is kept and the ICM export connects to it); a blank id makes a free outlet "
            "OUT1, OUT2 ... The invert field (m AHD) is optional: without it the shallowest feasible invert is used. "
            "Exclude layers are no-go areas (e.g. conservation wetlands); Avoid layers can be crossed but their "
            "length counts Avoid factor times in the routing.\n\n"
            "Depth limit: sewers are designed to keep inverts no deeper than Maximum invert depth below the DEM; "
            "where that cannot be met, or where land cannot drain by gravity to an outlet, the planner adds lift or "
            "low point pump stations, with rising mains and wet wells sized from the duty flow.\n\n"
            "Outputs (added to the project): wwn_nodes, wwn_conduits, wwn_pump_stations, wwn_rising_mains, "
            "wwn_issues, wwn_plan_catchments (the area drained to each outlet / pump station), "
            "wwn_land_use_catchments (the area loaded at each proposed access chamber), wwn_plan_grid (candidate "
            "grid, hidden), wwn_land_use (land use review, hidden) and wwn_plan_runs (run summary, hidden).")

    def initAlgorithm(self, config=None):  # noqa: N802
        P = QgsProcessingParameterDefinition
        N = QgsProcessingParameterNumber
        poly = [QgsProcessing.TypeVectorPolygon]
        self.addParameter(QgsProcessingParameterFeatureSource(self.LANDUSE, "Proposed land use (polygons)", poly))
        self.addParameter(QgsProcessingParameterField(
            self.ZONE_FIELD, "Zone field (text matched by the zone rules)", parentLayerParameterName=self.LANDUSE,
            type=QgsProcessingParameterField.Any))
        self.addParameter(QgsProcessingParameterField(
            self.RCODE_FIELD, "R-code field (R20, R30 ...)", parentLayerParameterName=self.LANDUSE,
            type=QgsProcessingParameterField.Any, optional=True))
        self.addParameter(QgsProcessingParameterFeatureSource(
            self.BOUNDARY, "Study area boundary (default: the land use extent)", poly, optional=True))
        self.addParameter(QgsProcessingParameterRasterLayer(self.DEM, "DEM (EPSG:7850, m AHD)"))
        self.addParameter(QgsProcessingParameterFeatureSource(
            self.OUTLETS, "Outlets (points)", [QgsProcessing.TypeVectorPoint]))
        self.addParameter(QgsProcessingParameterField(
            self.OUTLET_ID_FIELD, "Outlet id field (an id marks an existing chamber; blank = new outlet)",
            parentLayerParameterName=self.OUTLETS, type=QgsProcessingParameterField.Any, optional=True))
        self.addParameter(QgsProcessingParameterField(
            self.OUTLET_INVERT_FIELD, "Outlet invert field (m AHD)", parentLayerParameterName=self.OUTLETS,
            type=QgsProcessingParameterField.Numeric, optional=True))
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.EXCLUDE, "Exclude (no-go) polygon layers", QgsProcessing.TypeVectorPolygon, optional=True))
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.AVOID, "Avoid polygon layers", QgsProcessing.TypeVectorPolygon, optional=True))
        self.addParameter(N(self.AVOID_FACTOR, "Avoid factor (length multiplier)", N.Double, 3.0, minValue=1.0))
        self.addParameter(N(self.GRID_SPACING, "Grid spacing (m)", N.Double, 100.0, minValue=20.0))
        self.addParameter(N(self.MAX_DEPTH, "Maximum invert depth (m)", N.Double, 6.0, minValue=1.5))
        self.addParameter(N(self.MIN_COVER, "Minimum cover (m)", N.Double, 1.2, minValue=0.3))
        self.addParameter(QgsProcessingParameterEnum(self.GROUND, "Ground", list(GROUNDS), defaultValue=0))
        self.addParameter(QgsProcessingParameterEnum(
            self.REGION, "Region (DS 50 south / north of 26 deg S)", list(REGIONS), defaultValue=0))
        self.addParameter(QgsProcessingParameterEnum(
            self.SPLIT_CODE, "Split R-codes (R20/40) use the", list(SPLITS), defaultValue=0))

        def adv(p):
            p.setFlags(p.flags() | P.FlagAdvanced)
            self.addParameter(p)

        adv(N(self.PS_STARTS, "Pump station starts per hour", N.Double, 10.0, minValue=1.0))
        adv(N(self.PS_DEPTH, "Pump station active depth (m)", N.Double, 1.0, minValue=0.3))
        adv(N(self.RM_VELOCITY, "Rising main maximum velocity (m/s)", N.Double, 1.5, minValue=0.8))
        adv(QgsProcessingParameterString(self.NODE_PREFIX, "Node id prefix", defaultValue="CP"))
        adv(N(self.MAX_ITERATIONS, "Maximum route / design iterations", N.Integer, 4, minValue=1, maxValue=12))
        adv(N(self.CATCHMENT_CELL, "Catchment polygon cell (m)", N.Double, 10.0, minValue=2.0))
        adv(N(self.TIME_LIMIT, "Time limit (s)", N.Double, 600.0, minValue=10.0))
        self.addParameter(QgsProcessingParameterFileDestination(
            self.OUTPUT, "Concept model (GeoPackage)", "GeoPackage (*.gpkg)"))

    # ------------------------------------------------------------------
    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        lu_src = self.parameterAsSource(parameters, self.LANDUSE, context)
        if lu_src is None:
            raise QgsProcessingException(self.invalidSourceError(parameters, self.LANDUSE))
        zone_f = self.parameterAsString(parameters, self.ZONE_FIELD, context)
        rcode_f = self.parameterAsString(parameters, self.RCODE_FIELD, context)
        spacing = self.parameterAsDouble(parameters, self.GRID_SPACING, context)

        feedback.pushInfo("Reading land use ...")
        zones, rcodes = [], []
        for ent in qgis_io.read_polygons(lu_src, [zone_f, rcode_f], context, feedback=feedback):
            for k, poly in enumerate(ent["polys"]):
                pid = f"{ent['fid']}" if len(ent["polys"]) == 1 else f"{ent['fid']}_{k + 1}"
                zones.append({"id": pid, "zone": _text(ent["attrs"].get(zone_f)), "rings": poly})
                rcodes.append({"id": pid, "rcode": _text(ent["attrs"].get(rcode_f)) if rcode_f else "",
                               "rings": poly})
        if not zones:
            raise QgsProcessingException("The land use layer has no polygons.")

        boundary = []
        b_src = self.parameterAsSource(parameters, self.BOUNDARY, context)
        if b_src is not None:
            for ent in qgis_io.read_polygons(b_src, [], context, feedback=feedback):
                boundary.extend(ent["polys"])
        bb = _bbox(boundary or [z["rings"] for z in zones])
        pad = 3.0 * spacing
        extent = QgsRectangle(bb[0] - pad, bb[1] - pad, bb[2] + pad, bb[3] + pad)

        dem_layer = self.parameterAsRasterLayer(parameters, self.DEM, context)
        dem = qgis_io.read_dem(dem_layer, extent, feedback=feedback)

        o_src = self.parameterAsSource(parameters, self.OUTLETS, context)
        id_f = self.parameterAsString(parameters, self.OUTLET_ID_FIELD, context)
        inv_f = self.parameterAsString(parameters, self.OUTLET_INVERT_FIELD, context)
        outlets = []
        for p in qgis_io.read_points(o_src, [id_f, inv_f], context):
            given = _text(p["attrs"].get(id_f)) if id_f else ""
            inv = p["attrs"].get(inv_f) if inv_f else None
            try:
                inv = None if inv is None or _text(inv) == "" else float(inv)
            except (TypeError, ValueError):
                inv = None
            outlets.append(Outlet(given or f"OUT{len(outlets) + 1}", p["x"], p["y"], inv, existing=bool(given)))
        if not outlets:
            raise QgsProcessingException("Add at least one outlet point.")

        exclude = []
        for lyr in self.parameterAsLayerList(parameters, self.EXCLUDE, context) or []:
            for ent in qgis_io.read_polygons(lyr, [], context, feedback=feedback):
                exclude.extend({"name": lyr.name(), "rings": poly} for poly in ent["polys"])
        factor = self.parameterAsDouble(parameters, self.AVOID_FACTOR, context)
        avoid = []
        for lyr in self.parameterAsLayerList(parameters, self.AVOID, context) or []:
            for ent in qgis_io.read_polygons(lyr, [], context, feedback=feedback):
                avoid.extend({"name": lyr.name(), "rings": poly, "factor": factor} for poly in ent["polys"])

        region = REGIONS[self.parameterAsEnum(parameters, self.REGION, context)]
        params = PlanParams(
            grid_spacing_m=spacing,
            max_depth_m=self.parameterAsDouble(parameters, self.MAX_DEPTH, context),
            min_cover_m=self.parameterAsDouble(parameters, self.MIN_COVER, context),
            ground=GROUNDS[self.parameterAsEnum(parameters, self.GROUND, context)],
            region=None if region == "auto" else region,
            split_code=SPLITS[self.parameterAsEnum(parameters, self.SPLIT_CODE, context)],
            ps_starts_per_hour=self.parameterAsDouble(parameters, self.PS_STARTS, context),
            ps_active_depth_m=self.parameterAsDouble(parameters, self.PS_DEPTH, context),
            rm_max_velocity_mps=self.parameterAsDouble(parameters, self.RM_VELOCITY, context),
            node_prefix=self.parameterAsString(parameters, self.NODE_PREFIX, context) or "CP",
            max_iterations=self.parameterAsInt(parameters, self.MAX_ITERATIONS, context),
            catchment_cell_m=self.parameterAsDouble(parameters, self.CATCHMENT_CELL, context),
            time_limit_s=self.parameterAsDouble(parameters, self.TIME_LIMIT, context))
        inputs = PlanInputs(zones=zones, rcodes=rcodes, dem=dem, outlets=outlets, boundary=boundary,
                            exclude=exclude, avoid=avoid)

        out = self.parameterAsFileOutput(parameters, self.OUTPUT, context)
        try:
            res = plan_concept.run(inputs, params, out, log=feedback.pushInfo, cancelled=feedback.isCanceled)
        except plan_concept.Cancelled:
            feedback.pushInfo("Cancelled.")
            return {}
        except (ValueError, OSError, RuntimeError) as exc:
            raise QgsProcessingException(str(exc)) from exc
        for line in res.lines:
            feedback.pushInfo(str(line))
        warns = sum(1 for i in res.issues if i.get("severity") in ("warning", "error"))
        if warns:
            feedback.pushWarning(f"{warns} warning(s) / error(s) recorded in wwn_issues (source 'plan').")
        self._out_path = res.gpkg or out
        return {self.OUTPUT: self._out_path}

    def postProcessAlgorithm(self, context, feedback):  # noqa: N802
        path = self._out_path
        if path:
            try:
                from qgis.utils import iface

                from .. import layers
                layers.load_model(path, iface)
            except Exception as exc:  # noqa: BLE001 - the file is written; loading is a convenience
                feedback.reportError(f"The model was written to {path} but could not be loaded: {exc}")
        return {self.OUTPUT: path}
