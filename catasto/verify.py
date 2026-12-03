"""Verify the ZIP, identifiers and spatial lookups for the Bizzarone pilot."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import zipfile

from . import catalog, convert, pipeline, query


BIZZARONE_REFERENCE = "A898_000400.1"
BIZZARONE_LON_LAT = (8.940744843221141, 45.835586)


def verify(directory, municipality, catalog_path=None):
    report = pipeline.read_json(directory / "area-CO.json")
    record = report["municipalities"][municipality]
    package = record["package"]
    with tempfile.TemporaryDirectory() as working:
        work = Path(working)
        archive_path = work / "package.zip"
        with archive_path.open("wb") as file:
            for part in package["assets"]:
                source = directory / part["name"]
                pipeline.verify_file(source, part)
                with source.open("rb") as input_file:
                    shutil.copyfileobj(input_file, file)
        pipeline.verify_file(archive_path, package)
        names = {"catasto.gpkg", "catasto.pmtiles", "pacchetto.json", "DATA-LICENSE.md"}
        with zipfile.ZipFile(archive_path) as archive:
            if len(archive.namelist()) != len(names) or set(archive.namelist()) != names or archive.testzip():
                raise ValueError("Contenuto o CRC del pacchetto non valido")
            archive.extractall(work)
        gpkg = work / "catasto.gpkg"
        pmtiles = work / "catasto.pmtiles"
        info = pipeline.read_json(work / "pacchetto.json")
        for path in (gpkg, pmtiles):
            if path.stat().st_size != info["size_bytes"][path.name]:
                raise ValueError(f"Dimensione errata di {path.name}")
        if municipality != info["cadastral_code"] or municipality != "A898":
            raise ValueError("La verifica con punto di controllo è definita per Bizzarone (A898)")
        with closing(sqlite3.connect(gpkg)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("GeoPackage non integro")
            if db.execute("SELECT COUNT(*) FROM rtree_particelle_geom").fetchone()[0] != info["parcel_count"]:
                raise ValueError("Copertura R-Tree incompleta")
        by_id = query.search(gpkg, municipality, section="", sheet=4, parcel="001")
        by_gps = query.locate(gpkg, *BIZZARONE_LON_LAT)
        if not any(row["NATIONALCADASTRALREFERENCE"] == BIZZARONE_REFERENCE for row in by_id):
            raise ValueError("La ricerca catastale non ha trovato la particella di controllo")
        if not any(row["NATIONALCADASTRALREFERENCE"] == BIZZARONE_REFERENCE for row in by_gps):
            raise ValueError("La ricerca GPS non ha trovato la particella di controllo")
        if query.locate(gpkg, 0, 0):
            raise ValueError("La ricerca GPS fuori dall'estensione ha trovato una particella")
        if set(convert.pmtiles_source_layers(pmtiles)) != {"particelle", "fogli"}:
            raise ValueError("Livelli della mappa incompleti")
        if catalog_path and not any(
            row["cadastral_code"] == municipality for row in catalog.locate(catalog_path, *BIZZARONE_LON_LAT)
        ):
            raise ValueError("Il catalogo non ha trovato Bizzarone al punto di controllo")
    return {
        "cadastral_code": municipality,
        "package": package,
        "layers": info["layers"],
        "source_crs": info["source_crs"],
        "invalid_geometries": info["invalid_geometries"],
        "file_size_bytes": info["size_bytes"],
        "bbox": info["bbox"],
        "check_reference": BIZZARONE_REFERENCE,
        "check_lon_lat": BIZZARONE_LON_LAT,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--municipality", default="A898")
    parser.add_argument("--catalog", type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.directory, args.municipality, args.catalog), indent=2))


if __name__ == "__main__":
    main()
