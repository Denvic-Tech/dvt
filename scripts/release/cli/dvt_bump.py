"""Bump the DVT version and lockfile. In a terminal, offer to commit both files (default No)."""

import argparse
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
VERSION_FILES = ("pyproject.toml", "uv.lock")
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


def can_prompt() -> bool:
    return not os.environ.get("CI") and all(
        stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout)
    )


def commit_base(root: Path, commit: bool | None) -> bytes | None:
    if commit is False or (commit is None and not can_prompt()):
        return None

    # --only commits whole files, including any pre-existing unstaged edits.
    dirty = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", *VERSION_FILES], cwd=root
    )
    if dirty:
        reason = "pyproject.toml or uv.lock already has changes."
        if commit:
            raise ValueError(f"{reason} Commit or stash those changes before using --commit.")
        print(f"Skipping the commit prompt because {reason}")
        return None
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root)


def commit_bump(root: Path, base: bytes, message: str, *, ask: bool) -> None:
    updated = {path: (root / path).read_bytes() for path in VERSION_FILES}
    if ask:
        print(f"\nSuggested commit: {message}")
        try:
            answer = input("Commit only pyproject.toml and uv.lock? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            print("Left the version changes uncommitted.")
            return

    if (
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root) != base
        or subprocess.check_output(
            ["git", "diff", "--cached", "--name-only", "--", *VERSION_FILES], cwd=root
        )
        or any((root / path).read_bytes() != content for path, content in updated.items())
    ):
        raise ValueError(
            "HEAD or the version files changed during the bump. Review before committing."
        )
    result = subprocess.run(
        ["git", "commit", "--only", "-m", message, "--", *VERSION_FILES], cwd=root, check=False
    )
    if result.returncode:
        raise ValueError("Git commit failed. The version changes were kept for review.")


def bump(
    root: Path, operation: str, *, rc: bool, dry_run: bool, commit: bool | None = None
) -> None:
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

    base = commit_base(root, commit)
    # uv can write pyproject.toml before dependency resolution fails. Preserve local edits.
    originals = {root / path: (root / path).read_bytes() for path in VERSION_FILES}
    try:
        subprocess.run(command, cwd=root, check=True, stdout=subprocess.DEVNULL)
        if project_version(root) != target:
            raise ValueError(f"uv did not set the expected version {target} in pyproject.toml.")
        subprocess.run(["uv", "lock", "--check"], cwd=root, check=True)
    except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt):
        for path, original in originals.items():
            path.write_bytes(original)
        raise
    print(f"Updated pyproject.toml and uv.lock: {current} -> {target}", flush=True)
    # A declined or rejected commit must leave a successful bump intact.
    if base is not None:
        commit_bump(root, base, f"UPD version {current} -> {target}", ask=commit is None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("operation", choices=(*COMPONENTS, "rc", "stable"))
    parser.add_argument("--rc", action="store_true", help="Start a major, minor, or patch RC.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing files.")
    commits = parser.add_mutually_exclusive_group()
    commits.add_argument(
        "--commit", action="store_true", default=None, help="Commit the bump without prompting."
    )
    commits.add_argument(
        "--no-commit", dest="commit", action="store_false", help="Skip the commit prompt."
    )
    args = parser.parse_args(argv)
    try:
        bump(ROOT, args.operation, rc=args.rc, dry_run=args.dry_run, commit=args.commit)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
