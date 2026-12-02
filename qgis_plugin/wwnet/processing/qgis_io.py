"""QGIS <-> core helpers for the concept planning algorithms (QGIS only; the logic stays in ``core``)."""
from __future__ import annotations

import math
import struct

from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCoordinateTransformContext,
                       QgsFeatureRequest, QgsGeometry, QgsProcessingException, QgsRectangle, QgsWkbTypes)

from ..core import raster

EPSG = "EPSG:7850"


def crs7850():
    return QgsCoordinateReferenceSystem(EPSG)


def polygon_rings(geom) -> list:
    """QgsGeometry (polygon or multipolygon) -> list of polygons, each a list of rings [(x, y), ...]."""
    if geom is None or geom.isNull() or geom.isEmpty():
        return []
    if geom.type() != QgsWkbTypes.PolygonGeometry:
        return []
    g = QgsGeometry(geom)
    if g.constGet().hasCurvedSegments():
        g.convertToStraightSegment()
    polys = g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
    out = []
    for poly in polys:
        rings = [[(p.x(), p.y()) for p in ring] for ring in poly if len(ring) >= 3]
        if rings:
            out.append(rings)
    return out


def _request(crs, context):
    req = QgsFeatureRequest()
    req.setDestinationCrs(crs, context.transformContext())
    return req


def read_polygons(source, fields, context, crs=None, feedback=None) -> list:
    """Features of a polygon source/layer (reprojected to EPSG:7850) -> [{'fid', 'attrs': {field: value}, 'polys':
    [polygon]}]; a multipolygon feature gives one entry with several polygons. ``fields`` are attribute names."""
    crs = crs or crs7850()
    fields = [f for f in (fields or []) if f]
    out = []
    for feat in source.getFeatures(_request(crs, context)):
        if feedback is not None and feedback.isCanceled():
            break
        polys = polygon_rings(feat.geometry())
        if not polys:
            continue
        attrs = {}
        for f in fields:
            v = feat[f]
            attrs[f] = None if v is None or (hasattr(v, "isNull") and v.isNull()) else v
        out.append({"fid": feat.id(), "attrs": attrs, "polys": polys})
    return out


def read_points(source, fields, context, crs=None) -> list:
    """Point source -> [{'fid', 'x', 'y', 'attrs'}] in EPSG:7850 (multipoints give one entry per part)."""
    crs = crs or crs7850()
    fields = [f for f in (fields or []) if f]
    out = []
    for feat in source.getFeatures(_request(crs, context)):
        g = feat.geometry()
        if g is None or g.isNull() or g.isEmpty():
            continue
        pts = g.asMultiPoint() if g.isMultipart() else [g.asPoint()]
        attrs = {}
        for f in fields:
            v = feat[f]
            attrs[f] = None if v is None or (hasattr(v, "isNull") and v.isNull()) else v
        for p in pts:
            out.append({"fid": feat.id(), "x": p.x(), "y": p.y(), "attrs": attrs})
    return out


_FMT = {"Byte": ("B", 1), "Int16": ("h", 2), "UInt16": ("H", 2), "Int32": ("i", 4), "UInt32": ("I", 4),
        "Float32": ("f", 4), "Float64": ("d", 8)}


#: Qgis.DataType integer values (for builds that expose the enum as a plain int)
_DT_INT = {1: "Byte", 2: "UInt16", 3: "Int16", 4: "UInt32", 5: "Int32", 6: "Float32", 7: "Float64"}


def _type_name(dt) -> str:
    n = getattr(dt, "name", None)
    if isinstance(n, str) and n:
        return n
    try:
        return _DT_INT[int(dt)]
    except (TypeError, ValueError, KeyError):
        return str(dt).rsplit(".", 1)[-1]


def block_values(block, dt_name: str, count: int) -> list:
    """Block bytes -> list of floats (None = no data), honouring the block's no-data value."""
    fmt = _FMT.get(dt_name)
    if fmt is None:
        raise QgsProcessingException(f"Unsupported DEM data type {dt_name}; use Float32, Float64, Int16 or Int32.")
    raw = bytes(block.data())
    code, size = fmt
    if len(raw) < count * size:
        raise QgsProcessingException("The DEM block returned fewer values than expected.")
    try:
        import numpy as np
        arr = np.frombuffer(raw[:count * size], dtype=np.dtype(code).newbyteorder("=")).astype("float64")
        bad = ~np.isfinite(arr)
        if block.hasNoDataValue():
            bad |= arr == block.noDataValue()
        arr[bad] = np.nan
        return arr
    except ImportError:   # QGIS ships numpy; this keeps the helper usable without it
        vals = struct.unpack(f"={count}{code}", raw[:count * size])
        nd = block.noDataValue() if block.hasNoDataValue() else None
        return [None if (v != v or math.isinf(v) or (nd is not None and v == nd)) else float(v) for v in vals]


def is_7850(crs, extent=None) -> bool:
    """EPSG:7850 by its code, or a CRS read from a .prj / WKT that maps onto EPSG:7850 at the identity (< 1 cm)."""
    if crs is None or not crs.isValid():
        return False
    if crs.authid() == EPSG:
        return True
    try:
        tr = QgsCoordinateTransform(crs, crs7850(), QgsCoordinateTransformContext())
        c = extent.center() if extent is not None and not extent.isEmpty() else None
        if c is None:
            return False
        p = tr.transform(c)
        return abs(p.x() - c.x()) < 0.01 and abs(p.y() - c.y()) < 0.01
    except Exception:  # noqa: BLE001 - an impossible transform means "not EPSG:7850"
        return False


def read_dem(layer, extent, max_cells: int = 4_000_000, feedback=None) -> raster.Raster:
    """Raster layer (must be EPSG:7850) -> ``raster.Raster`` over ``extent`` (a QgsRectangle in EPSG:7850), resampled
    to at most ``max_cells`` cells (nearest, by the provider)."""
    if not is_7850(layer.crs(), layer.extent()):
        raise QgsProcessingException(
            f"The DEM is in {layer.crs().authid() or 'an unknown CRS'}; it must be EPSG:7850 (GDA2020 / MGA zone 50). "
            "Reproject it with Raster > Projections > Warp (Reproject), then run again.")
    # a clone: the algorithm runs on a worker thread and must not share the project layer's provider
    prov = layer.dataProvider().clone() or layer.dataProvider()
    win = QgsRectangle(extent).intersect(layer.extent())
    if win.isEmpty() or win.width() <= 0 or win.height() <= 0:
        raise QgsProcessingException("The DEM does not cover the study area.")
    native = abs(layer.rasterUnitsPerPixelX()) or 1.0
    cell = max(native, math.sqrt(win.width() * win.height() / max_cells))
    cols = max(1, int(math.ceil(win.width() / cell - 1e-9)))
    rows = max(1, int(math.ceil(win.height() / cell - 1e-9)))
    # snap the window to whole cells from the top-left so the Raster extent matches the block exactly
    ext = QgsRectangle(win.xMinimum(), win.yMaximum() - rows * cell, win.xMinimum() + cols * cell, win.yMaximum())
    if feedback is not None:
        feedback.pushInfo(f"Reading the DEM: {cols} x {rows} cells of {cell:g} m")
    block = prov.block(1, ext, cols, rows)
    if block is None or not block.isValid():
        raise QgsProcessingException("Could not read the DEM band 1.")
    vals = block_values(block, _type_name(block.dataType()), cols * rows)
    nodata = None
    if prov.sourceHasNoDataValue(1):
        nodata = prov.sourceNoDataValue(1)
    return raster.Raster(ext.xMinimum(), ext.yMaximum(), cell, cols, rows, vals, nodata)
