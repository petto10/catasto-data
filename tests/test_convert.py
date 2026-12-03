"""Small synthetic INSPIRE fixture for reproducible conversion checks."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from osgeo import ogr

from catasto.convert import build_municipality, pmtiles_source_layers
from catasto.query import locate, search

SRS = "urn:ogc:def:crs:EPSG::6706"
COLLECTION = (
    '<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"'
    ' xmlns:gml="http://www.opengis.net/gml/3.2"'
    ' xmlns:CP="http://mapserver.gis.umn.edu/mapserver">'
    "{members}</wfs:FeatureCollection>"
)


def _ring(west: float, south: float, east: float, north: float) -> str:
    # The source GML declares EPSG order (latitude, longitude).
    points = ((south, west), (south, east), (north, east), (north, west), (south, west))
    return ' '.join(f"{latitude} {longitude}" for latitude, longitude in points)


def _polygon(identifier: str, exterior: str, interior: str | None = None) -> str:
    def boundary(name: str, coordinates: str) -> str:
        return (
            f"<gml:{name}><gml:LinearRing><gml:posList srsDimension=\"2\">{coordinates}"
            f"</gml:posList></gml:LinearRing></gml:{name}>"
        )

    shell = boundary("exterior", exterior)
    hole = boundary("interior", interior) if interior is not None else ""
    return f'<gml:Polygon gml:id="{identifier}" srsName="{SRS}">{shell}{hole}</gml:Polygon>'


def _feature(layer: str, ref: str, label: str, geometry: str) -> str:
    namespace = "IT.AGE.PLA." if layer == "CadastralParcel" else "IT.AGE.MAP."
    reference_field = (
        "NATIONALCADASTRALREFERENCE" if layer == "CadastralParcel"
        else "NATIONALCADASTRALZONINGREFERENCE"
    )
    identifier = namespace + ref
    return (
        f'<wfs:member><CP:{layer} gml:id="{layer}.{identifier}">'
        f"<CP:msGeometry>{geometry}</CP:msGeometry>"
        f"<CP:INSPIREID_LOCALID>{identifier}</CP:INSPIREID_LOCALID>"
        f"<CP:INSPIREID_NAMESPACE>{namespace}</CP:INSPIREID_NAMESPACE>"
        f"<CP:LABEL>{label}</CP:LABEL>"
        f"<CP:{reference_field}>{ref}</CP:{reference_field}>"
        f"<CP:ADMINISTRATIVEUNIT>C933</CP:ADMINISTRATIVEUNIT></CP:{layer}></wfs:member>"
    )


def _fixture(directory: Path) -> list[Path]:
    geometry = _polygon("parcel.1", _ring(9, 45, 9.02, 45.02), _ring(9.004, 45.004, 9.012, 45.012))
    separate_parts = (
        _polygon("parcel.2.1", _ring(9.02, 45, 9.03, 45.02)),
        _polygon("parcel.2.2", _ring(9.04, 45, 9.05, 45.01)),
    )
    multipart = (
        f'<gml:MultiSurface gml:id="parcel.2" srsName="{SRS}">'
        + "".join(f"<gml:surfaceMember>{part}</gml:surfaceMember>" for part in separate_parts)
        + "</gml:MultiSurface>"
    )
    zoning = _polygon("sheet", _ring(9, 45, 9.05, 45.02))
    fraction = _polygon("parcel.3", _ring(9.033, 45.014, 9.038, 45.018))
    parcel = directory / "C933_COMO_PLE.gml"
    parcel.write_text(
        COLLECTION.format(members=(
            _feature("CadastralParcel", "C933A0104A0.7", "0007", geometry)
            + _feature("CadastralParcel", "C933_010400.ACQUA001", "ACQUA001", multipart)
            + _feature("CadastralParcel", "C933A010400.1176 1/2", "1176 1/2", fraction)
        )),
        encoding="utf-8",
    )
    sheet = directory / "C933_COMO_MAP.gml"
    sheet.write_text(
        COLLECTION.format(members=_feature("CadastralZoning", "C933A0104A0", "0104", zoning)),
        encoding="utf-8",
    )
    return [parcel, sheet]


class MunicipalityConversionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temporary = TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        cls.output_dir = directory / "output"
        cls.result = build_municipality(_fixture(directory), "C933", cls.output_dir)
        cls.gpkg = cls.output_dir / "catasto.gpkg"

    def test_native_coordinate_order_and_original_geometry(self) -> None:
        self.assertEqual(self.result["layers"], {"fogli": 1, "particelle": 3})
        self.assertEqual(self.result["source_crs"], {"fogli": "EPSG:6706", "particelle": "EPSG:6706"})
        for value, expected in zip(self.result["bbox"], [9, 45, 9.05, 45.02], strict=True):
            self.assertAlmostEqual(value, expected, places=6)
        dataset = ogr.Open(str(self.gpkg))
        layer = dataset.GetLayerByName("particelle")
        first = layer.GetNextFeature()
        polygon = first.GetGeometryRef()
        self.assertEqual(polygon.GetGeometryCount(), 2)
        self.assertEqual(polygon.GetGeometryRef(0).GetPoint_2D(0), (9.0, 45.0))
        second = layer.GetNextFeature()
        multisurface = second.GetGeometryRef()
        self.assertEqual(multisurface.GetGeometryName(), "MULTIPOLYGON")
        self.assertEqual(multisurface.GetGeometryCount(), 2)

    def test_search_identifiers_and_indexes(self) -> None:
        integer = search(self.gpkg, "c933", "a", "0104", 7)
        self.assertEqual(len(integer), 1)
        self.assertEqual(integer[0]["gml_id"], "CadastralParcel.IT.AGE.PLA.C933A0104A0.7")
        self.assertEqual(integer[0]["LABEL"], "0007")
        self.assertEqual(integer[0]["catasto_allegato"], "A")
        self.assertEqual(integer[0]["catasto_sviluppo"], "0")
        water = search(self.gpkg, "C933", "_", 104, "acqua001")
        self.assertEqual(water[0]["NATIONALCADASTRALREFERENCE"], "C933_010400.ACQUA001")
        fraction = search(self.gpkg, "C933", "A", 104, "1176 1/2")
        self.assertEqual(fraction[0]["NATIONALCADASTRALREFERENCE"], "C933A010400.1176 1/2")
        self.assertEqual(len(search(self.gpkg, "C933", sheet=104)), 3)
        self.assertEqual(search(self.gpkg, "C933", "B", 104, 7), [])
        with closing(sqlite3.connect(self.gpkg)) as db:
            self.assertIn("particelle_lookup", {row[1] for row in db.execute("PRAGMA index_list(particelle)")})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rtree_particelle_geom").fetchone()[0], 3)

    def test_locate_holes_multipart_and_shared_boundary(self) -> None:
        self.assertEqual(locate(self.gpkg, 9.007, 45.007), [])
        self.assertEqual(locate(self.gpkg, 9.035, 45.005), [])
        self.assertEqual(locate(self.gpkg, 9.002, 45.002)[0]["catasto_particella"], "7")
        self.assertEqual(locate(self.gpkg, 9.044, 45.005)[0]["catasto_particella"], "ACQUA001")
        self.assertEqual(
            {entry["catasto_particella"] for entry in locate(self.gpkg, 9.02, 45.005)},
            {"7", "ACQUA001"},
        )

    def test_pmtiles_layers(self) -> None:
        pmtiles = self.output_dir / "catasto.pmtiles"
        self.assertEqual(self.result["size_bytes"][pmtiles.name], pmtiles.stat().st_size)
        self.assertEqual(set(pmtiles_source_layers(pmtiles)), {"fogli", "particelle"})
