"""Processing algorithm: export a concept model to an ICM Ruby script package (``core.icm_ruby``)."""
from __future__ import annotations

from qgis.core import (QgsProcessingAlgorithm, QgsProcessingException, QgsProcessingParameterFile,
                       QgsProcessingParameterFolderDestination, QgsProcessingParameterNumber,
                       QgsProcessingParameterString)


class ExportIcmRubyAlgorithm(QgsProcessingAlgorithm):
    INPUT = "INPUT"
    SCENARIO = "SCENARIO"
    PER_CAPITA = "PER_CAPITA"
    OUTPUT_FOLDER = "OUTPUT_FOLDER"

    def createInstance(self):  # noqa: N802
        return ExportIcmRubyAlgorithm()

    def name(self):
        return "export_icm_ruby"

    def displayName(self):  # noqa: N802
        return "Export to ICM (Ruby script)"

    def group(self):
        return "Concept planning"

    def groupId(self):  # noqa: N802
        return "concept"

    def shortHelpString(self):  # noqa: N802
        return ("Writes a package of data files and an ICM Ruby script from a concept model (the GeoPackage made by "
                "Plan concept network). In InfoWorks ICM run the script on an open network; it creates the proposed "
                "nodes, conduits, pump stations and subcatchments in the scenario named below and connects to the "
                "existing outlet chamber. Per capita flow (L/person/day) converts the design flows to a population.")

    def initAlgorithm(self, config=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterFile(self.INPUT, "Concept model (GeoPackage)", extension="gpkg"))
        self.addParameter(QgsProcessingParameterString(self.SCENARIO, "ICM scenario name", defaultValue="Concept"))
        self.addParameter(QgsProcessingParameterNumber(
            self.PER_CAPITA, "Per capita flow (L/person/day)", QgsProcessingParameterNumber.Double, 180.0,
            minValue=1.0))
        self.addParameter(QgsProcessingParameterFolderDestination(self.OUTPUT_FOLDER, "Output folder"))

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        from ..core import icm_ruby
        gpkg = self.parameterAsFile(parameters, self.INPUT, context)
        folder = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        scenario = self.parameterAsString(parameters, self.SCENARIO, context) or "Concept"
        try:
            res = icm_ruby.write_package(gpkg, folder, scenario=scenario,
                                         per_capita_lpd=self.parameterAsDouble(parameters, self.PER_CAPITA, context))
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            raise QgsProcessingException(str(exc)) from exc
        feedback.pushInfo(f"Written to {res['folder']}")
        for f in res.get("files", []):
            feedback.pushInfo(f"  {f}")
        if res.get("counts"):
            feedback.pushInfo("Counts: " + ", ".join(f"{k} {v}" for k, v in res["counts"].items()))
        for w in res.get("warnings", []):
            feedback.pushWarning(str(w))
        feedback.pushInfo("Next: in ICM open the target network, run the Ruby script from this folder (keep the "
                          "data files beside it), then check the nodes, conduits and pump stations it created.")
        return {self.OUTPUT_FOLDER: res["folder"]}
