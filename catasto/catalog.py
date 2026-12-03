"""Build and query the administrative municipality catalog for GPS discovery."""

import argparse
from contextlib import closing
import hashlib
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
import time
from urllib.request import Request, urlopen
from zipfile import ZipFile

from osgeo import gdal, ogr, osr


BOUNDARY_PAGE = (
    "https://www.istat.it/notizia/"
    "confini-delle-unita-amministrative-a-fini-statistici-al-1-gennaio-2018-2/"
)
BOUNDARY_URL = (
    "https://www.istat.it/storage/cartografia/confini_amministrativi/"
    "generalizzati/2026/Limiti01012026_g.zip"
)
REGISTRY_PAGE = "https://www.istat.it/classificazione/codici-dei-comuni-delle-province-e-delle-regioni/"
REGISTRY_URL = "https://www.istat.it/storage/codici-unita-amministrative/Elenco-comuni-italiani.xlsx"
LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
LICENSE_TERMS = "https://www.istat.it/note-legali/"
ATTRIBUTION = "Istat, Confini delle unità amministrative a fini statistici ed Elenco dei comuni italiani"
CHANGES = (
    "Selezione per regione, trasformazione in EPSG:4326, abbinamento per codice ISTAT "
    "con l'elenco dei comuni, aggiornamenti amministrativi documentati e indicizzazione."
)
MAX_INPUT_BYTES = 100 * 1024**2
MAX_UNCOMPRESSED_BYTES = 250 * 1024**2
POLYGON_TYPES = {ogr.wkbPolygon, ogr.wkbMultiPolygon}

# These mappings apply only where the boundary edition still has the old polygon
# and the newer registry has the successor. Keep the original cadastral code
# available for finding packages published under the original cadastral identity.
INCORPORATIONS = {
    "018082": {
        "cadastral_code": "E608",
        "admin_istat_code": "018094",
        "effective_date": "2026-01-31",
        "authority": "https://www.istat.it/wp-content/uploads/2026/02/Novita-2026-2017-26febbraio2026.pdf",
        "cadastral_authority": (
            "https://geodati.gov.it/geoportale/visualizzazione-metadati/"
            "scheda-metadati?metadataid=age%3AD_E608_LIRIO"
        ),
    },
}

SCHEMA = """
    PRAGMA application_id = 1128354881;
    PRAGMA user_version = 1;
    CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
    CREATE TABLE municipalities (
        id INTEGER PRIMARY KEY,
        istat_code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        province_code TEXT,
        cadastral_code TEXT UNIQUE,
        admin_istat_code TEXT,
        admin_name TEXT,
        admin_cadastral_code TEXT,
        geom BLOB NOT NULL
    );
    CREATE VIRTUAL TABLE municipality_rtree USING rtree(id, minx, maxx, miny, maxy);
"""
REGISTRY_FIELDS = {
    "region_code": "Codice Regione",
    "istat_code": "Codice Comune formato alfanumerico",
    "name": "Denominazione in italiano",
    "province_code": "Sigla automobilistica",
    "cadastral_code": "Codice Catastale del Comune",
}


def _download(url, path):
    request = Request(url, headers={"User-Agent": "catasto-data/1", "Accept-Encoding": "identity"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=60) as response, path.open("wb") as target:
                reported = response.headers.get("Content-Length")
                if response.status != 200:
                    raise OSError(f"Unexpected HTTP status {response.status}")
                if reported is not None and not 0 < int(reported) <= MAX_INPUT_BYTES:
                    raise ValueError(f"Unexpected download size for {url}: {reported}")
                size = 0
                while chunk := response.read(1024**2):
                    size += len(chunk)
                    if size > MAX_INPUT_BYTES:
                        raise ValueError(f"Download exceeded the size limit: {url}")
                    target.write(chunk)
                if not size or (reported is not None and size != int(reported)):
                    raise OSError(f"Incomplete download: {url}")
            return
        except (OSError, IncompleteRead):
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def _source(path, url, reference_url, supplied):
    size = path.stat().st_size
    if not 0 < size <= MAX_INPUT_BYTES:
        raise ValueError(f"Invalid source size: {path.name} ({size} bytes)")
    with path.open("rb") as stream:
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "url": None if supplied else url,
        "reference_url": reference_url,
        "sha256": sha256,
        "size_bytes": size,
    }


def _validate_zip(path):
    with ZipFile(path) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
            raise ValueError(f"Archive exceeded the uncompressed size limit: {path.name}")
        if invalid := archive.testzip():
            raise ValueError(f"ZIP CRC check failed for {path.name}/{invalid}")
        return archive.namelist()


def _registry_rows(path, region_code):
    _validate_zip(path)
    dataset = gdal.OpenEx(
        str(path), gdal.OF_VECTOR,
        allowed_drivers=["XLSX"], open_options=["HEADERS=FORCE", "FIELD_TYPES=STRING"],
    )
    if dataset is None:
        raise ValueError(f"Unable to read ISTAT registry {path.name}")

    fields = set(REGISTRY_FIELDS.values())
    matching = [
        layer
        for index in range(dataset.GetLayerCount())
        for layer in (dataset.GetLayerByIndex(index),)
        if fields <= {
            layer.GetLayerDefn().GetFieldDefn(i).GetName()
            for i in range(layer.GetLayerDefn().GetFieldCount())
        }
    ]
    if len(matching) != 1:
        raise ValueError("Expected one ISTAT registry worksheet with the municipality identifiers")

    rows = {}
    seen_cadastral_codes = set()
    for feature in matching[0]:
        row = {key: (feature.GetFieldAsString(name) or "").strip() for key, name in REGISTRY_FIELDS.items()}
        if row.pop("region_code").zfill(2) != region_code:
            continue
        istat = row["istat_code"].zfill(6)
        cadastral = row["cadastral_code"]
        if (
            not re.fullmatch(r"[0-9]{6}", istat) or istat == "000000"
            or not re.fullmatch(r"[A-Z][0-9]{3}", cadastral)
            or not row["name"] or not re.fullmatch(r"[A-Z]{2}", row["province_code"])
            or istat in rows or cadastral in seen_cadastral_codes
        ):
            raise ValueError(f"Invalid or duplicate ISTAT registry identifiers: {row}")
        rows[istat] = row | {"istat_code": istat}
        seen_cadastral_codes.add(cadastral)
    if not rows:
        raise ValueError(f"ISTAT registry has no rows for region {region_code}")
    return rows


def _boundary_path(path):
    names = _validate_zip(path)
    matches = [
        name
        for name in names
        if re.fullmatch(r"Com[0-9]{8}(?:_g)?_WGS84\.shp", PurePosixPath(name).name)
        and not PurePosixPath(name).is_absolute()
        and ".." not in PurePosixPath(name).parts
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one ISTAT municipality shapefile in {path.name}")
    return f"/vsizip/{path.resolve()}/{matches[0]}"


def _bounds(path, region_code, registry):
    dataset = ogr.Open(_boundary_path(path), 0)
    if dataset is None:
        raise ValueError(f"Unable to read ISTAT boundaries {path.name}")
    layer = dataset.GetLayer()
    for field in ("PRO_COM_T", "COD_REG", "COMUNE"):
        if layer.GetLayerDefn().GetFieldIndex(field) < 0:
            raise ValueError(f"Missing field in ISTAT boundaries: {field}")
    source_crs = layer.GetSpatialRef()
    if source_crs is None:
        raise ValueError("Missing CRS in ISTAT boundary layer")
    target_crs = osr.SpatialReference()
    target_crs.ImportFromEPSG(4326)
    source_crs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    target_crs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transformation = osr.CoordinateTransformation(source_crs, target_crs)
    if layer.SetAttributeFilter(f"COD_REG = {int(region_code)}") != ogr.OGRERR_NONE:
        raise ValueError(f"Unable to filter ISTAT boundaries for region {region_code}")

    rows = {}
    reconciliation = {}
    unmatched = []
    repaired = []
    for feature in layer:
        istat = feature.GetFieldAsString("PRO_COM_T")
        name = feature.GetFieldAsString("COMUNE")
        if not re.fullmatch(r"[0-9]{6}", istat) or istat in rows or not name:
            raise ValueError(f"Invalid or duplicate ISTAT boundary identifiers: {istat} / {name}")
        shape = feature.GetGeometryRef()
        if shape is None or shape.IsEmpty() or ogr.GT_Flatten(shape.GetGeometryType()) not in POLYGON_TYPES:
            raise ValueError(f"Missing or non-polygonal boundary geometry: {istat} / {name}")
        if shape.Transform(transformation) != ogr.OGRERR_NONE:
            raise ValueError(f"Failed to transform boundary geometry: {istat} / {name}")
        if not shape.IsValid():
            fixed = shape.MakeValid()
            shape = fixed.RemoveLowerDimensionSubGeoms() if fixed else None
            if (
                shape is None or shape.IsEmpty() or not shape.IsValid()
                or ogr.GT_Flatten(shape.GetGeometryType()) not in POLYGON_TYPES
            ):
                raise ValueError(f"Unable to repair invalid statistical boundary: {istat} / {name}")
            repaired.append(istat)
        west, east, south, north = shape.GetEnvelope()
        row = {"istat_code": istat, "name": name, "province_code": None, "cadastral_code": None}
        admin = registry.get(istat)
        if admin:
            row.update(admin)
        elif incorporation := INCORPORATIONS.get(istat):
            admin = registry.get(incorporation["admin_istat_code"])
            if admin:
                reconciliation[istat] = incorporation
                row.update(province_code=admin["province_code"], cadastral_code=incorporation["cadastral_code"])
        if admin is None:
            unmatched.append(istat)
        row.update(
            admin_istat_code=admin["istat_code"] if admin else None,
            admin_name=admin["name"] if admin else None,
            admin_cadastral_code=admin["cadastral_code"] if admin else None,
        )
        rows[istat] = (row, [west, south, east, north], bytes(shape.ExportToIsoWkb()))
    if not rows or rows.keys().isdisjoint(registry):
        raise ValueError(f"No common ISTAT codes in boundaries and registry for region {region_code}")
    return rows, reconciliation, sorted(unmatched), sorted(repaired)


def _write_catalog(path, rows, metadata):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        with db:
            db.executemany(
                "INSERT INTO metadata (name, value) VALUES (?, ?)",
                ((name, json.dumps(value, ensure_ascii=False, sort_keys=True)) for name, value in sorted(metadata.items())),
            )
            for row, (west, south, east, north), wkb in (rows[code] for code in sorted(rows)):
                entry_id = db.execute(
                    """
                    INSERT INTO municipalities (
                        istat_code, name, province_code, cadastral_code, admin_istat_code,
                        admin_name, admin_cadastral_code, geom
                    ) VALUES (
                        :istat_code, :name, :province_code, :cadastral_code, :admin_istat_code,
                        :admin_name, :admin_cadastral_code, :geom
                    )
                    """,
                    row | {"geom": wkb},
                ).lastrowid
                db.execute(
                    "INSERT INTO municipality_rtree VALUES (?, ?, ?, ?, ?)",
                    (entry_id, west, east, south, north),
                )
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Failed SQLite integrity check for municipality catalog")
        if db.execute("SELECT rtreecheck('municipality_rtree')").fetchone() != ("ok",):
            raise ValueError("Failed spatial index check for municipality catalog")


def build_catalog(output: Path, *, region_code: str = "03", boundaries: Path | None = None,
                  registry: Path | None = None) -> dict:
    """Write the catalog atomically and return the metadata for the release manifest."""
    region_code = str(region_code).zfill(2)
    if not re.fullmatch(r"[0-9]{2}", region_code) or region_code == "00":
        raise ValueError(f"Invalid two-digit ISTAT region code: {region_code}")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp)
        boundary_path = Path(boundaries) if boundaries else work / "boundaries.zip"
        registry_path = Path(registry) if registry else work / "registry.xlsx"
        if boundaries is None:
            _download(BOUNDARY_URL, boundary_path)
        if registry is None:
            _download(REGISTRY_URL, registry_path)
        sources = {
            "boundaries": _source(boundary_path, BOUNDARY_URL, BOUNDARY_PAGE, boundaries is not None),
            "registry": _source(registry_path, REGISTRY_URL, REGISTRY_PAGE, registry is not None),
        }
        registry_rows = _registry_rows(registry_path, region_code)
        rows, incorporations, unmatched, repaired = _bounds(boundary_path, region_code, registry_rows)
        boxes = [bbox for _, bbox, _ in rows.values()]
        metadata = {
            "format": "sqlite-wkb-rtree-v1",
            "crs": "EPSG:4326",
            "region_code": region_code,
            "count": len(rows),
            "active_count": len({row["admin_istat_code"] for row, _, _ in rows.values()} - {None}),
            "bbox": [
                min(box[0] for box in boxes),
                min(box[1] for box in boxes),
                max(box[2] for box in boxes),
                max(box[3] for box in boxes),
            ],
            "sources": sources,
            "attribution": ATTRIBUTION,
            "license": "CC-BY-4.0",
            "license_url": LICENSE_URL,
            "license_terms_url": LICENSE_TERMS,
            "changes": CHANGES,
            "incorporations": incorporations,
            "unmatched_boundary_codes": unmatched,
            "registry_without_boundaries": sorted(registry_rows.keys() - rows.keys()),
        }
        if repaired:
            metadata["repaired_boundary_codes"] = repaired
            metadata["changes"] += " Riparazione topologica dei soli confini statistici non validi."
        result = metadata | {
            "municipalities": {
                row["cadastral_code"]: row | {"bbox": bbox}
                for row, bbox, _ in rows.values() if row["cadastral_code"] is not None
            },
        }
        staged = work / "catalog.sqlite"
        _write_catalog(staged, rows, metadata)
        os.replace(staged, output)
    return result


def locate(path: Path, lon: float, lat: float) -> list[dict]:
    """Look up all intersecting municipalities at a GPS coordinate in lon, lat order."""
    if not math.isfinite(lon) or not math.isfinite(lat) or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValueError("Invalid WGS84 longitude or latitude")
    point = ogr.Geometry(ogr.wkbPoint)
    point.AddPoint_2D(lon, lat)
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        candidates = db.execute(
            """
            SELECT m.istat_code, m.name, m.province_code, m.cadastral_code, m.admin_istat_code,
                   m.admin_name, m.admin_cadastral_code, m.geom
            FROM municipality_rtree r
            JOIN municipalities m ON m.id = r.id
            WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ?
            ORDER BY m.istat_code
            """,
            (lon, lon, lat, lat),
        )
        matches = []
        for candidate in candidates:
            row = dict(candidate)
            shape = ogr.CreateGeometryFromWkb(row.pop("geom"))
            if shape.Intersects(point):
                matches.append(row)
        return matches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="Download official ISTAT inputs and build the catalog")
    build.add_argument("output", type=Path)
    build.add_argument("--region-code", default="03")
    build.add_argument("--boundaries", type=Path, help="Local copy of the official generalized ISTAT ZIP")
    build.add_argument("--registry", type=Path, help="Local copy of the official ISTAT XLSX")
    lookup = commands.add_parser("locate", help="Find municipalities intersecting a WGS84 coordinate")
    lookup.add_argument("catalog", type=Path)
    lookup.add_argument("lon", type=float)
    lookup.add_argument("lat", type=float)
    args = parser.parse_args()
    if args.command == "build":
        result = build_catalog(
            args.output, region_code=args.region_code, boundaries=args.boundaries, registry=args.registry,
        )
        result.pop("municipalities")
    else:
        result = locate(args.catalog, args.lon, args.lat)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
