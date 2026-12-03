"""Write the original-coordinate GeoPackage and a separate rendering archive."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()
osr.UseExceptions()

LAYERS = {
    "cadastralparcel": ("particelle", "NATIONALCADASTRALREFERENCE"),
    "cadastralzoning": ("fogli", "NATIONALCADASTRALZONINGREFERENCE"),
}
KEY_FIELDS = {
    "catasto_comune": ogr.OFTString,
    "catasto_sezione": ogr.OFTString,
    "catasto_foglio": ogr.OFTInteger,
    "catasto_allegato": ogr.OFTString,
    "catasto_sviluppo": ogr.OFTString,
    "catasto_particella": ogr.OFTString,
}
RAW_ID_FIELDS = (
    "gml_id",
    "INSPIREID_LOCALID",
    "INSPIREID_NAMESPACE",
    "ADMINISTRATIVEUNIT",
    "LABEL",
)
REFERENCE = re.compile(
    r"(?P<code>[A-Z][0-9]{3})(?P<section>[A-Z_])(?P<sheet>[0-9]{4})"
    r"(?P<annex>[A-Z0-9])(?P<extension>[A-Z0-9])(?:\.(?P<parcel>[^.\r\n]+))?",
    re.ASCII,
)

GML_OPTIONS = (
    "DOWNLOAD_SCHEMA=NO",
    "EXPOSE_GML_ID=YES",
    "GML_ATTRIBUTES_TO_OGR_FIELDS=YES",
    "INVERT_AXIS_ORDER_IF_LAT_LONG=YES",
    "WRITE_GFS=NO",
)

RENDER_MINZOOM = 12
RENDER_MAXZOOM = 16
RENDER_LAYERS = {
    "particelle": {"minzoom": 13},
    "fogli": {"minzoom": RENDER_MINZOOM},
}


def traditional_order(srs: osr.SpatialReference) -> osr.SpatialReference:
    srs = srs.Clone()
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def wgs84() -> osr.SpatialReference:
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    return traditional_order(srs)


def parcel_key(value: str) -> str:
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return value.lstrip("0") or "0"
    return value.upper()


def parse_reference(
    reference: str, cadastral_code: str, *, is_parcel: bool
) -> tuple[str, str, int, str, str, str | None]:
    match = REFERENCE.fullmatch(reference)
    token = match["parcel"] if match else None
    if not match or match["code"] != cadastral_code or (token is not None) != is_parcel or (
        token is not None and not token.strip()
    ):
        raise ValueError(f"Riferimento catastale inatteso per {cadastral_code}: {reference!r}")
    return (
        match["code"],
        match["section"].replace("_", ""),
        int(match["sheet"]),
        match["annex"],
        match["extension"],
        parcel_key(token) if token is not None else None,
    )


def _hash_feature(digest, feature: ogr.Feature, id_fields: tuple[str, ...]) -> None:
    identifiers = [feature.GetField(field) for field in id_fields]
    digest.update(json.dumps(identifiers, ensure_ascii=False).encode("utf-8"))
    digest.update(feature.GetGeometryRef().ExportToIsoWkb(ogr.wkbNDR))


def _make_layer(
    destination, name: str, source: ogr.Layer, srs: osr.SpatialReference
) -> ogr.Layer:
    layer = destination.CreateLayer(
        name, srs, ogr.wkbUnknown, options=["SPATIAL_INDEX=YES", "FID=fid", "GEOMETRY_NAME=geom"]
    )
    fields = source.GetLayerDefn()
    for i in range(fields.GetFieldCount()):
        field = fields.GetFieldDefn(i)
        if field.GetName().lower() in {"fid", "geom", *KEY_FIELDS}:
            raise ValueError(f"Nome di campo GML riservato: {field.GetName()}")
        layer.CreateField(field, approx_ok=0)
    for field, kind in KEY_FIELDS.items():
        layer.CreateField(ogr.FieldDefn(field, kind))
    return layer


def _copy_layer(destination, source: ogr.Layer, code: str, layer_name: str, ref_field: str) -> dict:
    srs = source.GetSpatialRef()
    if srs is None or source.GetLayerDefn().GetGeomFieldCount() != 1:
        raise ValueError(f"CRS mancante o geometrie multiple in {source.GetName()}")
    srs = traditional_order(srs)
    id_fields = (*RAW_ID_FIELDS, ref_field)
    for field in id_fields:
        if source.GetLayerDefn().GetFieldIndex(field) < 0:
            raise ValueError(f"Campo richiesto mancante in {source.GetName()}: {field}")

    layer = _make_layer(destination, layer_name, source, srs)
    definition = layer.GetLayerDefn()
    digest = hashlib.sha256()
    count = 0
    invalid_count = 0
    for original in source:
        reference = original.GetField(ref_field)
        if not isinstance(reference, str) or not reference:
            raise ValueError(f"Riferimento mancante in {source.GetName()}, FID {original.GetFID()}")
        if any(original.GetField(field) in ("", None) for field in RAW_ID_FIELDS):
            raise ValueError(f"Identificatore GML mancante per {reference}")
        if original.GetField("ADMINISTRATIVEUNIT") != code:
            raise ValueError(f"Comune GML inatteso per {reference}")
        key = parse_reference(reference, code, is_parcel=layer_name == "particelle")
        geometry = original.GetGeometryRef()
        if geometry is None or geometry.IsEmpty() or ogr.GT_Flatten(geometry.GetGeometryType()) not in (
            ogr.wkbPolygon, ogr.wkbMultiPolygon,
        ):
            raise ValueError(f"Geometria poligonale mancante per {reference}")
        if not all(map(math.isfinite, geometry.GetEnvelope())):
            raise ValueError(f"Coordinate non finite per {reference}")

        # Keep the original geometry. Invalid source polygons are tracked so
        # clients can apply the chosen topological policy outside this layer.
        gdal.PushErrorHandler("CPLQuietErrorHandler")
        try:
            invalid_count += not geometry.IsValid()
        finally:
            gdal.PopErrorHandler()

        target = ogr.Feature(definition)
        target.SetFrom(original, 0)
        for field, value in zip(KEY_FIELDS, key, strict=True):
            if value is not None:
                target.SetField(field, value)
        layer.CreateFeature(target)
        _hash_feature(digest, original, id_fields)
        count += 1

    if not count:
        raise ValueError(f"Livello vuoto: {source.GetName()}")
    return {
        "count": count,
        "digest": digest.hexdigest(),
        "id_fields": id_fields,
        "invalid_count": invalid_count,
        "srs": srs,
    }


def _open_input(path: Path):
    if path.suffix.lower() == ".gml":
        return gdal.OpenEx(
            str(path), gdal.OF_VECTOR, allowed_drivers=["GML"], open_options=list(GML_OPTIONS)
        )
    raise ValueError(f"Formato di input inatteso: {path.name}")


def _write_geopackage(paths: Sequence[Path], code: str, path: Path) -> dict:
    destination = gdal.GetDriverByName("GPKG").Create(str(path), 0, 0, 0, gdal.GDT_Unknown)
    source_layers = {}
    destination.StartTransaction()
    try:
        for input_path in paths:
            dataset = _open_input(input_path)
            if dataset is None or dataset.GetLayerCount() == 0:
                raise ValueError(f"Nessun livello GML leggibile in {input_path.name}")
            for layer_index in range(dataset.GetLayerCount()):
                source = dataset.GetLayerByIndex(layer_index)
                layer = LAYERS.get(source.GetName().casefold())
                if layer is None:
                    raise ValueError(f"Livello GML non riconosciuto: {source.GetName()}")
                name, ref_field = layer
                if name in source_layers:
                    raise ValueError(f"Livello GML duplicato in {code}: {name}")
                source_layers[name] = _copy_layer(destination, source, code, name, ref_field)
            source = None
            dataset = None
        if source_layers.keys() != {"particelle", "fogli"}:
            raise ValueError(f"I livelli GML di {code} devono contenere particelle e fogli")
        destination.CommitTransaction()
    except Exception:
        destination.RollbackTransaction()
        raise
    finally:
        destination.Close()
    return source_layers


def _validate_geopackage(path: Path, expected: dict) -> list[float]:
    bounding_boxes = []
    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR, allowed_drivers=["GPKG"])
    for name, metadata in expected.items():
        layer = dataset.GetLayerByName(name)
        srs = traditional_order(layer.GetSpatialRef())
        if not srs.IsSame(metadata["srs"]):
            raise ValueError(f"CRS modificato nel GeoPackage: {name}")
        xmin, xmax, ymin, ymax = layer.GetExtent()
        bounds = osr.CoordinateTransformation(srs, wgs84()).TransformBounds(xmin, ymin, xmax, ymax, 21)
        west, south, east, north = bounds
        if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
            raise ValueError(f"Estensione WGS84 non valida: {name}, {bounds}")
        bounding_boxes.append(bounds)

        digest = hashlib.sha256()
        for feature in layer:
            _hash_feature(digest, feature, metadata["id_fields"])
        if digest.hexdigest() != metadata["digest"]:
            raise ValueError(f"Geometrie o identificatori modificati nel GeoPackage: {name}")
    layer = None
    dataset.Close()

    with closing(sqlite3.connect(path)) as db, db:
        for name, metadata in expected.items():
            count = db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            rtree_count = db.execute(f"SELECT count(*) FROM rtree_{name}_geom").fetchone()[0]
            if count != metadata["count"] or count != rtree_count:
                raise ValueError(f"Conteggio o indice spaziale incoerente: {name}")
        db.execute(
            "CREATE INDEX particelle_lookup ON particelle "
            "(catasto_comune, catasto_sezione, catasto_foglio, catasto_particella)"
        )
        db.execute(
            "CREATE INDEX particelle_lookup_senza_sezione ON particelle "
            "(catasto_comune, catasto_foglio, catasto_particella)"
        )
        db.execute(
            "CREATE INDEX particelle_riferimento "
            "ON particelle (NATIONALCADASTRALREFERENCE)"
        )
        db.execute("CREATE INDEX fogli_riferimento ON fogli (NATIONALCADASTRALZONINGREFERENCE)")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"GeoPackage non integro: {path.name}")

    return [
        min(bounds[0] for bounds in bounding_boxes),
        min(bounds[1] for bounds in bounding_boxes),
        max(bounds[2] for bounds in bounding_boxes),
        max(bounds[3] for bounds in bounding_boxes),
    ]


def pmtiles_source_layers(path: Path) -> tuple[str, ...]:
    """Return the names to use as MapLibre source-layer values."""
    with path.open("rb") as stream:
        if stream.read(8) != b"PMTiles\x03":
            raise ValueError(f"Archivio PMTiles v3 non valido: {path.name}")
    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR, allowed_drivers=["PMTiles"])
    try:
        names = []
        for layer_index in range(dataset.GetLayerCount()):
            layer = dataset.GetLayerByIndex(layer_index)
            if layer.GetNextFeature() is None:
                raise ValueError(f"Livello PMTiles vuoto: {layer.GetName()}")
            names.append(layer.GetName())
        return tuple(names)
    finally:
        layer = None
        dataset.Close()


def _write_pmtiles(gpkg: Path, pmtiles: Path, code: str) -> None:
    options = [
        f"NAME=Catasto {code}",
        "DESCRIPTION=Cartografia catastale — Fonte: Agenzia delle Entrate, CC BY 4.0",
        f"MINZOOM={RENDER_MINZOOM}",
        f"MAXZOOM={RENDER_MAXZOOM}",
        "SIMPLIFICATION=1",
        "SIMPLIFICATION_MAX_ZOOM=0",
        f"CONF={json.dumps(RENDER_LAYERS)}",
    ]
    dataset = gdal.VectorTranslate(
        str(pmtiles),
        str(gpkg),
        format="PMTiles",
        layers=list(RENDER_LAYERS),
        selectFields=["LABEL", *KEY_FIELDS],
        makeValid=True,
        datasetCreationOptions=options,
    )
    if dataset is None:
        raise ValueError(f"Scrittura PMTiles fallita: {code}")
    dataset.Close()
    if set(pmtiles_source_layers(pmtiles)) != RENDER_LAYERS.keys():
        raise ValueError(f"Livelli PMTiles mancanti: {code}")


def build_municipality(
    gml_paths: Sequence[Path], cadastral_code: str, output_dir: Path, *, render: bool = True
) -> dict:
    """Build and validate a municipality. Output paths must be unused."""
    if not re.fullmatch(r"[A-Z][0-9]{3}", cadastral_code, re.ASCII):
        raise ValueError(f"Codice catastale non valido: {cadastral_code}")
    output_dir.mkdir(parents=True, exist_ok=True)
    names = ["catasto.gpkg", "catasto.pmtiles"] if render else ["catasto.gpkg"]
    if any((output_dir / name).exists() for name in names):
        raise FileExistsError(f"Il pacchetto di {cadastral_code} esiste già in {output_dir}")

    with TemporaryDirectory(prefix="conversion-", dir=output_dir) as temporary:
        temporary = Path(temporary)
        gpkg = temporary / names[0]
        with gdal.config_options({"GDAL_NUM_THREADS": "2", "GML_FIELDTYPES": "ALWAYS_STRING",
                                  "GML_SKIP_RESOLVE_ELEMS": "ALL", "PROJ_NETWORK": "OFF"}):
            layers = _write_geopackage(gml_paths, cadastral_code, gpkg)
            bbox = _validate_geopackage(gpkg, layers)
            if render:
                _write_pmtiles(gpkg, temporary / names[1], cadastral_code)
        sizes = {name: (temporary / name).stat().st_size for name in names}
        for name in names:
            (temporary / name).rename(output_dir / name)

    return {
        "bbox": bbox,
        "layers": {name: detail["count"] for name, detail in layers.items()},
        "parcel_count": layers["particelle"]["count"],
        "source_crs": {
            name: f"{srs.GetAuthorityName(None)}:{srs.GetAuthorityCode(None)}"
            if srs.GetAuthorityCode(None) else srs.ExportToWkt()
            for name, detail in layers.items()
            for srs in (detail["srs"],)
        },
        "invalid_geometries": {name: detail["invalid_count"] for name, detail in layers.items()},
        "size_bytes": sizes,
    }
