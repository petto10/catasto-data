import hashlib
import io
import socket
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from catasto.source import Region, SourceError, download_source, iter_area_archives, iter_area_municipalities, load_region


def zip_bytes(entries, year=2025):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in entries:
            archive.writestr(zipfile.ZipInfo(name, (year, 1, 1, 0, 0, 0)), payload)
    return buffer.getvalue()


def regional_zip(*, year=2025, partial=False, bad_crc=False, parcel_gml=b"<parcel/>"):
    como = zip_bytes(
        [("nested/C933_COMO_ple.gml", parcel_gml), ("nested/C933_COMO_map.gml", b"<zoning/>")],
        year,
    )
    if bad_crc:
        como = como.replace(b"<parcel/>", b"<failed/>")
    areas = [("region/CO.zip", zip_bytes([("C933_COMO.zip", como)], year))]
    if not partial:
        milano = zip_bytes([("F205_MILANO_ple.gml", b"<parcel/>")], year)
        areas.append(("region/MI.zip", zip_bytes([("F205_MILANO.zip", milano)], year)))
    return zip_bytes(areas, year)


class SourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.archive = self.directory / "region.zip"
        self.work = self.directory / "stage"
        self.region = Region("test", "Test", "https://example.invalid/", {"CO": "Como", "MI": "Milano e Monza e Brianza"})

    def como_municipalities(self, codes):
        for area in iter_area_archives(self.region, self.archive, self.work, areas=["CO"]):
            yield from iter_area_municipalities(self.region, "CO", area.path, self.work, codes=codes)

    def test_select_municipality_and_ignore_zip_timestamps_in_content_fingerprint(self):
        self.assertEqual(load_region("LOMBARDIA").areas["MI"], "Milano e Monza e Brianza")
        fingerprints = []
        for year in (2024, 2025):
            self.archive.write_bytes(regional_zip(year=year))
            for municipality in self.como_municipalities(["c933"]):
                self.assertEqual(municipality.area_code, "CO")
                self.assertEqual(municipality.cadastral_code, "C933")
                self.assertEqual(municipality.source_name, "COMO")
                self.assertEqual(municipality.archive_member, "C933_COMO.zip")
                self.assertEqual([path.read_bytes() for path in municipality.gml_files], [b"<zoning/>", b"<parcel/>"])
                fingerprints.append(municipality.source_sha256)
            self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(len(fingerprints), 2)
        self.assertEqual(fingerprints[0], fingerprints[1])

    def test_feature_collection_timestamp_does_not_change_content_fingerprint(self):
        fingerprints = []
        template = (
            b"<?xml version='1.0' encoding=\"UTF-8\" ?>\n"
            b'<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"\n'
            b'   timeStamp="%s" numberMatched="1"><wfs:member timeStamp="%s"/></wfs:FeatureCollection>'
        )
        for root_year, child_year in ((2025, 2024), (2026, 2024), (2026, 2025)):
            timestamp = b"%d-09-22T09:50:05"
            gml = template % (timestamp % root_year, timestamp % child_year)
            self.archive.write_bytes(regional_zip(parcel_gml=gml))
            for municipality in self.como_municipalities(["C933"]):
                self.assertEqual(municipality.gml_files[1].read_bytes(), gml)
                fingerprints.append((municipality.source_sha256, municipality.content_sha256))
        original, new_export, changed_feature = fingerprints
        self.assertNotEqual(original[0], new_export[0])
        self.assertEqual(original[1], new_export[1])
        self.assertNotEqual(new_export[1], changed_feature[1])

    def test_partial_archive_requires_explicit_opt_in(self):
        self.archive.write_bytes(regional_zip(partial=True))
        with self.assertRaisesRegex(SourceError, "missing.*MI"):
            list(iter_area_archives(self.region, self.archive, self.work, areas=["CO"]))
        for area in iter_area_archives(self.region, self.archive, self.work, areas=["CO"], allow_partial=True):
            self.assertEqual(area.area_code, "CO")
            self.assertEqual(area.size_bytes, area.path.stat().st_size)
            self.assertEqual(area.sha256, hashlib.sha256(area.path.read_bytes()).hexdigest())
        self.assertEqual(list(self.work.iterdir()), [])

    def test_missing_municipality_is_reported(self):
        self.archive.write_bytes(regional_zip())
        with self.assertRaisesRegex(SourceError, "Z999"):
            list(self.como_municipalities(["Z999"]))

    def test_nested_crc_error_is_detected(self):
        self.archive.write_bytes(regional_zip(bad_crc=True))
        with self.assertRaisesRegex(zipfile.BadZipFile, "Bad CRC-32.*C933_COMO_ple.gml"):
            list(self.como_municipalities(["C933"]))

    def test_zip_path_traversal_is_rejected(self):
        self.archive.write_bytes(zip_bytes([("../CO.zip", b"archive")]))
        with self.assertRaisesRegex(SourceError, "Unsafe ZIP entry"):
            list(iter_area_archives(self.region, self.archive, self.work))

    def test_official_delivery_fallback_retries_truncation_and_accepts_not_modified(self):
        payload = regional_zip()

        class Handler(BaseHTTPRequestHandler):
            attempts = 0
            canonical_requests = 0
            etag = '"test-edition"'
            last_modified = "Wed, 23 Sep 2026 19:39:56 GMT"

            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/official":
                    Handler.canonical_requests += 1
                    self.send_response(403)
                    self.end_headers()
                    return
                if (
                    self.headers.get("If-None-Match") == Handler.etag
                    or self.headers.get("If-Modified-Since") == Handler.last_modified
                ):
                    self.send_response(304)
                    self.send_header("ETag", Handler.etag)
                    self.end_headers()
                    return
                Handler.attempts += 1
                self.send_response(200)
                self.send_header("ETag", Handler.etag)
                self.send_header("Last-Modified", Handler.last_modified)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if Handler.attempts == 1:
                    self.wfile.write(payload[:30])
                    self.connection.shutdown(socket.SHUT_WR)
                else:
                    self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                region = Region(
                    "test", "Test", f"{base_url}/official", self.region.areas, f"{base_url}/download.zip"
                )
                expected_sha256 = hashlib.sha256(payload).hexdigest()
                with patch("catasto.source.time.sleep"):
                    downloaded = download_source(region, self.archive, expected_sha256=expected_sha256, timeout=5)
                self.assertEqual(downloaded.sha256, expected_sha256)
                self.assertEqual(downloaded.size_bytes, len(payload))
                self.assertEqual(downloaded.etag, '"test-edition"')
                self.assertEqual(downloaded.last_modified, Handler.last_modified)
                self.assertEqual(downloaded.effective_url, region.download_url)
                self.assertEqual(Handler.attempts, 2)
                self.assertEqual(Handler.canonical_requests, 1)
                self.assertEqual(self.archive.read_bytes(), payload)

                unchanged = download_source(region, self.archive, etag=downloaded.etag, timeout=5)
                self.assertTrue(unchanged.not_modified)
                self.assertEqual(unchanged.effective_url, region.download_url)
                self.assertEqual(Handler.attempts, 2)
                self.assertEqual(Handler.canonical_requests, 2)
                self.assertEqual(self.archive.read_bytes(), payload)

                Handler.etag = '"changed-etag"'
                with patch("catasto.source.time.sleep"):
                    changed = download_source(
                        region, self.archive, etag=downloaded.etag, last_modified=downloaded.last_modified, timeout=5
                    )
                self.assertFalse(changed.not_modified)
                self.assertEqual(changed.etag, Handler.etag)
                self.assertEqual(Handler.attempts, 3)
                self.assertEqual(Handler.canonical_requests, 3)
            finally:
                server.shutdown()
                thread.join()
