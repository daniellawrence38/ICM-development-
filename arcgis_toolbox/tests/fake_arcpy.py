"""A minimal fake `arcpy` for tests: messages, cursors backed by sqlite3 over a real GeoPackage,
Editor, mp (active map), management calls and Parameter. Only what the toolbox uses."""
from __future__ import annotations

import os
import re
import sqlite3
import struct
import types
from types import SimpleNamespace as NS

_SPLIT = re.compile(r"^(.*?\.gpkg)[\\/]+(?:main\.)?([^\\/]+)$", re.IGNORECASE)


def split(ds):
    m = _SPLIT.match(ds)
    assert m, f"fake arcpy: unsupported data source {ds!r}"
    return m.group(1), m.group(2)


def gpkg_line_length(blob: bytes):
    if blob is None:
        return None
    env = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[(blob[3] >> 1) & 7]
    wkb = blob[8 + env:]
    bo = "<" if wkb[0] == 1 else ">"
    gtype, n = struct.unpack(bo + "II", wkb[1:9])
    assert gtype == 2
    pts = [struct.unpack(bo + "dd", wkb[9 + 16 * i:25 + 16 * i]) for i in range(n)]
    return sum(((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5 for a, b in zip(pts, pts[1:]))


def gpkg_point_xy(blob: bytes):
    if blob is None:
        return None
    env = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[(blob[3] >> 1) & 7]
    wkb = blob[8 + env:]
    bo = "<" if wkb[0] == 1 else ">"
    assert struct.unpack(bo + "I", wkb[1:5])[0] == 1
    return struct.unpack(bo + "dd", wkb[5:21])


def gpkg_shape(blob: bytes):
    """GeoPackage POINT / LINESTRING blob -> FakePointGeometry / FakePolyline (None for NULL)."""
    if blob is None:
        return None
    env = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[(blob[3] >> 1) & 7]
    wkb = blob[8 + env:]
    bo = "<" if wkb[0] == 1 else ">"
    gtype = struct.unpack(bo + "I", wkb[1:5])[0]
    if gtype == 1:
        x, y = struct.unpack(bo + "dd", wkb[5:21])
        return FakePointGeometry(NS(X=x, Y=y))
    if gtype in (3, 6):
        return gpkg_polygon(wkb)
    assert gtype == 2, f"fake arcpy: geometry type {gtype} not supported"
    n = struct.unpack(bo + "I", wkb[5:9])[0]
    pts = [NS(X=x, Y=y) for x, y in (struct.unpack(bo + "dd", wkb[9 + 16 * i:25 + 16 * i]) for i in range(n))]
    return FakePolyline(pts)


def _read_rings(wkb, off, bo):
    nr = struct.unpack(bo + "I", wkb[off:off + 4])[0]
    off += 4
    rings = []
    for _ in range(nr):
        n = struct.unpack(bo + "I", wkb[off:off + 4])[0]
        off += 4
        rings.append([struct.unpack(bo + "dd", wkb[off + 16 * i:off + 16 * i + 16]) for i in range(n)])
        off += 16 * n
    return rings, off


def gpkg_polygon(wkb):
    """WKB POLYGON / MULTIPOLYGON -> FakeMultiPolygon (polygons = [[exterior, hole, ...], ...])."""
    bo = "<" if wkb[0] == 1 else ">"
    gtype = struct.unpack(bo + "I", wkb[1:5])[0]
    if gtype == 3:
        return FakeMultiPolygon([_read_rings(wkb, 5, bo)[0]])
    n = struct.unpack(bo + "I", wkb[5:9])[0]
    off, polys = 9, []
    for _ in range(n):
        bo2 = "<" if wkb[off] == 1 else ">"
        assert struct.unpack(bo2 + "I", wkb[off + 1:off + 5])[0] == 3
        rings, off = _read_rings(wkb, off + 5, bo2)
        polys.append(rings)
    return FakeMultiPolygon(polys)


def _ring_area(r):
    return abs(_signed(r))


class FakeMultiPolygon:
    """arcpy.Polygon as a cursor returns it for a GeoPackage MULTIPOLYGON (partCount = polygons)."""
    geom_kind = "POLYGON"

    def __init__(self, polys):
        self.polys = [[list(r) for r in p] for p in polys]
        self.partCount = len(self.polys)
        self.isEmpty = not self.polys
        self.area = sum(_ring_area(p[0]) - sum(_ring_area(h) for h in p[1:]) for p in self.polys)
        ext = max(self.polys, key=lambda p: _ring_area(p[0]))[0] if self.polys else [(0.0, 0.0)]
        pts = ext[:-1] if len(ext) > 1 else ext
        self.labelPoint = NS(X=sum(p[0] for p in pts) / len(pts), Y=sum(p[1] for p in pts) / len(pts))

    def moved(self, dx, dy):
        return FakeMultiPolygon([[[(x + dx, y + dy) for x, y in r] for r in p] for p in self.polys])


class _Cursor:
    def __init__(self, arcpy, ds, fields, where_clause=None, writable=False, spatial_reference=None):
        self.arcpy, self.writable = arcpy, writable
        self.sr = spatial_reference
        self.path, self.table = split(ds)
        self.fields = list(fields)
        self.con = sqlite3.connect(self.path)
        cols = ["geom" if f.startswith("SHAPE@") else f'"{f}"' for f in self.fields]
        sql = f'SELECT fid, {", ".join(cols)} FROM "{self.table}"'
        if where_clause:
            sql += f" WHERE {where_clause}"
        arcpy.queries.append(sql)
        self.rows = self.con.execute(sql).fetchall()
        self.i = -1

    def _convert(self, raw):
        # Like real arcpy: SHAPE@XY of a NULL geometry is (None, None), not None; SHAPE@ is a geometry
        # object (None for NULL).
        out = []
        for f, v in zip(self.fields, raw):
            if f == "SHAPE@LENGTH":
                out.append(gpkg_line_length(v))
            elif f == "SHAPE@XY":
                out.append((None, None) if v is None else gpkg_point_xy(v))
            elif f == "SHAPE@":
                g = gpkg_shape(v)
                shift = self.arcpy.project_shift.get(getattr(self.sr, "factoryCode", None))
                if shift and isinstance(g, FakeMultiPolygon):     # the cursor projects to spatial_reference
                    g = g.moved(*shift)
                out.append(g)
            else:
                out.append(v)
        return out

    def __iter__(self):
        for i, r in enumerate(self.rows):
            self.i = i
            yield self._convert(r[1:])

    def updateRow(self, row):
        assert self.writable
        fid = self.rows[self.i][0]
        self.arcpy.writes.append((self.table, fid, dict(zip(self.fields, row))))
        sets = ", ".join(f'"{f}" = ?' for f in self.fields)
        self.con.execute(f'UPDATE "{self.table}" SET {sets} WHERE fid = ?', list(row) + [fid])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        if self.writable:
            self.con.commit()
        self.con.close()
        return False


class _MemCursor:
    def __init__(self, rows, fields):
        self.rows, self.fields = rows, list(fields)

    def __iter__(self):
        return iter([[r.get(f) for f in self.fields] for r in self.rows])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Part(list):
    pass


class FakeShape:
    """Polyline stand-in: partCount / getPart(i) -> points with .X .Y (like arcpy.Polyline)."""

    def __init__(self, coords):
        self.coords = coords
        self.partCount = 1

    def getPart(self, i):
        return _Part(NS(X=x, Y=y) for x, y in self.coords)


class FakePolygonShape:
    """arcpy.Polygon stand-in as a cursor returns it: one part per exterior ring, the part's array holding
    the exterior then each hole after a None separator (as Pro does)."""

    def __init__(self, rings):
        self.rings = [list(r) for r in rings]
        parts, cur = [], None
        for r in self.rings:
            if cur is None or _signed(r) < 0:      # clockwise ring = a new exterior (Esri convention)
                cur = _Part(NS(X=x, Y=y) for x, y in r)
                parts.append(cur)
            else:
                cur.append(None)
                cur.extend(NS(X=x, Y=y) for x, y in r)
        self._parts = parts
        self.partCount = len(parts)

    def getPart(self, i):
        return self._parts[i]


def _signed(r):
    return 0.5 * sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(r, r[1:] + r[:1]))


def _is_polygon(g):
    return bool(g) and isinstance(g[0], list) and bool(g[0]) and isinstance(g[0][0], (tuple, list))


class FakePointGeometry:
    """arcpy.PointGeometry stand-in (strict: needs a Point with X / Y)."""

    geom_kind = "POINT"

    def __init__(self, pt, spatial_reference=None):
        assert hasattr(pt, "X") and hasattr(pt, "Y"), "fake arcpy: PointGeometry needs an arcpy.Point"
        self.firstPoint, self.spatialReference = pt, spatial_reference

    def projectAs(self, sr, transformation=None):
        dx, dy = getattr(sr, "shift", (0.0, 0.0))        # a fake sr may carry shift=(dx, dy); else unchanged
        return FakePointGeometry(NS(X=self.firstPoint.X + dx, Y=self.firstPoint.Y + dy), sr)


class FakePolyline:
    """arcpy.Polyline stand-in (strict: an Array of 2+ Points)."""
    geom_kind = "POLYLINE"

    def __init__(self, arr, spatial_reference=None):
        pts = list(arr)
        assert len(pts) >= 2 and all(hasattr(p, "X") for p in pts), "fake arcpy: Polyline needs 2+ Points"
        self.points, self.spatialReference, self.partCount = pts, spatial_reference, 1
        self.firstPoint, self.lastPoint = pts[0], pts[-1]

    def getPart(self, i):
        return _Part(self.points)

    def projectAs(self, sr, transformation=None):
        dx, dy = getattr(sr, "shift", (0.0, 0.0))
        return FakePolyline([NS(X=p.X + dx, Y=p.Y + dy) for p in self.points], sr)


class _SrcCursor(_MemCursor):
    """Rows of dicts; 'SHAPE@XY' -> (x, y), 'SHAPE@' -> FakeShape built from the row's '_geom'."""

    def __iter__(self):
        for r in self.rows:
            g = r.get("_geom")
            out = []
            for f in self.fields:
                if f == "SHAPE@XY":
                    out.append(tuple(g) if g is not None else None)
                elif f == "SHAPE@":
                    out.append(None if g is None else FakePolygonShape(g) if _is_polygon(g) else FakeShape(g))
                elif f == "OID@":
                    out.append(r.get("OID@"))
                else:
                    out.append(r.get(f))
            yield out


def _in_bbox(g, x0, y0, x1, y1):
    if _is_polygon(g):
        g = [p for ring in g for p in ring]
    pts = [g] if isinstance(g[0], (int, float)) else g
    if isinstance(g[0], (int, float)):
        return x0 <= g[0] <= x1 and y0 <= g[1] <= y1
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return not (max(xs) < x0 or min(xs) > x1 or max(ys) < y0 or min(ys) > y1)


class FakePolygon:
    """arcpy.Polygon(Array of Points, sr) stand-in (strict: 3+ Points; the ring closes itself, as in Pro)."""
    geom_kind = "POLYGON"

    def __init__(self, pts, sr=None):
        self.pts, self.spatialReference = list(pts), sr
        assert len(self.pts) >= 3 and all(hasattr(p, "X") for p in self.pts), "fake arcpy: Polygon needs 3+ Points"
        xs, ys = [p.X for p in self.pts], [p.Y for p in self.pts]
        self.bbox = (min(xs), min(ys), max(xs), max(ys))
        ring = [(p.X, p.Y) for p in self.pts]
        self.partCount, self.isEmpty, self.area = 1, False, _ring_area(ring)
        self.labelPoint = NS(X=sum(xs) / len(xs), Y=sum(ys) / len(ys))

    def getPart(self, i):                      # a ring comes back closed, as in Pro
        return _Part(list(self.pts) + [self.pts[0]])

    def projectAs(self, sr, transformation=None):
        dx, dy = getattr(sr, "shift", (0.0, 0.0))
        return FakePolygon([NS(X=p.X + dx, Y=p.Y + dy) for p in self.pts], sr)


class FakeEditor:
    instances: list = []

    def __init__(self, workspace):
        self.workspace, self.calls = workspace, []
        FakeEditor.instances.append(self)

    def __getattr__(self, name):
        def rec(*a):
            self.calls.append((name, a))
        return rec


class _Filter:
    def __init__(self):
        self.type, self.list = None, []


class FakeParameter:
    def __init__(self, displayName=None, name=None, datatype=None, parameterType=None,
                 direction=None, multiValue=False):
        self.displayName, self.name, self.datatype = displayName, name, datatype
        self.parameterType, self.direction, self.multiValue = parameterType, direction, multiValue
        self.value, self.filter = None, _Filter()
        self.controlCLSID = None
        self.hasBeenValidated = False
        self.message, self.message_level = None, None
        self._deps = []

    @property
    def parameterDependencies(self):
        return self._deps

    @parameterDependencies.setter
    def parameterDependencies(self, deps):
        # Real ArcGIS Pro fails to open the tool ("tool has failed to open") unless these are
        # parameter NAMES (strings); indices are rejected.
        if not all(isinstance(d, str) for d in deps):
            raise ValueError(f"parameterDependencies must be parameter names, got {deps!r}")
        self._deps = list(deps)

    def setErrorMessage(self, text):
        self.message, self.message_level = text, "error"

    def setWarningMessage(self, text):
        self.message, self.message_level = text, "warning"

    def clearMessage(self):
        self.message, self.message_level = None, None

    @property
    def valueAsText(self):
        return None if self.value is None else str(self.value)


def make_layer(name, ds, selection=None, feature=True, definition_query=""):
    return NS(name=name, dataSource=ds, isFeatureLayer=feature, isGroupLayer=False, isBroken=False,
              definitionQuery=definition_query,
              getSelectionSet=lambda: list(selection) if selection else None)


def make_fake(layers=None, map_name="Map"):
    a = types.ModuleType("arcpy")
    a.log, a.queries, a.writes = [], [], []
    a.selections, a.joins, a.added, a.inserted, a.removed = [], [], [], [], []
    a.AddMessage = lambda t: a.log.append(("info", t))
    a.AddWarning = lambda t: a.log.append(("warn", t))
    a.AddError = lambda t: a.log.append(("error", t))
    a.AddFieldDelimiters = lambda ds, f: f'"{f}"'
    a.Parameter = FakeParameter
    a.Point = lambda x, y: NS(X=x, Y=y)
    a.Array = lambda pts=None: list(pts or [])
    a.Polygon = FakePolygon
    a.PointGeometry = FakePointGeometry
    a.Polyline = FakePolyline

    a.project_shift = {}   # output SR code -> (dx, dy): what a cursor's spatial_reference= does to polygons
    a.sources = {}   # data source path -> {"fields": [(name, type)], "rows": [dict], "sr": NS(...)}
    a.env = NS(overwriteOutput=False, geographicTransformations=None)

    a.log_history, a.log_metadata = True, True   # geoprocessing log settings (export disables, restores)
    a.log_settings = []                          # ("history" | "metadata", value) per Set call
    a.GetLogHistory = lambda: a.log_history
    a.GetLogMetadata = lambda: a.log_metadata

    def set_log_history(v):
        a.log_settings.append(("history", v))
        a.log_history = bool(v)

    def set_log_metadata(v):
        a.log_settings.append(("metadata", v))
        a.log_metadata = bool(v)

    a.SetLogHistory, a.SetLogMetadata = set_log_history, set_log_metadata

    def src_of(ds):
        return a.sources.get(getattr(ds, "dataSource", ds))

    def list_fields(ds):
        if src_of(ds) is not None:
            return [NS(name=n, type=t) for n, t in src_of(ds)["fields"]]
        path, table = split(ds)
        con = sqlite3.connect(path)
        try:
            geom = {r[0] for r in con.execute(
                "SELECT column_name FROM gpkg_geometry_columns WHERE table_name=?", (table,))}
            out = []
            for _cid, name, typ, _nn, _d, pk in con.execute(f'PRAGMA table_info("{table}")'):
                if name in geom:
                    t = "Geometry"
                elif pk:
                    t = "OID"
                else:
                    t = {"INTEGER": "Integer", "REAL": "Double"}.get((typ or "").upper(), "String")
                out.append(NS(name=name, type=t))
            return out
        finally:
            con.close()

    a.ListFields = list_fields

    a.cursor_calls = []
    a.memory = {}   # "memory\\name" -> {"fields": [(name, type)], "rows": [row], "sr": ..., "geom": ...}
    a.deleted = []
    a.Exists = lambda p: p in a.memory or p in a.gdbs
    a.SpatialReference = lambda code: NS(factoryCode=code, name=f"EPSG:{code}")
    a.transformations = ["GDA_1994_To_GDA2020_1", "GDA_1994_To_GDA2020_NTv2_Conformal",
                         "GDA_1994_To_GDA2020_NTv2_Conformal_and_Distortion"]
    a.ListTransformations = lambda from_sr, to_sr, *args: list(a.transformations)
    a.Describe = lambda p: NS(spatialReference=(src_of(p) or {}).get(
        "sr", NS(factoryCode=7850, name="GDA2020 / MGA zone 50")))

    class Insert:
        def __init__(self, path, fields):
            self.path, self.fields = path, list(fields)

        def insertRow(self, row):
            if self.path in a.memory:
                lengths = a.memory[self.path].get("lengths", {})
                for f, v in zip(self.fields, row):     # like Pro: text longer than the field fails the insert
                    if isinstance(v, str) and f in lengths and len(v) > lengths[f]:
                        raise RuntimeError(f"The row contains a bad value. [Field length exceeded. Field: {f}. "
                                           f"Value: {v[:60]}]")
                want = a.memory[self.path].get("geom")
                for f, v in zip(self.fields, row):     # like Pro: the geometry must match the feature class
                    kind = getattr(v, "geom_kind", None)
                    if f == "SHAPE@" and v is not None and want and kind != want:
                        raise RuntimeError(f"The row contains a bad value. [{kind or type(v).__name__} geometry "
                                           f"in a {want} feature class]")
                a.memory[self.path]["rows"].append(dict(zip(self.fields, row)))
            else:
                a.inserted.append(row)

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

    a.cursor_log = []                  # one dict per synthetic-source read: where / spatial filter / count
    a.spatial_filter_supported = True  # False: SearchCursor raises TypeError for spatial_filter

    def where_match(where, row):
        """Understood: `(A) AND (B)` (a layer's definition query ANDed with the tool's clause), `"F" IN (...)`
        (as built by the tool) and `F = 'v'`; anything else matches every row."""
        both = re.fullmatch(r"\s*\((.*)\)\s+AND\s+\((.*)\)\s*", where or "", re.S)
        if both:
            return where_match(both.group(1), row) and where_match(both.group(2), row)
        eq = re.fullmatch(r"""\s*"?(\w+)"?\s*=\s*'((?:[^']|'')*)'\s*""", where or "", re.S)
        if eq:
            return str(row.get(eq.group(1))) == eq.group(2).replace("''", "'")
        m = re.fullmatch(r'\s*"?(\w+)"?\s+IN\s*\((.*)\)\s*', where or "", re.S)
        if not m:
            return True
        vals = [v.strip().strip("'").replace("''", "'") for v in re.findall(r"'(?:[^']|'')*'|[^,\s]+", m.group(2))]
        return str(row.get(m.group(1))) in vals

    def search(ds, f, where_clause=None, spatial_reference=None, spatial_filter=None,
               spatial_relationship=None):
        src = src_of(ds)
        if src is not None:                       # synthetic source layer (Import Sewer Data tests)
            if spatial_filter is not None and not a.spatial_filter_supported:
                raise TypeError("SearchCursor() got an unexpected keyword argument 'spatial_filter'")
            a.cursor_calls.append((f, spatial_reference))
            sel = ds.getSelectionSet() if hasattr(ds, "getSelectionSet") else None
            rows = [r for i, r in enumerate(src["rows"], 1) if not sel or i in sel]
            dq = getattr(ds, "definitionQuery", "")     # a cursor on the layer applies its query (like Pro)
            if dq:
                rows = [r for r in rows if where_match(dq, r)]
            if where_clause:
                rows = [r for r in rows if where_match(where_clause, r)]
            if spatial_filter is not None:
                x0, y0, x1, y1 = spatial_filter.bbox
                rows = [r for r in rows if r.get("_geom") is not None and _in_bbox(r["_geom"], x0, y0, x1, y1)]
            a.cursor_log.append({"source": getattr(ds, "dataSource", ds), "where": where_clause,
                                 "spatial_filter": spatial_filter, "relationship": spatial_relationship,
                                 "selected": bool(sel), "rows": len(rows),
                                 "full_scan": not where_clause and spatial_filter is None and not sel})
            return _SrcCursor(rows, f)
        if ds in a.memory:
            return _MemCursor(a.memory[ds]["rows"], f)
        return _Cursor(a, ds, f, where_clause, spatial_reference=spatial_reference)

    a.da = NS(SearchCursor=search,
              UpdateCursor=lambda ds, f, where_clause=None: _Cursor(a, ds, f, where_clause, True),
              Editor=FakeEditor, InsertCursor=Insert)
    def create_fc(workspace, name, geometry_type="POLYLINE", template=None, has_m=None, has_z=None,
                  spatial_reference=None):
        key = "memory\\" + name if workspace == "memory" else os.path.join(workspace, name)
        if workspace != "memory":
            assert workspace in a.gdbs, f"fake arcpy: workspace {workspace!r} does not exist"
        a.memory[key] = {"fields": [], "rows": [], "sr": spatial_reference, "geom": geometry_type}

    def add_field(table, name, ftype=None, *args, **kw):
        if table in a.memory:
            low = name.lower()
            if low in ("shape", "objectid", "shape_length", "shape_area") or \
                    low in [f.lower() for f, _ in a.memory[table]["fields"]]:
                raise RuntimeError(f"ERROR 000012: {name} already exists  Failed to execute (AddField)")
            a.memory[table]["fields"].append((name, ftype))
            if (ftype or "").upper() == "TEXT":       # Pro's default text length is 255
                ln = kw.get("field_length") or (args[2] if len(args) > 2 and args[2] not in ("", None) else 255)
                a.memory[table].setdefault("lengths", {})[name] = int(ln)
        else:
            a.added.append(("field", name))

    a.addfields_calls = 0

    def add_fields(table, desc, *args, **kw):
        a.addfields_calls += 1
        for ent in desc:     # [name, type, alias, length, ...] like Pro's AddFields
            ln = ent[3] if len(ent) > 3 and ent[3] not in ("", None) else None
            add_field(table, ent[0], ent[1], **({"field_length": ln} if ln else {}))

    a.dem_fn = lambda x, y: "NoData"
    a.cell_calls = []

    def get_cell(raster, xy):
        x, y = (float(v) for v in xy.split())
        a.cell_calls.append((raster, x, y))
        return NS(getOutput=lambda i: a.dem_fn(x, y))

    a.dem_numpy = True        # False: RasterToNumPyArray raises -> code must fall back to GetCellValue
    a.array_calls = []

    def raster_to_numpy(raster, lower_left=None, ncols=None, nrows=None, nodata_to_value=None):
        if not a.dem_numpy:
            raise RuntimeError("fake arcpy: RasterToNumPyArray unsupported for this source")
        assert (ncols, nrows) == (1, 1)
        a.array_calls.append((raster, lower_left.X, lower_left.Y))
        txt = a.dem_fn(lower_left.X, lower_left.Y)
        v = nodata_to_value if txt.lower() == "nodata" else float(txt.replace(",", "."))
        return NS(flat=[v])

    a.RasterToNumPyArray = raster_to_numpy

    a.gdbs = set()

    def create_gdb(folder, name):
        assert os.path.isdir(folder), f"fake arcpy: folder {folder!r} does not exist"
        a.gdbs.add(os.path.join(folder, name))

    def delete_fc(path):
        a.deleted.append(path)
        a.memory.pop(path, None)

    a.management = NS(
        SelectLayerByAttribute=lambda lyr, mode, where="": a.selections.append((lyr.name, mode, where)),
        AddJoin=lambda *args: a.joins.append(args),
        CreateTable=lambda folder, name: a.added.append(("table", folder, name)),
        AddField=add_field, AddFields=add_fields, GetCellValue=get_cell, Delete=delete_fc, CreateFeatureclass=create_fc, CreateFileGDB=create_gdb)

    layers = layers if layers is not None else []
    tables = []                 # standalone (non-spatial) tables in the map
    a.tables = tables
    TABLE_NAMES = ("wwn_node_loads", "wwn_pumps")   # fallback when the file cannot be read

    def _is_table(path):
        """Like Pro: a GeoPackage 'attributes' table is added as a standalone table, 'features' as a layer."""
        m = _SPLIT.match(path)
        if m:
            try:
                con = sqlite3.connect(m.group(1))
                try:
                    row = con.execute("SELECT data_type FROM gpkg_contents WHERE table_name=?",
                                      (m.group(2),)).fetchone()
                finally:
                    con.close()
                if row:
                    return row[0] == "attributes"
            except sqlite3.Error:
                pass
        table = path.rsplit("main.", 1)[-1] if "main." in path else ""
        return table in TABLE_NAMES

    def _is(item, seq):
        return any(item is x for x in seq)

    class Map:
        name = map_name

        def listLayers(self):
            return list(layers)

        def listTables(self):
            return list(tables)

        def addDataFromPath(self, path):
            a.added.append(("data", path))
            if _is_table(path):
                tbl = make_layer(os.path.basename(path), path, feature=False)
                tables.append(tbl)
                return tbl
            lyr = make_layer(os.path.basename(path), path)
            layers.append(lyr)
            return lyr

        def removeLayer(self, lyr):
            if _is(lyr, tables):
                raise ValueError("removeLayer: not a layer")
            layers.remove(lyr)
            a.removed.append(lyr.name)

        def removeTable(self, tbl):
            if not _is(tbl, tables):
                raise ValueError("removeTable: not a table")
            tables.pop(next(i for i, x in enumerate(tables) if x is tbl))
            a.removed.append(tbl.name)

    m = Map()
    a.mp = NS(ArcGISProject=lambda _x: NS(activeMap=m, filePath="C:/p/test.aprx"))
    return a
