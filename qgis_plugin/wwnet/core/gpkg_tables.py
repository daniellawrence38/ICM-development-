"""Small helpers for Python-created GeoPackage tables (sqlite3 only; no qgis / arcpy imports).

The engine owns the WWNet schema tables; the concept planner, like the demand importer, adds review layers of its own
(feature tables with a geometry column and attribute tables) and registers them in ``gpkg_contents`` /
``gpkg_geometry_columns`` so QGIS and ArcGIS list them as layers.
"""
from __future__ import annotations

import struct

from . import repair

DEFAULT_SRS = 7850
_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


def point_wkb_blob(xy, srs: int = DEFAULT_SRS) -> bytes:
    """GeoPackage POINT blob (no envelope)."""
    return repair.point_blob(xy, srs)


def line_wkb_blob(pts, srs: int = DEFAULT_SRS) -> bytes:
    """GeoPackage LINESTRING blob (with an XY envelope)."""
    return repair.line_blob(pts, srs)


def blob_envelope(blob):
    """(minx, miny, maxx, maxy) of a GeoPackage geometry blob, or None (empty / unreadable)."""
    if not blob or len(blob) < 9 or blob[:2] != b"GP":
        return None
    flags = blob[3]
    if flags & 0x10:
        return None
    code = (flags >> 1) & 7
    if code in (1, 2, 3, 4):
        vals = struct.unpack_from("<4d", blob, 8)
        return vals[0], vals[2], vals[1], vals[3]
    if code != 0:
        return None
    pos = 8
    e = "<" if blob[pos] == 1 else ">"
    ty = struct.unpack_from(e + "I", blob, pos + 1)[0]
    if ty % 1000 == 1:                                   # a point carries no envelope
        x, y = struct.unpack_from(e + "2d", blob, pos + 5)
        return x, y, x, y
    return None


def table_exists(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def create_feature_table(con, name: str, geom_type: str, columns_sql: str, identifier: str,
                         srs: int = DEFAULT_SRS, description: str = "") -> None:
    """CREATE TABLE IF NOT EXISTS ``name`` (fid, geom, <columns_sql>) and register it as a feature table."""
    cols = f", {columns_sql}" if columns_sql and columns_sql.strip() else ""
    con.execute(f"CREATE TABLE IF NOT EXISTS {name} (fid INTEGER PRIMARY KEY AUTOINCREMENT, "
                f"geom {geom_type.upper()}{cols})")
    con.execute("INSERT OR IGNORE INTO gpkg_contents (table_name, data_type, identifier, description, srs_id) "
                "VALUES (?, 'features', ?, ?, ?)", (name, identifier, description, srs))
    con.execute("INSERT OR IGNORE INTO gpkg_geometry_columns (table_name, column_name, geometry_type_name, srs_id, "
                "z, m) VALUES (?, 'geom', ?, ?, 0, 0)", (name, geom_type.upper(), srs))


def create_attribute_table(con, name: str, columns_sql: str, identifier: str, description: str = "") -> None:
    """CREATE TABLE IF NOT EXISTS ``name`` (fid, <columns_sql>) and register it as an attribute table."""
    cols = f", {columns_sql}" if columns_sql and columns_sql.strip() else ""
    con.execute(f"CREATE TABLE IF NOT EXISTS {name} (fid INTEGER PRIMARY KEY AUTOINCREMENT{cols})")
    con.execute("INSERT OR IGNORE INTO gpkg_contents (table_name, data_type, identifier, description, srs_id) "
                "VALUES (?, 'attributes', ?, ?, NULL)", (name, identifier, description))


def update_extent(con, name: str) -> tuple | None:
    """Set the gpkg_contents extent of a feature table from its geometries' envelopes (and last_change).
    Returns (minx, miny, maxx, maxy) or None when the table holds no geometry."""
    x0 = y0 = x1 = y1 = None
    for (g,) in con.execute(f"SELECT geom FROM {name} WHERE geom IS NOT NULL"):
        env = blob_envelope(g)
        if env is None:
            continue
        x0 = env[0] if x0 is None else min(x0, env[0])
        y0 = env[1] if y0 is None else min(y0, env[1])
        x1 = env[2] if x1 is None else max(x1, env[2])
        y1 = env[3] if y1 is None else max(y1, env[3])
    con.execute(f"UPDATE gpkg_contents SET min_x=?, min_y=?, max_x=?, max_y=?, last_change={_NOW} "
                "WHERE table_name=?", (x0, y0, x1, y1, name))
    return None if x0 is None else (x0, y0, x1, y1)


def drop_table(con, name: str) -> None:
    """Drop the table and its gpkg_contents / gpkg_geometry_columns rows."""
    con.execute(f"DROP TABLE IF EXISTS {name}")
    con.execute("DELETE FROM gpkg_geometry_columns WHERE table_name=?", (name,))
    con.execute("DELETE FROM gpkg_contents WHERE table_name=?", (name,))
