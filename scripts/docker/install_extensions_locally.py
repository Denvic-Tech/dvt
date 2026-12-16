"""Install catalog-compatible packages into a disposable test directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from contextlib import ExitStack
from pathlib import Path

from packaging.version import Version

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.docker.test_runner import PROJECT_DIR

from src.modules.extension_management.domain.policies import filter_compatible_versions
from src.modules.extension_management.infra.catalog import CatalogPayload, runtime_target
from src.modules.extension_management.infra.packages.artifact import (
    discard_staged_extension_package,
    stage_extension_package,
)
from src.modules.extension_management.infra.packages.dependencies import (
    build_guarded_install_command,
    extension_pip_environment,
    get_extension_wheelhouse,
)
from src.modules.extension_management.infra.packages.guarded_install import verify_requirements

import config


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Устанавливает расширения из дистрибьютора локально (без БД)."
    )
    parser.add_argument(
        "-e",
        "--extension",
        default=None,
        help="Имя конкретного расширения для установки (если не указано — все).",
    )
    parser.add_argument(
        "--distributor-url",
        default=None,
        help="Override EXTENSIONS_DISTRIBUTOR_URL and the DVT catalog default.",
    )
    parser.add_argument(
        "--target-dir",
        default=None,
        help="Директория для установки (по умолчанию EXTENSIONS_VOLUME_PATH или ./extensions).",
    )
    parser.add_argument(
        "--dvt-version",
        default=None,
        help="Версия DVT для фильтрации совместимых расширений (по умолчанию из pyproject.toml).",
    )
    parser.add_argument(
        "--dvt-channel",
        default=None,
        choices=("dev", "prod"),
        help="Канал: dev (все версии) или prod (только stable). По умолчанию DVT_EXTENSION_CHANNEL или dev.",
    )
    parser.add_argument(
        "--extension-version",
        default=None,
        help="Конкретная версия расширения для установки (если не указана — latest compatible).",
    )
    parser.add_argument(
        "--no-deps",
        action="store_true",
        help="Не устанавливать Python-зависимости.",
    )
    parser.add_argument(
        "--deps-only",
        action="store_true",
        help="Только установить Python-зависимости для уже присутствующих расширений (без скачивания).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Завершиться с ошибкой, если хотя бы одно расширение не удалось установить.",
    )
    return parser.parse_args(argv)


def resolve_distributor_url(cli_url: str | None) -> str:
    return (
        cli_url or os.getenv("EXTENSIONS_DISTRIBUTOR_URL") or config.EXTENSIONS.DISTRIBUTOR_URL
    ).rstrip("/")


def fetch_extension_list(distributor_url: str):
    request = urllib.request.Request(
        f"{distributor_url}/extensions", headers={"Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        catalog = CatalogPayload.model_validate(json.load(response))
    if len({item.name for item in catalog.extensions}) != len(catalog.extensions):
        raise ValueError("Duplicate extension identity in catalog")
    return catalog.extensions


def select_release(item, version: str, channel: str, requested: str | None):
    releases = filter_compatible_versions(
        (entry.to_domain() for entry in item.versions),
        current_dvt_version=version,
        target=runtime_target(),
    )
    return next(
        (
            r
            for r in releases
            if (channel == "dev" or r.channel == "stable")
            and (not requested or Version(r.version) == Version(requested))
        ),
        None,
    )


def stage_release(name, release, stack: ExitStack) -> Path:
    """Use the runtime archive validator. Do not replace files before validation."""
    if release.size_bytes > config.EXTENSIONS.PACKAGE_MAX_SIZE_BYTES:
        raise ValueError("Package exceeds the configured size limit")
    with tempfile.TemporaryFile() as archive:
        digest = hashlib.sha256()
        with urllib.request.urlopen(release.download_url, timeout=120) as response:
            while chunk := response.read(1024 * 1024):
                if archive.tell() + len(chunk) > release.size_bytes:
                    raise ValueError("Package exceeds catalog size")
                archive.write(chunk)
                digest.update(chunk)
        if archive.tell() != release.size_bytes or digest.hexdigest() != release.sha256:
            raise ValueError("Package size or SHA-256 differs from catalog")
        package = stage_extension_package(archive, f"{name}.dvtx")
    stack.callback(discard_staged_extension_package, package.package_id)
    if package.manifest.name != name or Version(package.manifest.version) != Version(
        release.version
    ):
        raise ValueError("Manifest identity or version differs from catalog")
    return package.root_dir


def install_dependencies(roots: list[Path]) -> None:
    groups = {}
    for root in roots:
        payload = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        requirements = payload["project"].get("dependencies", [])
        if not isinstance(requirements, list) or not all(isinstance(r, str) for r in requirements):
            raise ValueError(f"Invalid dependency list in {root.name}")
        if requirements:
            groups[root] = requirements
    if not groups:
        return
    # Resolve all manifests in one transaction. The runtime guard pins the host
    # and verifies wheel ownership before pip can change the environment.
    requirements = [r for group in groups.values() for r in group]
    first, *others = sorted(groups, key=lambda p: not get_extension_wheelhouse(p).is_dir())
    command = build_guarded_install_command(requirements, install_root=first)
    for root in others:
        if get_extension_wheelhouse(root).is_dir():
            options = build_guarded_install_command([], install_root=root)
            command[3:3] = options[3:]
    subprocess.run(command, env=extension_pip_environment(), check=True)
    verify_requirements(requirements)


def _install(args) -> None:
    target = Path(
        args.target_dir or os.getenv("EXTENSIONS_VOLUME_PATH") or PROJECT_DIR / "extensions"
    ).resolve()
    target.mkdir(parents=True, exist_ok=True)
    if args.deps_only:
        roots = [
            p
            for p in target.iterdir()
            if p.is_dir()
            and (p / "pyproject.toml").is_file()
            and (not args.extension or p.name == args.extension)
        ]
        if args.extension and not roots:
            raise ValueError("Requested extension is missing")
        install_dependencies(roots)
        return

    catalog = fetch_extension_list(resolve_distributor_url(args.distributor_url))
    version = args.dvt_version or config.APP.VERSION
    channel = args.dvt_channel or os.getenv("DVT_EXTENSION_CHANNEL", "dev")
    if channel not in {"prod", "dev"}:
        raise ValueError("Unknown DVT extension channel")
    expected = set(os.getenv("DVT_EXPECTED_EXTENSIONS", "").split())
    selected = {}
    with ExitStack() as stack:
        for item in catalog:
            if args.extension and args.extension not in {item.name, item.display_name}:
                continue
            release = select_release(item, version, channel, args.extension_version)
            if release is None:
                print(f"No compatible release for {item.name} on DVT {version}", file=sys.stderr)
                if args.extension or args.extension_version or item.name in expected:
                    raise ValueError("Required package version is unavailable")
                continue
            print(f"Selected {item.name} {release.version} sha256={release.sha256}", flush=True)
            try:
                selected[item.name] = stage_release(item.name, release, stack)
            except Exception as exc:
                if args.strict or args.extension or item.name in expected:
                    raise
                print(f"Skipping {item.name}: {exc}", file=sys.stderr)
        if expected.difference(selected):
            raise ValueError(f"Missing expected packages: {sorted(expected.difference(selected))}")
        if not selected and (args.extension or args.strict):
            raise ValueError("No compatible extensions were staged")
        if not args.no_deps:
            install_dependencies(list(selected.values()))
        for name, source in selected.items():
            destination = target / name
            if destination.is_symlink():
                raise ValueError("Refusing to replace a symlink")
            if destination.exists():
                shutil.rmtree(destination)
            shutil.move(str(source), str(destination))
        print(f"Installed {len(selected)} packages: {', '.join(sorted(selected))}")


def run(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        _install(args)
    except Exception as exc:
        print(f"Extension installation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    run()
