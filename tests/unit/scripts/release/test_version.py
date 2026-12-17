import os
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest
from scripts.release.cli import dvt_bump as version


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nname = "DVT"\nversion = "1.25.0rc5"\n')
    (tmp_path / "uv.lock").write_bytes(b"# original local file\r\n")
    return tmp_path


@pytest.mark.parametrize("component", ["major", "minor", "patch"])
@pytest.mark.parametrize("rc", [False, True])
def test_only_stable_can_start_a_new_release(component, rc):
    args = version.bump_arguments("1.25.0", component, rc)
    assert args == ["--bump", component] + (["--bump", "rc"] if rc else [])
    with pytest.raises(ValueError, match=rf"Cannot bump {component}.*1.25.0rc5.*'rc'.*'stable'"):
        version.bump_arguments("1.25.0rc5", component, rc)


@pytest.mark.parametrize(
    ("current", "operation", "rc", "message"),
    [
        ("1.25.0", "stable", False, "already stable"),
        ("1.25.0", "rc", False, "No active release candidate.*minor --rc"),
        ("1.25.0rc5", "stable", True, "--rc requires"),
        ("1.25.0rc5", "rc", True, "--rc requires"),
    ],
)
def test_invalid_combinations(current, operation, rc, message):
    with pytest.raises(ValueError, match=message):
        version.bump_arguments(current, operation, rc)


@pytest.mark.parametrize("value", ["1.25", "1.25.0-rc5", "1.25.0rc0", "1.25.0a1", "01.2.3"])
def test_invalid_version_format(value):
    with pytest.raises(ValueError, match="Unsupported DVT version"):
        version.version_key(value)


def test_downgrade_stops_before_writing(checkout, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value="1.25.0rc4\n"))
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    assert version.main(["rc"]) == 1
    assert "newer than 1.25.0rc5" in capsys.readouterr().err
    run.assert_not_called()


@pytest.mark.parametrize(("target", "tag"), [("1.25.0rc6", "1.25.0-rc6"), ("1.25.0", "1.25.0")])
def test_existing_release_tag_blocks_update(checkout, monkeypatch, capsys, target, tag):
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value=target))
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(subprocess, "run", run)
    assert version.main(["rc" if "rc" in target else "stable"]) == 1
    assert f"Git tag {tag} already exists" in capsys.readouterr().err
    run.assert_called_once_with(
        ["git", "show-ref", "--verify", "--quiet", f"refs/tags/{tag}"], cwd=checkout, check=False
    )


def test_dry_run_checks_tag_without_applying_bump(checkout, monkeypatch, capsys):
    preview = Mock(return_value="1.25.0\n")
    monkeypatch.setattr(subprocess, "check_output", preview)
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(subprocess, "run", run)
    assert version.main(["stable", "--dry-run"]) == 0
    assert "1.25.0rc5 -> 1.25.0" in capsys.readouterr().out
    assert "--dry-run" in preview.call_args.args[0]
    run.assert_called_once()
    assert run.call_args.args[0][-1] == "refs/tags/1.25.0"


@pytest.mark.parametrize("failure", [None, "version", "lock"])
def test_bump_checks_lock_and_restores_both_files_on_failure(checkout, monkeypatch, failure):
    project = checkout / "pyproject.toml"
    lock = checkout / "uv.lock"
    original = project.read_bytes(), lock.read_bytes()
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value="1.25.0rc6"))

    def run(command, **kwargs):
        assert kwargs["cwd"] == checkout
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 1)
        assert kwargs["check"]
        if command[1] == "version":
            assert "--no-sync" in command and "--dry-run" not in command
            project.write_bytes(original[0].replace(b"rc5", b"rc6"))
            lock.write_bytes(b"new lock")
        else:
            assert command == ["uv", "lock", "--check"]
        if command[1] == failure:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    if failure:
        assert version.main(["rc"]) == 1
        assert (project.read_bytes(), lock.read_bytes()) == original
    else:
        assert version.main(["rc"]) == 0
        assert version.project_version(checkout) == "1.25.0rc6"
        assert lock.read_bytes() == b"new lock"


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


@pytest.fixture
def release_repo(checkout, monkeypatch):
    if not shutil.which("git") or not shutil.which("uv"):
        pytest.skip("The commit flow needs Git and uv")
    # Never inherit a developer's index or hooks when pytest runs from a Git hook.
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    git(checkout, "init", "-q")
    git(checkout, "config", "user.name", "DVT test")
    git(checkout, "config", "user.email", "test@example.invalid")
    git(checkout, "config", "core.autocrlf", "false")
    project = checkout / "pyproject.toml"
    project.write_text(
        '[project]\nname = "DVT"\nversion = "1.25.0rc5"\nrequires-python = ">=3.13"\n'
        "[tool.uv]\npackage = false\n"
    )
    (checkout / "uv.lock").unlink()
    subprocess.run(["uv", "lock"], cwd=checkout, check=True)
    (checkout / "other.txt").write_text("original\n")
    git(checkout, "add", "pyproject.toml", "uv.lock", "other.txt")
    git(checkout, "commit", "-qm", "Initial")
    return checkout


@pytest.mark.parametrize("args", [[], ["--commit"]])
def test_commit_uses_only_bump_files_and_keeps_unrelated_index(release_repo, monkeypatch, args):
    other = release_repo / "other.txt"
    other.write_text("staged\n")
    git(release_repo, "add", "other.txt")
    other.write_text("unstaged\n")
    prompt = Mock(return_value=" Yes ")
    monkeypatch.setattr("builtins.input", prompt)
    if args:
        monkeypatch.setenv("CI", "true")
    assert version.main(["rc", *args]) == 0
    assert prompt.call_count == (0 if args else 1)
    assert git(release_repo, "log", "-1", "--format=%s") == "UPD version 1.25.0rc5 -> 1.25.0rc6"
    assert git(release_repo, "diff", "--name-only", "HEAD~", "HEAD").splitlines() == [
        "pyproject.toml",
        "uv.lock",
    ]
    assert git(release_repo, "show", ":other.txt") == "staged"
    assert other.read_text() == "unstaged\n"
    assert git(release_repo, "status", "--porcelain") == "MM other.txt"
    assert git(release_repo, "tag") == ""


@pytest.mark.parametrize("answer", ["", "n", EOFError, KeyboardInterrupt])
def test_declined_prompt_keeps_bump_uncommitted(release_repo, monkeypatch, answer):
    prompt = Mock(return_value=answer) if isinstance(answer, str) else Mock(side_effect=answer)
    monkeypatch.setattr("builtins.input", prompt)
    assert version.main(["stable"]) == 0
    assert "[y/N]" in prompt.call_args.args[0]
    assert git(release_repo, "log", "-1", "--format=%s") == "Initial"
    assert version.project_version(release_repo) == "1.25.0"
    assert not git(release_repo, "diff", "--cached", "--name-only")


@pytest.mark.parametrize("mode", ["--no-commit", "ci", "stdin", "stdout", "preview"])
def test_non_prompt_modes(release_repo, monkeypatch, mode):
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Unexpected prompt"))
    args = ["rc"]
    if mode == "ci":
        monkeypatch.setenv("CI", "true")
    elif mode in {"stdin", "stdout"}:
        monkeypatch.setattr(getattr(sys, mode), "isatty", lambda: False)
    elif mode == "preview":
        args.extend(["--dry-run", "--commit"])
    else:
        args.append(mode)
    assert version.main(args) == 0
    assert git(release_repo, "log", "-1", "--format=%s") == "Initial"
    assert version.project_version(release_repo) == (
        "1.25.0rc5" if mode == "preview" else "1.25.0rc6"
    )


@pytest.mark.parametrize(("file", "staged"), [("pyproject.toml", True), ("uv.lock", False)])
def test_existing_edits_prevent_committing(release_repo, monkeypatch, capsys, file, staged):
    monkeypatch.setattr(version, "can_prompt", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Unexpected prompt"))
    path = release_repo / file
    path.write_bytes(path.read_bytes() + b"# local edits\n")
    if staged:
        git(release_repo, "add", file)
    before = path.read_bytes()
    assert version.main(["rc", "--commit"]) == 1
    assert "already has changes" in capsys.readouterr().err
    assert path.read_bytes() == before
    assert version.project_version(release_repo) == "1.25.0rc5"
    assert version.main(["rc"]) == 0
    assert "Skipping the commit prompt" in capsys.readouterr().out
    assert version.project_version(release_repo) == "1.25.0rc6"
    assert git(release_repo, "log", "-1", "--format=%s") == "Initial"


@pytest.mark.parametrize("change", ["worktree", "index", "head"])
def test_edit_during_confirmation_cancels_commit(release_repo, monkeypatch, change):
    path = release_repo / "pyproject.toml"

    def confirm(_):
        if change == "worktree":
            path.write_bytes(path.read_bytes() + b"# concurrent edit\n")
        elif change == "index":
            git(release_repo, "add", "uv.lock")
        else:
            git(release_repo, "commit", "--allow-empty", "-qm", "Concurrent commit")
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    assert version.main(["rc"]) == 1
    if change == "worktree":
        assert path.read_bytes().endswith(b"# concurrent edit\n")
    if change == "index":
        assert git(release_repo, "diff", "--cached", "--name-only") == "uv.lock"
    expected = "Concurrent commit" if change == "head" else "Initial"
    assert git(release_repo, "log", "-1", "--format=%s") == expected


def test_rejected_commit_hook_keeps_validated_bump(release_repo):
    hook = release_repo / ".git/hooks/commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert version.main(["rc", "--commit"]) == 1
    assert git(release_repo, "log", "-1", "--format=%s") == "Initial"
    assert version.project_version(release_repo) == "1.25.0rc6"
    assert not git(release_repo, "diff", "--cached", "--name-only")
    subprocess.run(["uv", "lock", "--check"], cwd=release_repo, check=True)


def test_commit_flags_conflict():
    with pytest.raises(SystemExit) as exc:
        version.main(["rc", "--commit", "--no-commit"])
    assert exc.value.code == 2
