"""Download and read the Agency's nested regional ZIP distribution."""

import hashlib
import http.client
import json
import logging
import re
import shutil
import stat
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

LOGGER = logging.getLogger(__name__)
CHUNK_SIZE = 2 * 1024**2
MIN_FREE_BYTES = 256 * 1024**2
MAX_ARCHIVE_BYTES = 20 * 1024**3
MAX_MUNICIPALITY_BYTES = 12 * 1024**3
RETRY_HTTP_STATUS = {408, 425, 429, 500, 502, 503, 504}
MUNICIPALITY_NAME = re.compile(r"(?P<code>[A-Z][0-9]{3})(?:_(?P<name>.+))?", re.IGNORECASE | re.ASCII)
WFS_COLLECTION = re.compile(
    rb"\A(?:\xef\xbb\xbf)?\s*(?:<\?xml\s+[^?]*\?>\s*)?<wfs:FeatureCollection"
    rb"(?P<attributes>\s+(?:[^<>'\"]|\"[^\"]*\"|'[^']*')*)>"
)
XML_ATTRIBUTE = re.compile(rb"""\s+([A-Za-z_:][\w:.-]*)\s*=\s*(["'])(.*?)\2""", re.DOTALL)
ISO_TIMESTAMP = re.compile(rb"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?")


class SourceError(RuntimeError):
    """A download or source archive could not be verified."""


class _RetryDownload(SourceError):
    """A response may be recoverable on another download attempt."""


@dataclass(frozen=True)
class Region:
    code: str
    name: str
    url: str
    areas: dict[str, str]
    download_url: str | None = None
    istat_code: str | None = None


@dataclass(frozen=True)
class Download:
    path: Path
    sha256: str | None
    size_bytes: int | None
    etag: str | None
    last_modified: str | None
    effective_url: str
    not_modified: bool = False


@dataclass(frozen=True)
class AreaArchive:
    area_code: str
    path: Path
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class Municipality:
    area_code: str
    cadastral_code: str
    source_name: str
    source_sha256: str
    gml_files: tuple[Path, ...]
    archive_member: str
    content_sha256: str


def load_region(code: str) -> Region:
    with Path(__file__).with_name("regions.json").open(encoding="utf-8") as file:
        regions = json.load(file)
    code = code.lower()
    if code not in regions:
        raise SourceError(f"Unknown region {code!r}. Available regions: {', '.join(regions)}")
    return Region(code=code, **regions[code])


def ensure_free_space(directory: Path, size: int = 0) -> None:
    available = shutil.disk_usage(directory).free
    required = size + MIN_FREE_BYTES
    if available < required:
        raise SourceError(f"Insufficient space at {directory}: need {required:,} B, have {available:,} B")


def _copy(
    source: BinaryIO,
    destination: BinaryIO | None,
    *,
    limit: int,
    download_directory: Path | None = None,
) -> tuple[str, int]:
    checksum = hashlib.sha256()
    written = 0
    while chunk := source.read(CHUNK_SIZE):
        written += len(chunk)
        if written > limit:
            raise SourceError(f"Input exceeded its allowed size of {limit:,} B")
        if destination is not None:
            if download_directory is not None:
                ensure_free_space(download_directory, len(chunk))
            destination.write(chunk)
        checksum.update(chunk)
    return checksum.hexdigest(), written


def download_source(
    region: Region,
    destination: Path,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    expected_sha256: str | None = None,
    attempts: int = 4,
    timeout: int = 120,
) -> Download:
    """Stream a ZIP to a temporary file and replace the destination after verification."""
    if attempts < 1:
        raise ValueError("attempts must be at least one")
    if expected_sha256 and not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
        raise ValueError("expected_sha256 must be a SHA-256 hexadecimal digest")
    destination.parent.mkdir(parents=True, exist_ok=True)
    base_headers = {
        "Accept-Encoding": "identity",
        "User-Agent": "catasto-data/1.0 (+https://github.com/petto10/catasto-data)",
    }
    headers = dict(base_headers)
    if not expected_sha256:
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
    conditional = headers != base_headers
    request = urllib.request.Request(region.url, headers=headers)
    for attempt in range(1, attempts + 1):
        retry_after = 0
        try:
            try:
                response = urllib.request.urlopen(request, timeout=timeout)
            except urllib.error.HTTPError as error:
                if (
                    error.code != 403
                    or not region.download_url
                    or request.full_url == region.download_url
                    or error.geturl() == region.download_url
                ):
                    raise
                error.close()
                LOGGER.info("HTTP 403 on the source entry point; using the official delivery URL")
                request = urllib.request.Request(region.download_url, headers=headers)
                response = urllib.request.urlopen(request, timeout=timeout)
            with response:
                if response.status != 200:
                    raise SourceError(f"Expected HTTP 200 from {response.geturl()}, received {response.status}")
                encoding = response.headers.get("Content-Encoding", "identity").lower()
                if encoding != "identity":
                    raise SourceError(f"Unexpected download Content-Encoding: {encoding}")
                length = response.headers.get("Content-Length")
                if length is not None and not re.fullmatch(r"[0-9]+", length):
                    raise SourceError(f"Invalid download Content-Length: {length!r}")
                expected_size = int(length) if length is not None else None
                if expected_size is not None and expected_size > MAX_ARCHIVE_BYTES:
                    raise SourceError(f"Download exceeds the {MAX_ARCHIVE_BYTES:,} B limit")
                ensure_free_space(destination.parent, expected_size or 0)
                with tempfile.TemporaryDirectory(prefix=".download-", dir=destination.parent) as temp:
                    temporary = Path(temp) / "source.zip"
                    with temporary.open("wb") as file:
                        sha256, size = _copy(
                            response,
                            file,
                            limit=expected_size if expected_size is not None else MAX_ARCHIVE_BYTES,
                            download_directory=destination.parent if expected_size is None else None,
                        )
                    if expected_size is not None and expected_size != size:
                        raise _RetryDownload(f"Incomplete download: expected {expected_size:,} B, got {size:,} B")
                    if expected_sha256 and sha256 != expected_sha256.lower():
                        raise _RetryDownload("Download SHA-256 did not match the supplied digest")
                    try:
                        with zipfile.ZipFile(temporary) as archive:
                            _members(archive)
                    except zipfile.BadZipFile as error:
                        raise _RetryDownload(f"Download is not a complete ZIP: {error}") from error
                    temporary.replace(destination)
                return Download(
                    destination,
                    sha256,
                    size,
                    response.headers.get("ETag"),
                    response.headers.get("Last-Modified"),
                    response.geturl(),
                )
        except urllib.error.HTTPError as error:
            with error:
                if error.code == 304 and conditional:
                    response_etag = error.headers.get("ETag")
                    if not etag or not response_etag or response_etag == etag:
                        return Download(
                            destination,
                            None,
                            None,
                            response_etag or etag,
                            error.headers.get("Last-Modified", last_modified),
                            error.geturl(),
                            not_modified=True,
                        )
                    # The delivery server may honor the date despite a different ETag.
                    headers = base_headers
                    conditional = False
                    request = urllib.request.Request(request.full_url, headers=headers)
                    failure = _RetryDownload("HTTP 304 conflicts with the published ETag")
                elif error.code not in RETRY_HTTP_STATUS:
                    raise SourceError(f"Official download returned HTTP {error.code} at {error.geturl()}") from error
                else:
                    retry_header = error.headers.get("Retry-After", "")
                    if retry_header.isascii() and retry_header.isdecimal():
                        retry_after = min(int(retry_header), 120)
                    failure = error
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, _RetryDownload) as error:
            failure = error
        if attempt == attempts:
            raise SourceError(f"Download failed after {attempts} attempts: {failure}") from failure
        delay = max(min(2**attempt, 60), retry_after)
        LOGGER.warning("Download attempt %s/%s failed (%s), retrying in %s s", attempt, attempts, failure, delay)
        time.sleep(delay)
    raise AssertionError("Download retry loop exited unexpectedly")


def _members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    members = []
    seen = set()
    for member in archive.infolist():
        name = member.orig_filename.rstrip("/")
        if (
            not name
            or "\\" in name
            or "\x00" in name
            or ":" in name
            or any(part in {"", ".", ".."} for part in name.split("/"))
            or stat.S_ISLNK(member.external_attr >> 16)
        ):
            raise SourceError(f"Unsafe ZIP entry {member.orig_filename!r}")
        if name.casefold() in seen:
            raise SourceError(f"Duplicate ZIP entry {member.orig_filename!r}")
        seen.add(name.casefold())
        if member.flag_bits & 1:
            raise SourceError(f"Encrypted ZIP entry {member.filename!r}")
        if member.file_size > MAX_ARCHIVE_BYTES:
            raise SourceError(f"Oversized ZIP entry {member.filename!r}")
        if not member.is_dir():
            members.append(member)
    if not members:
        raise SourceError("ZIP contains no files")
    return sorted(members, key=lambda member: member.filename.casefold())


def _copy_member(
    archive: zipfile.ZipFile, member: zipfile.ZipInfo, destination: Path | None = None
) -> tuple[str, int]:
    # ZipExtFile checks CRC32 when read to EOF. Size is checked separately.
    with archive.open(member) as source:
        if destination is None:
            sha256, size = _copy(source, None, limit=member.file_size)
        else:
            with destination.open("xb") as file:
                sha256, size = _copy(source, file, limit=member.file_size)
    if size != member.file_size:
        raise SourceError(f"Incomplete ZIP entry {member.filename!r}: expected {member.file_size:,} B, got {size:,} B")
    return sha256, size


def iter_area_archives(
    region: Region,
    archive: Path,
    work: Path,
    *,
    areas: Collection[str] | None = None,
    allow_partial: bool = False,
) -> Iterator[AreaArchive]:
    """Yield temporary territorial ZIPs. Partial input is for scoped local tests."""
    selected = set(region.areas) if areas is None else {code.upper() for code in areas}
    unknown = selected - region.areas.keys()
    if not selected or unknown:
        raise SourceError(f"Invalid area selection for {region.code}: {', '.join(sorted(selected))}")
    work.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as source:
        entries = {}
        extras = []
        for member in _members(source):
            name = PurePosixPath(member.filename)
            if name.suffix.lower() != ".zip":
                extras.append(member)
                continue
            code = name.stem.upper()
            if code in entries:
                raise SourceError(f"Duplicate area {code} in {archive.name}")
            entries[code] = member
        missing = (selected if allow_partial else region.areas.keys()) - entries.keys()
        unexpected = entries.keys() - region.areas.keys()
        if missing or unexpected:
            raise SourceError(
                f"Unexpected areas in {archive.name}: missing {sorted(missing)}, unexpected {sorted(unexpected)}"
            )
        for member in extras:
            _copy_member(source, member)
        for code in sorted(selected):
            member = entries[code]
            ensure_free_space(work, member.file_size)
            with tempfile.TemporaryDirectory(prefix=f"area-{code}-", dir=work) as temporary:
                path = Path(temporary) / f"{code}.zip"
                sha256, size = _copy_member(source, member, path)
                yield AreaArchive(code, path, sha256, size)


def iter_area_municipalities(
    region: Region,
    area_code: str,
    area_archive: Path,
    work: Path,
    *,
    codes: Collection[str] | None = None,
) -> Iterator[Municipality]:
    """Yield one municipality's temporary GML files and their content fingerprint."""
    area_code = area_code.upper()
    selected = None if codes is None else {code.upper() for code in codes}
    if area_code not in region.areas:
        raise SourceError(f"Unknown area {area_code!r} for {region.code}")
    work.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(area_archive) as area:
        entries = {}
        extras = []
        for member in _members(area):
            name = PurePosixPath(member.filename)
            if name.suffix.lower() != ".zip":
                extras.append(member)
                continue
            match = MUNICIPALITY_NAME.fullmatch(name.stem)
            if match is None:
                raise SourceError(f"Unrecognized municipality ZIP in {area_code}: {member.filename!r}")
            code = match["code"].upper()
            if code in entries:
                raise SourceError(f"Duplicate municipality {code} in {area_code}")
            entries[code] = (member, match["name"] or code)
        if not entries:
            raise SourceError(f"No municipality ZIPs in {area_code}")
        if selected is not None and (missing := selected - entries.keys()):
            raise SourceError(f"Municipalities absent from {area_code}: {', '.join(sorted(missing))}")
        for member in extras:
            _copy_member(area, member)
        for code in sorted(entries if selected is None else selected):
            member, name = entries[code]
            ensure_free_space(work, member.file_size)
            with tempfile.TemporaryDirectory(prefix=f"comune-{code}-", dir=work) as temporary:
                directory = Path(temporary)
                path = directory / f"{code}.zip"
                _copy_member(area, member, path)
                checksum, content_checksum, gml_files = _read_municipality(path, directory / "gml")
                path.unlink()
                yield Municipality(area_code, code, name, checksum, gml_files, member.filename, content_checksum)


def _gml_content_sha256(path: Path, raw_checksum: str) -> str:
    # WFS regenerates this document-level timestamp when exporting identical
    # features. The original XML, checksums and every feature value survive.
    with path.open("rb") as file:
        prefix = file.read(16 * 1024)
        collection = WFS_COLLECTION.match(prefix)
        if collection is None:
            return raw_checksum
        attributes = {
            entry[1]: entry for entry in XML_ATTRIBUTE.finditer(prefix, *collection.span("attributes"))
        }
        namespace = attributes.get(b"xmlns:wfs")
        timestamp = attributes.get(b"timeStamp")
        if namespace is None or namespace[3] != b"http://www.opengis.net/wfs/2.0":
            return raw_checksum
        if timestamp is None or not ISO_TIMESTAMP.fullmatch(timestamp[3]):
            return raw_checksum
        start, end = timestamp.span(3)
        checksum = hashlib.sha256(prefix[:start] + prefix[end:])
        while chunk := file.read(CHUNK_SIZE):
            checksum.update(chunk)
        return checksum.hexdigest()


def _read_municipality(path: Path, work: Path) -> tuple[str, str, tuple[Path, ...]]:
    with zipfile.ZipFile(path) as archive:
        members = _members(archive)
        if sum(member.file_size for member in members) > MAX_MUNICIPALITY_BYTES:
            raise SourceError(f"Uncompressed contents for {path.name} exceed {MAX_MUNICIPALITY_BYTES:,} B")
        gml_members = [member for member in members if PurePosixPath(member.filename).suffix.lower() == ".gml"]
        if not gml_members:
            raise SourceError(f"No GML files in {path.name}")
        size = sum(member.file_size for member in gml_members)
        ensure_free_space(work.parent, size)
        checksum = hashlib.sha256(b"catasto-gml-v1\0")
        content_checksum = hashlib.sha256(b"catasto-content-v1\0")
        paths = []
        gml_names = {member.filename for member in gml_members}
        for member in members:
            if member.filename not in gml_names:
                _copy_member(archive, member)
                continue
            destination = work.joinpath(*PurePosixPath(member.filename).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            sha256, _ = _copy_member(archive, member, destination)
            label = member.filename.encode("utf-8") + b"\0"
            checksum.update(label + bytes.fromhex(sha256))
            content_checksum.update(label + bytes.fromhex(_gml_content_sha256(destination, sha256)))
            paths.append(destination)
        return checksum.hexdigest(), content_checksum.hexdigest(), tuple(paths)
