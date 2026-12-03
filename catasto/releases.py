"""Stage and verify release assets before making a catalog discoverable."""

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from urllib.parse import quote


RELEASE_ASSET_LIMIT = 2**31
RELEASE_COUNT_LIMIT = 1000
MANIFEST_NAME = "manifest.json"
MANIFEST_LIMIT = 32 * 2**20
CATALOG_TAG_PREFIX = "catalogo-"
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SHA256 = re.compile(r"[a-f0-9]{64}")


class ReleaseError(RuntimeError):
    """GitHub could not confirm the requested release state."""


def asset_url(repo: str, tag: str, name: str) -> str:
    return f"https://github.com/{repo}/releases/download/{quote(tag, safe='')}/{quote(name, safe='')}"


def _gh(*args: str, allow_missing: bool = False) -> bytes | None:
    try:
        result = subprocess.run(
            ["gh", *args], capture_output=True, check=False, timeout=1800,
            env={**os.environ, "GH_DEBUG": "", "GH_PROMPT_DISABLED": "1"},
        )
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError(f"Tempo massimo di gh {args[0]} superato") from exc
    if result.returncode == 0:
        return result.stdout
    error = result.stderr.decode(errors="replace").strip()
    if allow_missing and error.endswith("(HTTP 404)"):
        return None
    raise ReleaseError(error or f"gh {args[0]} non riuscito (codice {result.returncode})")


def _api(endpoint: str, *args: str, allow_missing: bool = False):
    result = _gh("api", endpoint, *args, allow_missing=allow_missing)
    if result is None:
        return None
    try:
        return json.loads(result)
    except ValueError as exc:
        raise ReleaseError(f"Risposta JSON GitHub non valida per {endpoint}") from exc


def _pages(endpoint: str) -> Iterator[dict]:
    page_number = 1
    while True:
        page = _api(f"{endpoint}?per_page=100&page={page_number}")
        yield from page
        if len(page) < 100:
            return
        page_number += 1


def _release_by_tag(repo: str, tag: str) -> dict | None:
    release = _api(f"repos/{repo}/releases/tags/{quote(tag, safe='')}", allow_missing=True)
    if release is not None:
        return release
    # The tag-specific endpoint can omit drafts before the Git tag exists.
    return next((r for r in _pages(f"repos/{repo}/releases") if r["tag_name"] == tag), None)


def _assets(repo: str, release_id: int) -> dict[str, dict]:
    assets = {}
    for asset in _pages(f"repos/{repo}/releases/{release_id}/assets"):
        if asset["name"] in assets:
            raise ReleaseError(f"Asset duplicato nella release {release_id}: {asset['name']}")
        assets[asset["name"]] = asset
    return assets


def _read_manifest(repo: str, release: dict, asset: dict) -> dict:
    if asset["state"] != "uploaded" or not 0 < asset["size"] <= MANIFEST_LIMIT:
        raise ReleaseError(f"Dimensione o stato del manifest non validi: {release['tag_name']}")
    content = _gh("release", "download", release["tag_name"], "--pattern", MANIFEST_NAME,
                  "--output", "-", "--repo", repo)
    if content is None or len(content) != asset["size"]:
        raise ReleaseError(f"Download incompleto del manifest {release['tag_name']}")
    if asset.get("digest") != f"sha256:{hashlib.sha256(content).hexdigest()}":
        raise ReleaseError(f"Checksum GitHub non valido per il manifest {release['tag_name']}")
    try:
        data = json.loads(content)
    except ValueError as exc:
        raise ReleaseError(f"Manifest JSON non valido: {release['tag_name']}") from exc
    if not isinstance(data, dict):
        raise ReleaseError(f"Il manifest {release['tag_name']} deve essere un oggetto JSON")
    return data


def _find_manifest_asset(repo: str, release: dict) -> dict | None:
    asset = _assets(repo, release["id"]).get(MANIFEST_NAME)
    if asset is None and release["tag_name"].startswith(CATALOG_TAG_PREFIX):
        raise ReleaseError(f"Manifest assente nella release del catalogo {release['tag_name']}")
    return asset


def load_latest_manifest(repo: str) -> dict | None:
    """Read and checksum the public catalog, falling back through unrelated releases."""
    latest = _api(f"repos/{repo}/releases/latest", allow_missing=True)
    if latest is not None:
        asset = _find_manifest_asset(repo, latest)
        if asset is not None:
            return _read_manifest(repo, latest, asset)
    # Auth, network and API failures must never be treated as an empty catalog.
    catalog_releases = [
        release for release in _pages(f"repos/{repo}/releases")
        if not release["draft"] and not release["prerelease"]
        and (release["tag_name"].startswith(CATALOG_TAG_PREFIX)
             or any(asset["name"] == MANIFEST_NAME for asset in release["assets"]))
    ]
    if not catalog_releases:
        return None
    previous = max(catalog_releases, key=lambda release: release["published_at"])
    asset = _find_manifest_asset(repo, previous)
    if asset is None:
        raise ReleaseError(f"Manifest assente nella release {previous['tag_name']}")
    return _read_manifest(repo, previous, asset)


def _measure_assets(repo: str, tag: str, paths: Iterable[Path]) -> tuple[dict, dict]:
    expected = {}
    files = {}
    for path in paths:
        path = path.resolve(strict=True)
        name = path.name
        size = path.stat().st_size
        if (name in expected or not SAFE_NAME.fullmatch(name) or ".." in name
                or name.endswith(".") or not path.is_file()):
            raise ReleaseError(f"Nome o file di release non valido: {path}")
        if not 0 < size < RELEASE_ASSET_LIMIT:
            raise ReleaseError(f"Un asset deve essere inferiore a 2 GiB e non vuoto: {path} ({size} byte)")
        if len(expected) >= RELEASE_COUNT_LIMIT:
            raise ReleaseError(f"Una release può contenere al massimo {RELEASE_COUNT_LIMIT} asset")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        expected[name] = {"url": asset_url(repo, tag, name), "size_bytes": size, "sha256": digest}
        files[name] = path
    if not expected:
        raise ReleaseError("Una release dati richiede almeno un asset")
    return expected, files


def _compare_assets(
    expected: Mapping[str, dict], actual: Mapping[str, dict], *, public: bool = False,
) -> tuple[set[str], set[str]]:
    unexpected = actual.keys() - expected.keys()
    if unexpected:
        raise ReleaseError(f"Asset inattesi: {', '.join(sorted(unexpected))}")
    pending = set()
    for name, asset in actual.items():
        description = expected[name]
        if _is_empty_starter(asset) or (asset["state"] == "uploaded" and not asset.get("digest")):
            pending.add(name)
            continue
        if (asset["state"] != "uploaded" or asset["size"] != description["size_bytes"]
                or asset.get("digest") != f"sha256:{description['sha256']}"
                or (public and asset["browser_download_url"] != description["url"])):
            raise ReleaseError(f"Asset GitHub diverso da quello atteso: {name}")
    return expected.keys() - actual.keys(), pending


def _verify_assets(repo: str, release: dict, expected: Mapping[str, dict]) -> None:
    missing, pending = _compare_assets(expected, _assets(repo, release["id"]), public=not release["draft"])
    if missing or pending:
        details = ", ".join(sorted(missing | pending))
        raise ReleaseError(f"Asset non verificabili in {release['tag_name']}: {details}")


def _is_empty_starter(asset: dict) -> bool:
    return asset["state"] == "starter" and asset["size"] == 0


def _discard_failed_assets(repo: str, release: dict, actual: dict, failed_batch: list[str]) -> bool:
    # GitHub can leave a zero-byte starter asset after an upstream 502.
    # Recheck the draft and asset state before discarding that empty placeholder.
    starters = [actual[name] for name in failed_batch if name in actual and _is_empty_starter(actual[name])]
    if not starters:
        return False
    current = _api(f"repos/{repo}/releases/{release['id']}")
    if not current["draft"]:
        raise ReleaseError(f"La release non è più in bozza: {release['tag_name']}")
    for starter in starters:
        endpoint = f"repos/{repo}/releases/assets/{starter['id']}"
        asset = _api(endpoint, allow_missing=True)
        if asset is not None and _is_empty_starter(asset):
            _gh("api", endpoint, "--method", "DELETE", allow_missing=True)
    return True


def _is_rate_limited(error: ReleaseError | None) -> bool:
    message = str(error).casefold()
    return "rate limit" in message or "http 429" in message


def _upload_assets(
    repo: str, release: dict, expected: dict, files: dict, *, seconds_per_asset: float = 0,
) -> None:
    submitted = set()
    last_error = None
    failed_batch = []
    for attempt, delay in enumerate((0, 2, 5)):
        # gh does not expose Retry-After on upload errors. GitHub recommends
        # waiting at least one minute before retrying a secondary limit.
        if attempt and _is_rate_limited(last_error):
            delay = 60 * 2 ** (attempt - 1)
        if delay:
            time.sleep(delay)
        actual = _assets(repo, release["id"])
        if _discard_failed_assets(repo, release, actual, failed_batch):
            actual = _assets(repo, release["id"])
        failed_batch = []
        missing, pending = _compare_assets(expected, actual)
        if not missing and not pending:
            return
        remaining = sorted(missing - submitted)
        try:
            batch_size = 8 if seconds_per_asset else 16
            for start in range(0, len(remaining), batch_size):
                batch = remaining[start:start + batch_size]
                started = time.monotonic()
                _gh("release", "upload", release["tag_name"], "--repo", repo,
                    *(str(files[name]) for name in batch))
                submitted.update(batch)
                pause = seconds_per_asset * len(batch) - (time.monotonic() - started)
                if pause > 0:
                    time.sleep(pause)
            if remaining:
                last_error = None
        except ReleaseError as exc:
            # A failed batch may have uploaded some files. Reconcile via the API before retrying.
            last_error = exc
            failed_batch = batch
    if last_error is not None and _is_rate_limited(last_error):
        raise last_error
    try:
        _verify_assets(repo, release, expected)
    except ReleaseError as exc:
        if last_error is not None:
            raise exc from last_error
        raise


def stage_release(
    repo: str, tag: str, paths: Iterable[Path], *, title: str | None = None,
    notes: str | None = None, target: str | None = None, seconds_per_asset: float = 0,
) -> dict[str, dict]:
    """Create a draft, upload assets without replacement, and confirm their digests."""
    if not SAFE_NAME.fullmatch(tag) or ".." in tag or tag.endswith((".", ".lock")):
        raise ReleaseError(f"Tag di release non valido: {tag}")
    expected, files = _measure_assets(repo, tag, paths)
    release = _release_by_tag(repo, tag)
    if release is None:
        fields = ["-f", f"tag_name={tag}", "-f", f"name={title or tag}",
                  "-f", f"body={notes or ''}", "-F", "draft=true", "-f", "make_latest=false"]
        if target is not None:
            fields += ["-f", f"target_commitish={target}"]
        release = _api(f"repos/{repo}/releases", "--method", "POST", *fields)
    if release["draft"]:
        _upload_assets(repo, release, expected, files, seconds_per_asset=seconds_per_asset)
    else:
        _verify_assets(repo, release, expected)
    return expected


def publish_staged(
    repo: str, tag: str, *, latest: bool = False, expected: Mapping[str, dict],
) -> None:
    """Publish the verified draft and optionally promote it to the latest release."""
    if not expected:
        raise ReleaseError(f"Manca l'elenco degli asset attesi per {tag}")
    for name, description in expected.items():
        if (not SHA256.fullmatch(description["sha256"])
                or description["url"] != asset_url(repo, tag, name)):
            raise ReleaseError(f"Riferimento non valido per l'asset {name}")
    release = _release_by_tag(repo, tag)
    if release is None:
        raise ReleaseError(f"Bozza di release assente: {tag}")
    _verify_assets(repo, release, expected)
    if release["draft"]:
        release = _api(f"repos/{repo}/releases/{release['id']}", "--method", "PATCH",
                       "-F", "draft=false", "-F", "prerelease=false",
                       "-f", f"make_latest={'true' if latest else 'false'}")
        _verify_assets(repo, release, expected)
    if release["draft"] or release["prerelease"]:
        raise ReleaseError(f"GitHub non ha confermato la pubblicazione: {tag}")
    if latest:
        advertised = _api(f"repos/{repo}/releases/latest")
        if advertised["id"] != release["id"]:
            raise ReleaseError(f"Il catalogo {tag} non risulta la release più recente")


def publish_manifest(
    repo: str, tag: str, manifest: Path, *, notes: str | None = None, target: str | None = None,
) -> dict:
    if manifest.name != MANIFEST_NAME or manifest.stat().st_size > MANIFEST_LIMIT:
        raise ReleaseError(f"Usare {MANIFEST_NAME} con al massimo {MANIFEST_LIMIT} byte")
    expected = stage_release(repo, tag, [manifest], notes=notes, target=target)
    publish_staged(repo, tag, latest=True, expected=expected)
    return expected[MANIFEST_NAME]
