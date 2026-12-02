"""A minimal in-memory raster (DEM) with bilinear sampling, and an Esri ASCII grid reader / writer (pure Python).

The front ends read their DEM into a ``Raster`` (QGIS: a raster block, resampled to a workable cell size); tests and
the concept demo build one from a function. ``values`` is any row-major sequence (list, array.array, numpy array)
of ``ncols * nrows`` numbers, row 0 = the top (north) row.
"""
from __future__ import annotations

import math
import os

#: ESRI WKT of GDA2020 / MGA zone 50 (EPSG:7850), written next to .asc files so GIS software knows the CRS
EPSG7850_WKT = (
    'PROJCS["GDA2020_MGA_Zone_50",GEOGCS["GCS_GDA2020",DATUM["D_GDA2020",SPHEROID["GRS_1980",6378137.0,'
    '298.257222101]],PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],PROJECTION["Transverse_Mercator"],'
    'PARAMETER["False_Easting",500000.0],PARAMETER["False_Northing",10000000.0],PARAMETER["Central_Meridian",117.0],'
    'PARAMETER["Scale_Factor",0.9996],PARAMETER["Latitude_Of_Origin",0.0],UNIT["Meter",1.0]]')


class Raster:
    def __init__(self, x0: float, y_top: float, cell_w: float, ncols: int, nrows: int, values, nodata=None,
                 cell_h: float | None = None):
        self.x0, self.y_top = float(x0), float(y_top)
        self.cell_w = float(cell_w)
        self.cell_h = float(cell_h if cell_h is not None else cell_w)
        self.ncols, self.nrows = int(ncols), int(nrows)
        if len(values) != self.ncols * self.nrows:
            raise ValueError(f"raster has {len(values)} values, expected {self.ncols} x {self.nrows}")
        self.values = values
        self.nodata = nodata

    @property
    def extent(self) -> tuple:
        """(xmin, ymin, xmax, ymax)."""
        return (self.x0, self.y_top - self.nrows * self.cell_h, self.x0 + self.ncols * self.cell_w, self.y_top)

    def _cell(self, c: int, r: int):
        if c < 0 or r < 0 or c >= self.ncols or r >= self.nrows:
            return None
        v = self.values[r * self.ncols + c]
        if v is None:
            return None
        v = float(v)
        if math.isnan(v) or (self.nodata is not None and v == float(self.nodata)):
            return None
        return v

    def value(self, x: float, y: float):
        """The value of the cell containing (x, y), or None (outside / no data)."""
        c = math.floor((x - self.x0) / self.cell_w)
        r = math.floor((self.y_top - y) / self.cell_h)
        return self._cell(c, r)

    def sample(self, x: float, y: float):
        """Bilinear interpolation between cell centres; the containing cell's value where a neighbour has no data
        (or at the outer half cell); None outside the raster or on a no-data cell."""
        fc = (x - self.x0) / self.cell_w - 0.5
        fr = (self.y_top - y) / self.cell_h - 0.5
        c0, r0 = math.floor(fc), math.floor(fr)
        tc, tr = fc - c0, fr - r0
        q = (self._cell(c0, r0), self._cell(c0 + 1, r0), self._cell(c0, r0 + 1), self._cell(c0 + 1, r0 + 1))
        if None in q:
            return self.value(x, y)
        top = q[0] * (1 - tc) + q[1] * tc
        bottom = q[2] * (1 - tc) + q[3] * tc
        return top * (1 - tr) + bottom * tr


def from_function(fn, xmin: float, ymin: float, xmax: float, ymax: float, cell: float, nodata=-9999.0) -> Raster:
    """A raster whose cell centre values are fn(x, y) (None -> no data)."""
    ncols = max(1, int(math.ceil((xmax - xmin) / cell - 1e-9)))
    nrows = max(1, int(math.ceil((ymax - ymin) / cell - 1e-9)))
    y_top = ymin + nrows * cell
    vals = []
    for r in range(nrows):
        y = y_top - (r + 0.5) * cell
        for c in range(ncols):
            v = fn(xmin + (c + 0.5) * cell, y)
            vals.append(nodata if v is None else float(v))
    return Raster(xmin, y_top, cell, ncols, nrows, vals, nodata)


def read_ascii_grid(path: str) -> Raster:
    """Esri ASCII grid (.asc): header ncols, nrows, xllcorner | xllcenter, yllcorner | yllcenter, cellsize
    (or dx / dy), optional NODATA_value; then rows top to bottom."""
    head: dict = {}
    vals: list = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if not parts:
                continue
            key = parts[0].lower()
            if not vals and key[0].isalpha() and len(parts) == 2:
                head[key] = float(parts[1])
                continue
            vals.extend(float(p) for p in parts)
    try:
        ncols, nrows = int(head["ncols"]), int(head["nrows"])
    except KeyError as exc:
        raise ValueError(f"{path}: not an ASCII grid (missing {exc})") from None
    cw = head.get("cellsize", head.get("dx"))
    ch = head.get("cellsize", head.get("dy"))
    if cw is None or ch is None:
        raise ValueError(f"{path}: no cellsize")
    x0 = head["xllcorner"] if "xllcorner" in head else head["xllcenter"] - cw / 2
    y0 = head["yllcorner"] if "yllcorner" in head else head["yllcenter"] - ch / 2
    return Raster(x0, y0 + nrows * ch, cw, ncols, nrows, vals, head.get("nodata_value"), ch)


def write_ascii_grid(path: str, raster: Raster, decimals: int = 3, epsg: int | None = 7850) -> list:
    """Write ``raster`` as an Esri ASCII grid (square cells only) plus a .prj for EPSG:7850. Returns the paths."""
    if abs(raster.cell_w - raster.cell_h) > 1e-9:
        raise ValueError("ASCII grids need square cells")
    nodata = raster.nodata if raster.nodata is not None else -9999.0
    xmin, ymin, _xmax, _ymax = raster.extent
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"ncols {raster.ncols}\nnrows {raster.nrows}\nxllcorner {xmin:.6f}\nyllcorner {ymin:.6f}\n"
                 f"cellsize {raster.cell_w:g}\nNODATA_value {nodata:g}\n")
        for r in range(raster.nrows):
            row = []
            for c in range(raster.ncols):
                v = raster._cell(c, r)
                row.append(f"{nodata:g}" if v is None else f"{v:.{decimals}f}")
            fh.write(" ".join(row) + "\n")
    out = [path]
    if epsg == 7850:
        prj = os.path.splitext(path)[0] + ".prj"
        with open(prj, "w", encoding="utf-8") as fh:
            fh.write(EPSG7850_WKT)
        out.append(prj)
    return out
