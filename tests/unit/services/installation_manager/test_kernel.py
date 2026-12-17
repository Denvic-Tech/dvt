from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from tests.data.installation_manager.verified_staging.fixtures import (
    TARGET_IMAGE,
    make_compose,
    make_manifest,
)

from services.installation_manager.infrastructure.operation_store import FORMAT_VERSION
from services.installation_manager.kernel import (
    JOURNAL_FORMATS,
    KERNEL,
    OFFLINE_STEP,
    Header,
    HeaderError,
    InstallerInfo,
    InstallerInfoError,
    MissingPlatform,
    installer_version,
    kernel_allows,
    parse_installer_info,
    read_header,
)

ROOT = Path(__file__).parents[4]
PLATFORM = "linux/amd64"
HEAVY = ("pydantic", "fastapi", "cryptography", "services.installation_manager.domain")


@pytest.fixture
def payload() -> dict:
    return make_manifest(make_compose(TARGET_IMAGE))


def run_python(*args: str) -> subprocess.CompletedProcess:
    # No data directory, network or settings: only the repository on the import path.
    return subprocess.run(
        [sys.executable, *args], cwd=ROOT, env={"PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=60, check=True,
    )


def test_journal_store_format_is_supported_by_the_kernel():
    assert FORMAT_VERSION in JOURNAL_FORMATS


def test_header_reads_only_its_fields_and_ignores_everything_else(payload):
    payload.update(format_version=2, environment="future layout", future={"nested": [1]})
    platform = payload["platforms"][PLATFORM]
    platform["images"] = {"installation_manager": dict(
        platform["images"]["installation_manager"], future=True,
    )}
    payload["compatibility"] = {"minimum_preparer_version": "1.24.0-rc8", "future": 1}
    del payload["schema"]

    assert read_header(payload, PLATFORM) == Header(
        "dvt-1.24.0-beta-fixture", "1.24.0", "stable", TARGET_IMAGE, "1.24.0-rc8",
    )


def mutate(path: tuple, value):
    def apply(payload):
        target = payload
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return payload
    return apply


IMAGE = ("platforms", PLATFORM, "images", "installation_manager")


@pytest.mark.parametrize("change", [
    lambda payload: [payload],
    mutate(("release_id",), 7),
    mutate(("release_id",), "-starts-with-a-dash"),
    mutate(("version",), "1.24"),
    mutate(("version",), "1.24.0\n"),
    mutate(("channel",), ""),
    mutate(("channel",), ["stable"]),
    mutate(("compatibility",), ["1.24.0"]),
    mutate(("compatibility", "minimum_preparer_version"), None),
    mutate(("platforms",), [PLATFORM]),
    mutate(("platforms", PLATFORM), "images"),
    mutate(("platforms", PLATFORM, "images"), {}),
    mutate(IMAGE, TARGET_IMAGE),
    mutate((*IMAGE, "reference"), "library/busybox@sha256:" + "2" * 64),
    mutate((*IMAGE, "reference"), "docker.io/library/busybox:latest"),
    mutate((*IMAGE, "reference"), "docker.io/" + "a" * 300 + "@sha256:" + "2" * 64),
])
def test_malformed_header_raises_only_the_kernel_error(payload, change):
    with pytest.raises(HeaderError) as error:
        read_header(change(copy.deepcopy(payload)), PLATFORM)
    assert not isinstance(error.value, MissingPlatform)


def test_missing_platform_is_distinguishable(payload):
    with pytest.raises(MissingPlatform):
        read_header(payload, "linux/arm64")


def test_kernel_rule_compares_release_versions():
    assert kernel_allows("1.25.0", "1.25.0-rc8")
    assert kernel_allows("1.25.0", "1.25.0")
    assert not kernel_allows("1.25.0-rc8", "1.25.0")


def test_installer_info_prints_one_json_line_without_settings():
    result = run_python("-m", "services.installation_manager", "installer-info", "ignored")
    assert result.stdout == (
        f'{{"format":1,"version":"{installer_version()}","kernels":[{KERNEL}],'
        '"journal_formats":[1],"offline_steps":[1]}\n'
    )
    assert json.loads(result.stdout)["journal_formats"] == list(JOURNAL_FORMATS)


def test_kernel_and_installer_info_import_no_installer_dependencies():
    probe = (
        "import json, runpy, sys\n"
        "import services.installation_manager.kernel\n"
        "sys.argv = ['installer', 'installer-info']\n"
        "runpy.run_module('services.installation_manager', run_name='__main__')\n"
        f"heavy = {HEAVY!r}\n"
        "sys.stderr.write(json.dumps(sorted(name for name in sys.modules if any(\n"
        "    name == prefix or name.startswith(prefix + '.') for prefix in heavy\n"
        "))))\n"
    )
    assert json.loads(run_python("-c", probe).stderr) == []


def test_installer_info_output_is_read_by_the_kernel_parser():
    result = run_python("-m", "services.installation_manager", "installer-info")
    assert parse_installer_info(result.stdout) == InstallerInfo(
        installer_version(), (KERNEL,), JOURNAL_FORMATS, (OFFLINE_STEP,),
    )


def test_installer_info_of_an_installer_before_the_offline_step_has_no_offline_steps():
    # The 1.24.1 installer prints exactly this shape.
    text = json.dumps({"format": 1, "version": "1.24.1", "kernels": [1], "journal_formats": [1]})
    assert parse_installer_info(text + "\n").offline_steps == ()


def test_installer_info_parser_ignores_unknown_keys():
    text = json.dumps({
        "format": 1, "version": "1.27.0-rc2", "kernels": [1, 2], "journal_formats": [1],
        "later": {"nested": [1]},
    })
    assert parse_installer_info(text + "\n") == InstallerInfo("1.27.0-rc2", (1, 2), (1,))


_INFO = {"format": 1, "version": "1.26.0", "kernels": [1], "journal_formats": [1]}


@pytest.mark.parametrize("text", [
    json.dumps({**_INFO, "format": 2}),
    json.dumps({**_INFO, "format": True}),
    json.dumps({key: value for key, value in _INFO.items() if key != "format"}),
    json.dumps({**_INFO, "version": 126}),
    json.dumps({**_INFO, "version": "latest"}),
    json.dumps({**_INFO, "kernels": 1}),
    json.dumps({**_INFO, "kernels": [True]}),
    json.dumps({**_INFO, "journal_formats": [1.0]}),
    json.dumps({**_INFO, "journal_formats": None}),
    json.dumps({**_INFO, "offline_steps": None}),
    json.dumps({**_INFO, "offline_steps": 1}),
    json.dumps({**_INFO, "offline_steps": [True]}),
    json.dumps([_INFO]),
    json.dumps(_INFO) + "\n" + json.dumps(_INFO) + "\n",
    json.dumps(_INFO) + "\n\n",
    "",
    "not json\n",
    json.dumps({**_INFO, "padding": "x" * 5000}),
])
def test_installer_info_parser_refuses_anything_unreadable(text):
    with pytest.raises(InstallerInfoError):
        parse_installer_info(text)
