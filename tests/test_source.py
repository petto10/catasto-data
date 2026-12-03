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


def regional_zip(*, year=2025, partial=False, bad_crc=False):
    como = zip_bytes(
        [("nested/C933_COMO_ple.gml", b"<parcel/>"), ("nested/C933_COMO_map.gml", b"<zoning/>")],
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

    def test_download_retries_truncation_and_accepts_not_modified(self):
        payload = regional_zip()

        class Handler(BaseHTTPRequestHandler):
            attempts = 0

            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.headers.get("If-None-Match") == '"test-edition"':
                    self.send_response(304)
                    self.end_headers()
                    return
                Handler.attempts += 1
                self.send_response(200)
                self.send_header("ETag", '"test-edition"')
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
                region = Region("test", "Test", f"http://127.0.0.1:{server.server_port}/", self.region.areas)
                expected_sha256 = hashlib.sha256(payload).hexdigest()
                with patch("catasto.source.time.sleep"):
                    downloaded = download_source(region, self.archive, expected_sha256=expected_sha256, timeout=5)
                self.assertEqual(downloaded.sha256, expected_sha256)
                self.assertEqual(downloaded.size_bytes, len(payload))
                self.assertEqual(downloaded.etag, '"test-edition"')
                self.assertEqual(Handler.attempts, 2)
                self.assertEqual(self.archive.read_bytes(), payload)

                unchanged = download_source(region, self.archive, etag=downloaded.etag, timeout=5)
                self.assertTrue(unchanged.not_modified)
                self.assertEqual(Handler.attempts, 2)
                self.assertEqual(self.archive.read_bytes(), payload)
            finally:
                server.shutdown()
                thread.join()
