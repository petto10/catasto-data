from pathlib import Path
import sqlite3
import tempfile
import unittest
from zipfile import ZipFile

from osgeo import ogr, osr

from catasto.catalog import REGISTRY_FIELDS, _write_catalog, build_catalog, locate


class CatalogLookupTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "catalog.sqlite"
        regions = {
            "013001": (
                "A001",
                "POLYGON ((8 45, 9 45, 9 46, 8 46, 8 45), "
                "(8.2 45.2, 8.2 45.8, 8.8 45.8, 8.8 45.2, 8.2 45.2))",
            ),
            "013002": ("A002", "POLYGON ((9 45, 10 45, 10 46, 9 46, 9 45))"),
        }
        rows = {}
        for istat_code, (cadastral_code, wkt) in regions.items():
            geometry = ogr.CreateGeometryFromWkt(wkt)
            west, east, south, north = geometry.GetEnvelope()
            fields = {
                "istat_code": istat_code,
                "name": cadastral_code,
                "province_code": "CO",
                "cadastral_code": cadastral_code,
                "admin_istat_code": istat_code,
                "admin_name": cadastral_code,
                "admin_cadastral_code": cadastral_code,
            }
            rows[istat_code] = (fields, [west, south, east, north], bytes(geometry.ExportToIsoWkb()))
        _write_catalog(self.path, rows, {})

    def test_exact_lookup_after_spatial_index_including_hole_and_shared_border(self):
        self.assertEqual(["A001"], [row["cadastral_code"] for row in locate(self.path, 8.1, 45.1)])
        self.assertEqual([], locate(self.path, 8.5, 45.5))
        self.assertEqual(["A001", "A002"], [row["cadastral_code"] for row in locate(self.path, 9, 45.5)])
        self.assertEqual([], locate(self.path, 7, 45.5))

    def test_invalid_queries(self):
        with self.assertRaises(ValueError):
            locate(self.path, float("nan"), 45)
        with self.assertRaises(ValueError):
            locate(self.path, 9, 100)
        missing = self.path.with_name("missing.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            locate(missing, 9, 45)
        self.assertFalse(missing.exists())


class CatalogBuildTest(unittest.TestCase):
    def test_build_reconciles_documented_incorporation_and_reports_unknown_codes(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            boundaries = directory / "boundaries.zip"
            registry = directory / "registry.xlsx"
            self.write_boundaries(directory, boundaries)
            self.write_registry(registry)

            first = directory / "first.sqlite"
            second = directory / "second.sqlite"
            result = build_catalog(first, boundaries=boundaries, registry=registry)
            self.assertEqual(result, build_catalog(second, boundaries=boundaries, registry=registry))
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(3, result["count"])
            self.assertEqual(1, result["active_count"])
            self.assertEqual(["018099"], result["unmatched_boundary_codes"])
            self.assertEqual(["018099"], result["repaired_boundary_codes"])
            self.assertEqual([], result["registry_without_boundaries"])
            self.assertEqual("Montalto Pavese", result["municipalities"]["E608"]["admin_name"])
            former = locate(first, 8.5, 45.5)[0]
            self.assertEqual("E608", former["cadastral_code"])
            self.assertEqual("F417", former["admin_cadastral_code"])
            self.assertIsNone(locate(first, 10.5, 45.25)[0]["cadastral_code"])

    def write_boundaries(self, directory, archive_path):
        basename = "Com01012026_g_WGS84"
        driver = ogr.GetDriverByName("ESRI Shapefile")
        dataset = driver.CreateDataSource(str(directory / (basename + ".shp")))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        layer = dataset.CreateLayer(basename, srs, ogr.wkbPolygon)
        for field, kind in (("PRO_COM_T", ogr.OFTString), ("COMUNE", ogr.OFTString), ("COD_REG", ogr.OFTInteger)):
            self.assertEqual(0, layer.CreateField(ogr.FieldDefn(field, kind)))
        for left, code, name in ((8, "018082", "Lirio"), (9, "018094", "Montalto Pavese"), (10, "018099", "Other")):
            feature = ogr.Feature(layer.GetLayerDefn())
            right = left + 1
            if code == "018099":
                wkt = f"POLYGON (({left} 45, {right} 46, {left} 46, {right} 45, {left} 45))"
            else:
                wkt = f"POLYGON (({left} 45, {right} 45, {right} 46, {left} 46, {left} 45))"
            feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
            feature.SetField("PRO_COM_T", code)
            feature.SetField("COMUNE", name)
            feature.SetField("COD_REG", 3)
            self.assertEqual(0, layer.CreateFeature(feature))
        layer = None
        dataset = None
        with ZipFile(archive_path, "w") as archive:
            for path in sorted(directory.glob(f"{basename}.*")):
                archive.write(path, path.name)

    def write_registry(self, path):
        driver = ogr.GetDriverByName("XLSX")
        dataset = driver.CreateDataSource(str(path))
        layer = dataset.CreateLayer("Registry", geom_type=ogr.wkbNone)
        for column in REGISTRY_FIELDS.values():
            self.assertEqual(0, layer.CreateField(ogr.FieldDefn(column, ogr.OFTString)))
        values = {
            "region_code": "03",
            "istat_code": "018094",
            "name": "Montalto Pavese",
            "province_code": "PV",
            "cadastral_code": "F417",
        }
        feature = ogr.Feature(layer.GetLayerDefn())
        for name, value in values.items():
            feature.SetField(REGISTRY_FIELDS[name], value)
        self.assertEqual(0, layer.CreateFeature(feature))
