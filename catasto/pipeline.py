"""Plan, build and publish regional cadastral data releases."""

import argparse
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile

from . import catalog, convert, releases, source


SCHEMA_VERSION = 1
SHARD_BYTES = 512 * 2**20
AREA_BUNDLE_BYTES = 240 * 2**20
PART_BYTES = 1900 * 2**20
ASSET_BATCH = 200
# Four workers at this rate stay below GitHub's general write budget.
UPLOAD_SECONDS_PER_ASSET = 34
LICENSE_ID = "CC-BY-4.0"
LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
ATTRIBUTION = "Agenzia delle Entrate, Cartografia catastale – Agenzia delle Entrate"


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def checksum(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def read_json(path):
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def write_json(path, value):
    with path.open("w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        file.write("\n")


def digest_json(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build_revision():
    files = ("source.py", "convert.py", "query.py", "pipeline.py", "regions.json")
    material = [checksum(Path(__file__).with_name(name)) for name in files]
    material.append(checksum(Path(__file__).resolve().parents[1] / "DATA-LICENSE.md"))
    from osgeo import gdal

    material.append(gdal.VersionInfo())
    return digest_json(material)


def extent(boxes):
    boxes = list(boxes)
    if not boxes:
        raise ValueError("Impossibile calcolare l'estensione di un insieme vuoto")
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def asset_metadata(path):
    return {"size_bytes": path.stat().st_size, "sha256": checksum(path)}


def verify_file(path, expected):
    if asset_metadata(path) != {key: expected[key] for key in ("size_bytes", "sha256")}:
        raise ValueError(f"Dimensione o SHA-256 non valido: {path}")


def previous_region(manifest, code):
    if manifest is None:
        return {}
    if manifest.get("schema_version") != SCHEMA_VERSION or not isinstance(manifest.get("regions"), dict):
        raise ValueError("Manifest pubblico incompatibile con questa versione della pipeline")
    return manifest["regions"].get(code, {})


def plan(args):
    region = source.load_region(args.region)
    args.output.mkdir(parents=True, exist_ok=True)
    if not region.istat_code or not re.fullmatch(r"[0-9]{2}", region.istat_code):
        raise ValueError(f"Codice di regione ISTAT non valido per {region.code}")
    if args.municipality and not args.area:
        raise ValueError("--municipality richiede --area")
    if args.repo and (args.source_archive or args.boundaries or args.registry):
        raise ValueError("Per la pubblicazione usare esclusivamente le fonti configurate")
    if args.area and args.area not in region.areas:
        raise ValueError(f"Area sconosciuta: {args.area}")
    previous = releases.load_latest_manifest(args.repo) if args.repo else None
    prior = previous_region(previous, region.code)
    revision = build_revision()
    publish = bool(args.repo and not args.area)
    catalog_file = args.output / f"comuni-{region.code}.sqlite"
    catalog_info = catalog.build_catalog(
        catalog_file, region_code=region.istat_code, boundaries=args.boundaries, registry=args.registry
    )
    catalog_info["file"] = catalog_file.name
    catalog_info.update(asset_metadata(catalog_file))
    catalog_info["fingerprint"] = digest_json([catalog_info["sources"], catalog_info["sha256"]])
    selected = [args.area] if args.area else list(region.areas)
    source_dir = args.output / "source"
    source_dir.mkdir(exist_ok=True)
    prior_source = prior.get("source", {})
    builds = []
    with tempfile.TemporaryDirectory(prefix="plan-", dir=args.output) as directory:
        work = Path(directory)
        if args.source_archive:
            archive = args.source_archive
            source_info = {**asset_metadata(archive), "effective_url": None, "local_input": True}
        else:
            archive = work / "region.zip"
            etag = prior_source.get("etag")
            validated_urls = {region.url, region.download_url}
            reuse_validators = (
                publish and not args.force_download and revision == prior.get("build_revision")
                and prior_source.get("effective_url") in validated_urls
                and etag and not etag.startswith("W/")
            )
            download = source.download_source(
                region, archive, etag=etag if reuse_validators else None,
                last_modified=prior_source.get("last_modified") if reuse_validators else None,
            )
            if download.not_modified and download.effective_url != prior_source.get("effective_url"):
                download = source.download_source(region, archive)
            if download.not_modified:
                source_info = {
                    key: prior_source[key] for key in ("size_bytes", "sha256", "etag", "last_modified", "effective_url")
                }
            else:
                source_info = {
                    "size_bytes": download.size_bytes,
                    "sha256": download.sha256,
                    "etag": download.etag,
                    "last_modified": download.last_modified,
                    "effective_url": download.effective_url,
                }
        unchanged = (
            publish
            and revision == prior.get("build_revision")
            and source_info["sha256"] == prior_source.get("sha256")
        )
        if unchanged:
            areas = {key: val["source"] for key, val in prior["areas"].items()}
        else:
            areas = {}
            for area in source.iter_area_archives(
                region, archive, work, areas=selected, allow_partial=bool(args.source_archive and args.area)
            ):
                entry = {"sha256": area.sha256, "size_bytes": area.size_bytes}
                areas[area.area_code] = entry
                previous_area = prior.get("areas", {}).get(area.area_code, {})
                if not publish or revision != prior.get("build_revision") or entry != previous_area.get("source"):
                    shutil.move(area.path, source_dir / f"{area.area_code}.zip")
                    builds.append(area.area_code)
        if set(areas) != set(selected):
            raise ValueError(f"Attese le aree {selected}, trovate {sorted(areas)}")
    output = {
        "region": region.code,
        "region_name": region.name,
        "istat_region": region.istat_code,
        "area_names": {code: region.areas[code] for code in selected},
        "municipality_filter": args.municipality,
        "area_sources": areas,
        "source": {"url": region.url, **source_info},
        "build_revision": revision,
        "builds": sorted(builds),
        "catalog": catalog_info,
        "previous": previous,
        "publish": publish,
    }
    write_json(args.output / "plan.json", output)
    print(f"Fonte {output['source']['sha256']}, aree da elaborare: {', '.join(builds) or 'nessuna'}")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as file:
            file.write(f"areas={json.dumps(output['builds'])}\n")
            file.write(f"has_builds={str(bool(builds)).lower()}\n")


def add_zip_member(archive, path, name, compression):
    entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    entry.compress_type = compression
    entry.external_attr = 0o100644 << 16
    with path.open("rb") as input_file, archive.open(entry, "w", force_zip64=True) as output_file:
        shutil.copyfileobj(input_file, output_file, length=2**20)


def write_package(path, members):
    with zipfile.ZipFile(path, "w") as archive:
        for member, name in members:
            compression = zipfile.ZIP_STORED if member.suffix in {".pmtiles", ".zip"} else zipfile.ZIP_DEFLATED
            add_zip_member(archive, member, name, compression)
    with zipfile.ZipFile(path) as archive:
        invalid = archive.testzip()
        if invalid is not None:
            raise ValueError(f"CRC ZIP non valido: {invalid}")


def package_parts(path, part_bytes=PART_BYTES):
    if path.stat().st_size <= part_bytes:
        return [path]
    source.ensure_free_space(path.parent, path.stat().st_size)
    parts = []
    with path.open("rb") as input_file:
        pending = path.stat().st_size
        while pending:
            part = path.with_name(f"{path.name}.part{len(parts) + 1:04d}")
            to_read = min(pending, part_bytes)
            with part.open("xb") as file:
                while to_read:
                    block = input_file.read(min(to_read, 2**20))
                    if not block:
                        raise ValueError(f"Pacchetto ZIP troncato: {path}")
                    file.write(block)
                    to_read -= len(block)
                    pending -= len(block)
            parts.append(part)
    path.unlink()
    return parts


def municipal_label(plan_data, municipality):
    code = municipality.cadastral_code
    match = plan_data["catalog"]["municipalities"].get(code, {}).copy()
    match.pop("bbox", None)
    return {
        "name": municipality.source_name, **match,
        "archive_name": municipality.source_name, "archive_member": municipality.archive_member,
    }


def build_area(args):
    plan_data = read_json(args.plan / "plan.json")
    region = source.load_region(plan_data["region"])
    if args.area not in plan_data["builds"]:
        raise ValueError(f"Area assente dal piano: {args.area}")
    if bool(args.repo) != plan_data["publish"]:
        raise ValueError("Modalità di pubblicazione incoerente con il piano")
    if args.repo and (not args.version or not args.target):
        raise ValueError("Sono richiesti --version e --target per pubblicare")
    archive = args.source_dir / f"{args.area}.zip"
    area_source = plan_data["area_sources"][args.area]
    verify_file(archive, area_source)
    args.output.mkdir(parents=True, exist_ok=True)
    prior_area = previous_region(plan_data["previous"], region.code).get("areas", {}).get(args.area, {})
    revision = plan_data["build_revision"]
    if build_revision() != revision:
        raise ValueError("Il codice o la versione GDAL differiscono dal piano; ripetere la pianificazione")
    prior_municipalities = prior_area.get("municipalities", {})
    municipalities = {}
    release_map = {}
    pending = []
    pending_bytes = 0
    rebuilt = 0
    aggregate = None
    tag_base = f"dati-{region.code}-{args.area.lower()}-{args.version}"
    filter_code = plan_data["municipality_filter"]

    def stage():
        nonlocal pending_bytes
        if not pending or not args.repo:
            return
        tag = f"{tag_base}-{len(release_map) + 1:03d}"
        assets = releases.stage_release(
            args.repo, tag, pending, title=f"Catasto {region.name} – {args.area} – {args.version}",
            notes=f"{ATTRIBUTION}. Dati {LICENSE_ID}. Pubblicazione automatizzata da GitHub Actions.",
            target=args.target, seconds_per_asset=UPLOAD_SECONDS_PER_ASSET,
        )
        release_map[tag] = assets
        for path in pending:
            path.unlink()
        pending.clear()
        pending_bytes = 0

    def queue(path):
        nonlocal pending_bytes
        metadata = asset_metadata(path)
        if args.repo:
            tag = f"{tag_base}-{len(release_map) + 1:03d}"
            metadata["url"] = releases.asset_url(args.repo, tag, path.name)
        metadata["name"] = path.name
        pending.append(path)
        pending_bytes += metadata["size_bytes"]
        if pending_bytes >= SHARD_BYTES or len(pending) >= ASSET_BATCH:
            stage()
        return metadata

    with tempfile.TemporaryDirectory(prefix="build-", dir=args.output) as directory:
        work = Path(directory)
        for municipality in source.iter_area_municipalities(
            region, args.area, archive, work, codes=[filter_code] if filter_code else None
        ):
            code = municipality.cadastral_code
            if code in municipalities:
                raise ValueError(f"Codice catastale duplicato nell'area: {code}")
            label = municipal_label(plan_data, municipality)
            old = prior_municipalities.get(code, {})
            if old.get("content_sha256") == municipality.content_sha256 and old.get("build_revision") == revision:
                municipalities[code] = {**old, **label, "source_sha256": municipality.source_sha256}
                continue
            with tempfile.TemporaryDirectory(prefix=f"{code}-", dir=work) as municipal_dir:
                municipal_dir = Path(municipal_dir)
                info = convert.build_municipality(municipality.gml_files, code, municipal_dir)
                package_info = {
                    "cadastral_code": code,
                    "area_code": args.area,
                    "region": region.code,
                    "source_sha256": municipality.source_sha256,
                    "content_sha256": municipality.content_sha256,
                    "build_revision": revision,
                    "attribution": ATTRIBUTION,
                    "license": {"id": LICENSE_ID, "url": LICENSE_URL},
                    **info,
                }
                package_metadata = municipal_dir / "pacchetto.json"
                write_json(package_metadata, package_info)
                license_file = Path(__file__).resolve().parents[1] / "DATA-LICENSE.md"
                package = args.output / f"catasto-{region.code}-{args.area.lower()}-{code}.zip"
                names = ["catasto.gpkg", "catasto.pmtiles", "pacchetto.json"]
                source.ensure_free_space(args.output, sum(info["size_bytes"].values()))
                write_package(package, [
                    *((municipal_dir / name, name) for name in names),
                    (license_file, "DATA-LICENSE.md"),
                ])
                metadata = asset_metadata(package)
                metadata["version"] = "sha256:" + metadata["sha256"]
                metadata["built_at"] = utc_now()
                metadata["source_sha256"] = municipality.source_sha256
                metadata["assets"] = [queue(part) for part in package_parts(package)]
                municipalities[code] = {**label, **package_info, "package": metadata}
                rebuilt += 1
                print(f"{args.area}/{code}: {metadata['size_bytes']:,} byte", flush=True)
        if not municipalities:
            raise ValueError(f"Nessun comune elaborabile nell'area {args.area}")
        removed = set(prior_municipalities) - set(municipalities)
        if removed and not filter_code and not args.allow_removals:
            raise ValueError(f"Comuni assenti in {args.area}: {', '.join(sorted(removed))}")
        if rebuilt == 0 and not removed:
            aggregate = prior_area.get("aggregate")
        if (
            not filter_code and rebuilt == len(municipalities)
            and pending_bytes <= AREA_BUNDLE_BYTES and len(pending) == rebuilt
            and all(path.suffix == ".zip" for path in pending)
        ):
            bundle = args.output / f"catasto-{region.code}-{args.area.lower()}-area.zip"
            source.ensure_free_space(args.output, pending_bytes)
            write_package(bundle, [(path, path.name) for path in sorted(pending)])
            aggregate = {**queue(bundle), "built_at": utc_now()}
            aggregate["version"] = "sha256:" + aggregate["sha256"]
    stage()
    report = {
        "area_code": args.area,
        "name": region.areas[args.area],
        "bbox": extent(item["bbox"] for item in municipalities.values()),
        "source": area_source,
        "municipalities": municipalities,
        "aggregate": aggregate,
        "staged_releases": release_map,
        "rebuilt": rebuilt,
    }
    write_json(args.output / f"area-{args.area}.json", report)
    print(f"{args.area}: {rebuilt} ricostruiti, {len(municipalities) - rebuilt} riutilizzati")


def finalize(args):
    plan_data = read_json(args.plan / "plan.json")
    if not plan_data["publish"]:
        raise ValueError("La pubblicazione richiede un piano regionale completo")
    region_code = plan_data["region"]
    previous = plan_data["previous"]
    # A previous workflow or administrator might have changed the public pointer.
    if releases.load_latest_manifest(args.repo) != previous:
        raise ValueError("Il manifest pubblico è cambiato dopo la pianificazione")
    baseline = previous_region(previous, region_code)
    areas = baseline.get("areas", {}).copy()
    staged = {}
    for area in plan_data["builds"]:
        report = read_json(args.reports / f"area-{area}.json")
        if report["area_code"] != area or report["source"] != plan_data["area_sources"][area]:
            raise ValueError(f"Rapporto dell'area {area} incompatibile con il piano")
        staged.update(report.pop("staged_releases"))
        print(f"{area}: {report.pop('rebuilt')} ricostruiti", flush=True)
        areas[area] = report
    if set(areas) != set(plan_data["area_sources"]):
        raise ValueError("Non tutte le aree sono disponibili per la pubblicazione")
    seen = set()
    catalog_info = plan_data["catalog"]
    associations = catalog_info["municipalities"]
    for area in areas.values():
        for code, municipality in area["municipalities"].items():
            if code in seen:
                raise ValueError(f"Codice catastale pubblicato in più aree: {code}")
            seen.add(code)
            labels = associations.get(code, {})
            for field in ("istat_code", "province_code", "admin_istat_code", "admin_name", "admin_cadastral_code"):
                municipality[field] = labels.get(field)
            municipality["name"] = labels.get("name", municipality["archive_name"])
    old_catalog = baseline.get("catalog", {})
    catalog_changed = catalog_info["fingerprint"] != old_catalog.get("fingerprint")
    if not staged and not plan_data["builds"] and not catalog_changed and (
        baseline.get("source", {}).get("sha256") == plan_data["source"]["sha256"]
    ):
        print("Nessuna variazione da pubblicare")
        return
    if catalog_changed:
        catalog_file = args.plan / catalog_info["file"]
        verify_file(catalog_file, catalog_info)
        catalog_tag = f"comuni-{region_code}-{args.version}"
        assets = releases.stage_release(
            args.repo, catalog_tag, [catalog_file],
            title=f"Confini comunali – {plan_data['region_name']}",
            notes="Fonte Istat, CC BY 4.0. Confini generalizzati riproiettati in WGS 84.",
            target=args.target,
        )
        staged[catalog_tag] = assets
        old_catalog = {
            key: val for key, val in catalog_info.items() if key not in {"municipalities", "file"}
        }
        old_catalog.update(assets[catalog_file.name])
        old_catalog["version"] = "sha256:" + old_catalog["sha256"]
        old_catalog["built_at"] = utc_now()
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "version": f"catalogo-{args.version}",
        "generated_at": utc_now(),
        "attribution": ATTRIBUTION,
        "license": {"id": LICENSE_ID, "url": LICENSE_URL},
        "bounds_crs": "OGC:CRS84",
        "regions": {**(previous or {}).get("regions", {}), region_code: {
            "code": region_code,
            "name": plan_data["region_name"],
            "istat_region": plan_data["istat_region"],
            "bbox": extent(area["bbox"] for area in areas.values()),
            "source": plan_data["source"],
            "build_revision": plan_data["build_revision"],
            "catalog": old_catalog,
            "areas": areas,
        }},
    }
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / "manifest.json"
    write_json(path, manifest)
    for tag, assets in staged.items():
        releases.publish_staged(args.repo, tag, expected=assets)
    if releases.load_latest_manifest(args.repo) != previous:
        raise ValueError("Il manifest pubblico è cambiato durante la preparazione della pubblicazione")
    releases.publish_manifest(args.repo, manifest["version"], path, target=args.target)
    print(f"Pubblicato il manifest {manifest['version']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    planner = commands.add_parser("plan")
    planner.add_argument("--region", default="lombardia")
    planner.add_argument("--repo")
    planner.add_argument("--source-archive", type=Path)
    planner.add_argument("--boundaries", type=Path)
    planner.add_argument("--registry", type=Path)
    planner.add_argument("--force-download", action="store_true")
    planner.add_argument("--area")
    planner.add_argument("--municipality")
    planner.add_argument("--output", type=Path, required=True)
    planner.add_argument("--github-output", type=Path)
    planner.set_defaults(run=plan)
    worker = commands.add_parser("area")
    worker.add_argument("--plan", type=Path, required=True)
    worker.add_argument("--source-dir", type=Path, required=True)
    worker.add_argument("--output", type=Path, required=True)
    worker.add_argument("--area", required=True)
    worker.add_argument("--repo")
    worker.add_argument("--version")
    worker.add_argument("--target")
    worker.add_argument("--allow-removals", action="store_true")
    worker.set_defaults(run=build_area)
    publisher = commands.add_parser("publish")
    publisher.add_argument("--plan", type=Path, required=True)
    publisher.add_argument("--reports", type=Path, required=True)
    publisher.add_argument("--output", type=Path, required=True)
    publisher.add_argument("--repo", required=True)
    publisher.add_argument("--version", required=True)
    publisher.add_argument("--target", required=True)
    publisher.set_defaults(run=finalize)
    args = parser.parse_args()
    if getattr(args, "version", None) and not re.fullmatch(r"[a-zA-Z0-9._-]+", args.version):
        parser.error("--version contiene caratteri non ammessi")
    args.run(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Errore della pipeline: {error}", file=sys.stderr)
        raise SystemExit(1) from error
