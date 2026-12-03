from argparse import Namespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from catasto import pipeline, releases


class PipelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.plan = self.directory / "plan"
        self.plan.mkdir()
        self.reports = self.directory / "reports"
        self.reports.mkdir()
        self.catalog = self.plan / "comuni-lombardia.sqlite"
        self.catalog.write_bytes(b"catalog fixture")
        self.target = "a" * 40
        self.repo = "owner/repo"

    def test_split_reassembles_verified_zip(self):
        file = self.directory / "sample.txt"
        file.write_text("test data", encoding="utf-8")
        package = self.directory / "sample.zip"
        pipeline.write_package(package, [(file, file.name)])
        original = package.read_bytes()
        parts = pipeline.package_parts(package, part_bytes=50)
        self.assertGreater(len(parts), 1)
        package.write_bytes(b"".join(part.read_bytes() for part in parts))
        self.assertEqual(package.read_bytes(), original)
        with zipfile.ZipFile(package) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.read("sample.txt"), b"test data")

    def _plan(self, previous=None):
        data = {
            "publish": True,
            "region": "lombardia",
            "region_name": "Lombardia",
            "istat_region": "03",
            "previous": previous,
            "builds": ["CO"],
            "catalog": {
                "file": self.catalog.name,
                "fingerprint": "new-catalog",
                "municipalities": {"A898": {"name": "Bizzarone", "istat_code": "013024"}},
                **pipeline.asset_metadata(self.catalog),
            },
            "area_sources": {"CO": {"sha256": "source-co", "size_bytes": 100}},
            "source": {"sha256": "source-lombardia"},
            "build_revision": "revision",
        }
        area = {
            "area_code": "CO",
            "name": "Como",
            "source": data["area_sources"]["CO"],
            "bbox": [8, 45, 9, 46],
            "municipalities": {"A898": {"archive_name": "BIZZARONE"}},
            "aggregate": None,
            "staged_releases": {"dati-lombardia-co-stage": {"catasto.zip": {"sha256": "example"}}},
            "rebuilt": 1,
        }
        pipeline.write_json(self.plan / "plan.json", data)
        pipeline.write_json(self.reports / "area-CO.json", area)

    def test_public_manifest_is_last_and_preserves_other_regions(self):
        previous = {"schema_version": 1, "regions": {"altro": {"name": "Altro"}}}
        self._plan(previous)
        published = []

        def stage(repo, tag, paths, *, title, notes, target):
            return {path.name: {**pipeline.asset_metadata(path), "url": releases.asset_url(repo, tag, path.name)}
                    for path in paths}

        def publish(repo, tag, *, expected):
            self.assertTrue(expected)
            published.append(tag)

        def publish_catalog(repo, tag, manifest, *, target):
            self.assertEqual(published, ["dati-lombardia-co-stage", "comuni-lombardia-1"])
            self.assertEqual(target, self.target)
            data = pipeline.read_json(manifest)
            self.assertEqual(data["regions"]["altro"], previous["regions"]["altro"])
            current = data["regions"]["lombardia"]
            self.assertEqual(current["areas"]["CO"]["municipalities"]["A898"]["name"], "Bizzarone")
            self.assertEqual(tag, "catalogo-1")

        with (
            patch.object(releases, "load_latest_manifest", return_value=previous),
            patch.object(releases, "stage_release", side_effect=stage),
            patch.object(releases, "publish_staged", side_effect=publish),
            patch.object(releases, "publish_manifest", side_effect=publish_catalog) as promote,
        ):
            pipeline.finalize(Namespace(plan=self.plan, reports=self.reports, repo=self.repo,
                                        version="1", target=self.target, output=self.directory / "out"))
            promote.assert_called_once()

    def test_failed_area_publication_keeps_previous_manifest(self):
        previous = {"schema_version": 1, "regions": {}}
        self._plan(previous)
        with (
            patch.object(releases, "load_latest_manifest", return_value=previous),
            patch.object(releases, "stage_release", return_value={self.catalog.name: {"sha256": "x"}}),
            patch.object(releases, "publish_staged", side_effect=RuntimeError("failed upload")),
            patch.object(releases, "publish_manifest") as promote,
        ):
            with self.assertRaisesRegex(RuntimeError, "failed upload"):
                pipeline.finalize(Namespace(plan=self.plan, reports=self.reports, repo=self.repo,
                                            version="1", target=self.target, output=self.directory / "out"))
            promote.assert_not_called()


if __name__ == "__main__":
    unittest.main()
