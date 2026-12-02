"""Processing algorithm: write the synthetic concept demo data and load it."""
from __future__ import annotations

import os

from qgis.core import (QgsCoordinateReferenceSystem, QgsProcessingAlgorithm, QgsProcessingException,
                       QgsProcessingParameterFolderDestination, QgsProject, QgsRasterLayer, QgsVectorLayer)

from ..core import plan_demo

LAYERS = (("boundary", "concept_boundary", "v"), ("landuse", "concept_landuse", "v"),
          ("exclude", "concept_exclude", "v"), ("avoid", "concept_avoid", "v"),
          ("outlets", "concept_outlets", "v"), ("dem", "concept_dem", "r"))


class CreateConceptDemoAlgorithm(QgsProcessingAlgorithm):
    OUTPUT_FOLDER = "OUTPUT_FOLDER"

    def __init__(self):
        super().__init__()
        self._paths = None

    def createInstance(self):  # noqa: N802
        return CreateConceptDemoAlgorithm()

    def name(self):
        return "create_concept_demo"

    def displayName(self):  # noqa: N802
        return "Create concept demo data"

    def group(self):
        return "Concept planning"

    def groupId(self):  # noqa: N802
        return "concept"

    def shortHelpString(self):  # noqa: N802
        return ("Writes a synthetic 450 ha greenfield site (EPSG:7850) - DEM, boundary, land use, a wetland to "
                "exclude, a Bush Forever patch to avoid and an existing outlet chamber - and adds it to the project "
                "in a 'WWNet concept demo' group.\n\nThen run Plan concept network with: Land use = concept_landuse, "
                "Zone field = zone, R-code field = rcode, Boundary = concept_boundary, DEM = concept_dem, Outlets = "
                "concept_outlets, Outlet id field = outlet_id, Outlet invert field = invert, Exclude = "
                "concept_exclude, Avoid = concept_avoid. See concept_demo_README.txt in the output folder.")

    def initAlgorithm(self, config=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterFolderDestination(self.OUTPUT_FOLDER, "Output folder"))

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        folder = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        try:
            self._paths = plan_demo.write_demo(folder)
        except OSError as exc:
            raise QgsProcessingException(str(exc)) from exc
        for p in self._paths.values():
            feedback.pushInfo(p)
        return {self.OUTPUT_FOLDER: folder}

    def postProcessAlgorithm(self, context, feedback):  # noqa: N802
        if not self._paths:
            return {}
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        group = root.findGroup("WWNet concept demo") or root.insertGroup(0, "WWNet concept demo")
        for key, title, kind in LAYERS:
            path = self._paths.get(key)
            if not path or not os.path.exists(path):
                continue
            lyr = QgsRasterLayer(path, title) if kind == "r" else QgsVectorLayer(path, title, "ogr")
            if not lyr.isValid():
                feedback.reportError(f"Could not load {path}")
                continue
            if lyr.crs().authid() != "EPSG:7850":      # .prj / GeoJSON CRS not matched to its EPSG code
                lyr.setCrs(QgsCoordinateReferenceSystem("EPSG:7850"))
            project.addMapLayer(lyr, False)
            group.addLayer(lyr)
        return {self.OUTPUT_FOLDER: os.path.dirname(self._paths["dem"])}
