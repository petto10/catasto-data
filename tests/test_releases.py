import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from catasto import releases


REPO = "owner/catasto"
TAG = "dati-lombardia-co-1"


def remote_asset(name, description, *, url=None):
    return {
        "name": name,
        "state": "uploaded",
        "size": description["size_bytes"],
        "digest": f"sha256:{description['sha256']}",
        "browser_download_url": url or description["url"],
    }


class ReleasesTest(unittest.TestCase):
    def test_asset_size_limit_is_exclusive_before_any_network_call(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "a.zip"
            path.write_bytes(b"data")
            with patch.object(releases, "RELEASE_ASSET_LIMIT", 4), patch.object(releases, "_gh") as gh:
                with self.assertRaisesRegex(releases.ReleaseError, "inferiore a 2 GiB"):
                    releases.stage_release(REPO, TAG, [path])
            gh.assert_not_called()

    def test_partial_upload_retries_only_missing_files(self):
        with tempfile.TemporaryDirectory() as work:
            first, second = [Path(work) / name for name in ("a.zip", "b.zip")]
            for path in (first, second):
                path.write_bytes(path.name.encode())
            expected, files = releases._measure_assets(REPO, TAG, [first, second])
            remote = {name: remote_asset(name, metadata) for name, metadata in expected.items()}
            release = {"id": 5, "tag_name": TAG, "draft": True}
            with (
                patch.object(releases, "_assets", side_effect=[{}, {first.name: remote[first.name]}, remote]),
                patch.object(releases.time, "sleep"),
                patch.object(releases, "_gh", side_effect=[releases.ReleaseError("timeout"), b""]) as gh,
            ):
                releases._upload_assets(REPO, release, expected, files)
            self.assertEqual(gh.call_count, 2)
            self.assertEqual(gh.call_args.args[-1], str(second))
            self.assertNotIn(str(first), gh.call_args.args)
            self.assertNotIn("--clobber", gh.call_args.args)

    def test_invalid_digest_prevents_publication(self):
        name = "a.zip"
        metadata = {"size_bytes": 4, "sha256": "0" * 64, "url": releases.asset_url(REPO, TAG, name)}
        invalid = remote_asset(name, {**metadata, "sha256": "1" * 64})
        with (
            patch.object(releases, "_release_by_tag", return_value={"id": 5, "tag_name": TAG, "draft": True}),
            patch.object(releases, "_assets", return_value={name: invalid}),
            patch.object(releases, "_api") as api,
            self.assertRaisesRegex(releases.ReleaseError, "diverso"),
        ):
            releases.publish_staged(REPO, TAG, latest=True, expected={name: metadata})
        api.assert_not_called()

    def test_upstream_failure_can_remove_empty_starter_in_a_draft(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "a.zip"
            path.write_bytes(b"data")
            expected, files = releases._measure_assets(REPO, TAG, [path])
            uploaded = remote_asset(path.name, expected[path.name])
            starter = {"name": path.name, "id": 71, "state": "starter", "size": 0}
            release = {"id": 5, "tag_name": TAG, "draft": True}
            with (
                patch.object(releases, "_assets", side_effect=[{}, {path.name: starter}, {}, {path.name: uploaded}]),
                patch.object(releases, "_api", side_effect=[release, starter]),
                patch.object(releases.time, "sleep"),
                patch.object(releases, "_gh", side_effect=[releases.ReleaseError("502"), b"", b""]) as gh,
            ):
                releases._upload_assets(REPO, release, expected, files)
            self.assertEqual(gh.call_args_list[1].args, ("api", f"repos/{REPO}/releases/assets/71", "--method", "DELETE"))
            self.assertEqual(gh.call_args_list[0], gh.call_args_list[2])

    def test_secondary_rate_limit_uses_github_minimum_delay(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "a.zip"
            path.write_bytes(b"data")
            expected, files = releases._measure_assets(REPO, TAG, [path])
            uploaded = remote_asset(path.name, expected[path.name])
            release = {"id": 5, "tag_name": TAG, "draft": True}
            with (
                patch.object(releases, "_assets", side_effect=[{}, {}, {path.name: uploaded}]),
                patch.object(releases.time, "sleep") as sleep,
                patch.object(releases, "_gh", side_effect=[releases.ReleaseError("secondary rate limit"), b""]),
            ):
                releases._upload_assets(REPO, release, expected, files)
            self.assertEqual(sleep.call_args_list[0].args, (60,))

    def test_area_publication_verifies_public_url_and_preserves_latest(self):
        name = "a.zip"
        metadata = {"size_bytes": 4, "sha256": "0" * 64, "url": releases.asset_url(REPO, TAG, name)}
        draft = {"id": 5, "tag_name": TAG, "draft": True, "prerelease": False}
        draft_asset = remote_asset(name, metadata, url=releases.asset_url(REPO, "untagged", name))
        with (
            patch.object(releases, "_release_by_tag", return_value=draft),
            patch.object(releases, "_assets", side_effect=[{name: draft_asset}, {name: remote_asset(name, metadata)}]),
            patch.object(releases, "_api", return_value={**draft, "draft": False}) as api,
        ):
            releases.publish_staged(REPO, TAG, expected={name: metadata})
        self.assertIn("make_latest=false", api.call_args.args)
        self.assertEqual(api.call_count, 1)

    def test_legacy_latest_does_not_hide_verified_catalog(self):
        content = b'{"regions": {}}'
        name = releases.MANIFEST_NAME
        metadata = {"size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                    "url": releases.asset_url(REPO, TAG, name)}
        asset = remote_asset(name, metadata)
        catalog = {"id": 5, "tag_name": TAG, "draft": False, "prerelease": False,
                   "published_at": "2026-01-01T00:00:00Z", "assets": [{"name": name}]}
        with (
            patch.object(releases, "_api", return_value={"id": 6, "tag_name": "legacy"}),
            patch.object(releases, "_pages", return_value=[catalog]),
            patch.object(releases, "_assets", side_effect=[{}, {name: asset}]),
            patch.object(releases, "_gh", return_value=content),
        ):
            self.assertEqual(releases.load_latest_manifest(REPO), {"regions": {}})

    def test_missing_manifest_in_catalog_release_fails_closed(self):
        with (
            patch.object(releases, "_api", return_value={"id": 5, "tag_name": "catalogo-01"}),
            patch.object(releases, "_assets", return_value={}),
            patch.object(releases, "_pages") as pages,
            self.assertRaisesRegex(releases.ReleaseError, "Manifest assente"),
        ):
            releases.load_latest_manifest(REPO)
        pages.assert_not_called()

    def test_http_forbidden_is_not_an_empty_repository(self):
        failure = subprocess.CompletedProcess("gh", 1, b"", b"gh: Forbidden (HTTP 403)\n")
        with (
            patch.object(releases.subprocess, "run", return_value=failure),
            self.assertRaisesRegex(releases.ReleaseError, "HTTP 403"),
        ):
            releases.load_latest_manifest(REPO)
