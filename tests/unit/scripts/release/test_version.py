import subprocess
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
