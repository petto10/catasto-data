"""Reference queries for clients using the municipal GeoPackage."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path

from osgeo import gdal, ogr, osr

from .convert import parcel_key, traditional_order, wgs84

COLUMNS = """p.fid, p.catasto_comune, p.catasto_sezione, p.catasto_foglio,
p.catasto_allegato, p.catasto_sviluppo, p.catasto_particella,
p.gml_id, p.NATIONALCADASTRALREFERENCE, p.LABEL"""
ENVELOPE_BYTES = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def search(
    path: Path,
    code: str,
    section: str | None = None,
    sheet: int | str | None = None,
    parcel: str | int | None = None,
) -> list[dict]:
    """Filter by cadastral identifiers; an empty section selects unsectioned parcels."""
    conditions = ["p.catasto_comune = ?"]
    parameters = [code.strip().upper()]
    if section is not None:
        conditions.append("p.catasto_sezione = ?")
        parameters.append(section.strip().upper().replace("_", ""))
    if sheet is not None:
        conditions.append("p.catasto_foglio = ?")
        parameters.append(int(sheet))
    if parcel is not None:
        conditions.append("p.catasto_particella = ?")
        parameters.append(parcel_key(str(parcel).strip()))
    with closing(_connect(path)) as db:
        return [
            dict(row)
            for row in db.execute(
                f"SELECT {COLUMNS} FROM particelle p WHERE " + " AND ".join(conditions) + " ORDER BY p.fid",
                parameters,
            )
        ]


def _geometry(blob: bytes) -> ogr.Geometry:
    if len(blob) < 8 or blob[:2] != b"GP":
        raise ValueError("Header della geometria GeoPackage non valido")
    envelope = (blob[3] >> 1) & 7
    if envelope not in ENVELOPE_BYTES:
        raise ValueError("Tipo di estensione GeoPackage non valido")
    return ogr.CreateGeometryFromWkb(blob[8 + ENVELOPE_BYTES[envelope]:])


def locate(path: Path, lon: float, lat: float) -> list[dict]:
    """Find every parcel covering a WGS84 point, including shared boundaries."""
    if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValueError("Coordinate GPS non valide")

    matches = []
    with closing(_connect(path)) as db:
        native_wkt = db.execute(
            "SELECT s.definition FROM gpkg_geometry_columns g "
            "JOIN gpkg_spatial_ref_sys s USING (srs_id) WHERE g.table_name = 'particelle'"
        ).fetchone()[0]
        srs = osr.SpatialReference()
        srs.ImportFromWkt(native_wkt)
        transform = osr.CoordinateTransformation(wgs84(), traditional_order(srs))
        x, y, _ = transform.TransformPoint(lon, lat)
        point = ogr.Geometry(ogr.wkbPoint)
        point.AddPoint_2D(x, y)
        candidates = db.execute(
            f"""SELECT {COLUMNS}, p.geom
                  FROM rtree_particelle_geom r
                  JOIN particelle p ON p.fid = r.id
                 WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ?
                 ORDER BY p.fid""",
            (x, x, y, y),
        )
        for candidate in candidates:
            entry = dict(candidate)
            geometry = _geometry(entry.pop("geom"))
            gdal.PushErrorHandler("CPLQuietErrorHandler")
            try:
                if not geometry.IsValid():
                    geometry = geometry.MakeValid()
            finally:
                gdal.PopErrorHandler()
            if geometry.Intersects(point):
                matches.append(entry)
    return matches
