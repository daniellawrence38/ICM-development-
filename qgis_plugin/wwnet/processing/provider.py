"""The WWNet Processing provider."""
from __future__ import annotations

import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .alg_demo import CreateConceptDemoAlgorithm
from .alg_export_ruby import ExportIcmRubyAlgorithm
from .alg_plan import PlanConceptNetworkAlgorithm


class WWNetProvider(QgsProcessingProvider):
    def loadAlgorithms(self):  # noqa: N802
        for alg in (PlanConceptNetworkAlgorithm(), ExportIcmRubyAlgorithm(), CreateConceptDemoAlgorithm()):
            self.addAlgorithm(alg)

    def id(self):
        return "wwnet"

    def name(self):
        return "WWNet"

    def longName(self):  # noqa: N802
        return "WWNet wastewater network design"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(os.path.dirname(__file__)), "icon.svg"))
