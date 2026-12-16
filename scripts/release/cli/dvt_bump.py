"""Bump the DVT version and lockfile without syncing the environment or writing Git refs."""

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMPONENTS = ("major", "minor", "patch")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:rc([1-9][0-9]*))?")


def version_key(value: str) -> tuple[int, int, int, bool, int]:
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError(f"Unsupported DVT version {value!r}. Expected X.Y.Z or X.Y.ZrcN (N >= 1).")
    major, minor, patch, rc = match.groups()
    # A stable release follows every candidate with the same three components.
    return int(major), int(minor), int(patch), rc is None, int(rc or 0)


def project_version(root: Path) -> str:
    with (root / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream).get("project")
    value = project.get("version") if isinstance(project, dict) else None
    if not value or not isinstance(value, str):
        raise ValueError("Missing [project].version in pyproject.toml.")
    return value


def bump_arguments(current: str, operation: str, rc: bool) -> list[str]:
    if rc and operation not in COMPONENTS:
        raise ValueError("--rc requires major, minor, or patch.")
    if "rc" in current and operation in COMPONENTS:
        raise ValueError(
            f"Cannot bump {operation} during the active release candidate {current}. "
            f"Use 'rc' for the next candidate or 'stable' to finish {current.partition('rc')[0]}."
        )
    if "rc" not in current and operation == "rc":
        raise ValueError(
            f"No active release candidate for {current}. "
            "Start one with 'major --rc', 'minor --rc', or 'patch --rc'."
        )
    if "rc" not in current and operation == "stable":
        raise ValueError(f"{current} is already stable. Choose major, minor, or patch.")
    return ["--bump", operation] + (["--bump", "rc"] if rc else [])


def check_tag(root: Path, target: str) -> None:
    tag = target.replace("rc", "-rc")
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/tags/{tag}"], cwd=root, check=False
    )
    if result.returncode == 0:
        raise ValueError(f"Git tag {tag} already exists locally. Check the release history.")
    if result.returncode != 1:
        raise ValueError(f"Could not check Git tag {tag}. Run this in a DVT Git checkout.")


def bump(root: Path, operation: str, *, rc: bool, dry_run: bool) -> None:
    current = project_version(root)
    previous = version_key(current)
    command = ["uv", "version", "--no-sync", "--short", *bump_arguments(current, operation, rc)]
    target = subprocess.check_output([*command, "--dry-run"], cwd=root, text=True).strip()
    if version_key(target) <= previous:
        raise ValueError(f"Expected a version newer than {current}, got {target}.")
    check_tag(root, target)
    if dry_run:
        print(f"Dry run: {current} -> {target}")
        return

    # uv can write pyproject.toml before dependency resolution fails. Preserve local edits.
    originals = {path: path.read_bytes() for path in (root / "pyproject.toml", root / "uv.lock")}
    try:
        subprocess.run(command, cwd=root, check=True, stdout=subprocess.DEVNULL)
        if project_version(root) != target:
            raise ValueError(f"uv did not set the expected version {target} in pyproject.toml.")
        subprocess.run(["uv", "lock", "--check"], cwd=root, check=True)
    except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt):
        for path, original in originals.items():
            path.write_bytes(original)
        raise
    print(f"Updated pyproject.toml and uv.lock: {current} -> {target}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("operation", choices=(*COMPONENTS, "rc", "stable"))
    parser.add_argument("--rc", action="store_true", help="Start a major, minor, or patch RC.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing files.")
    args = parser.parse_args(argv)
    try:
        bump(ROOT, args.operation, rc=args.rc, dry_run=args.dry_run)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
