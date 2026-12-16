from io import BytesIO
from pathlib import Path

import pytest
from scripts.docker import install_extensions_locally as installer

from src.modules.extension_management.infra.catalog import ExtensionPayload, runtime_target


def catalog_item():
    return ExtensionPayload.model_validate(
        {
            "name": "sample-extension",
            "display_name": "Example",
            "description": "",
            "versions": [
                {
                    "version": version,
                    "channel": channel,
                    "target": runtime_target(),
                    "dvt_version": minimum,
                    "size_bytes": 3,
                    "sha256": "0" * 64,
                    "download_url": "https://example.invalid/package.dvtx",
                }
                for version, channel, minimum in (
                    ("3.0.0", "stable", ">=3.0.0"),
                    ("1.0.0", "stable", None),
                    ("2.0.0rc1", "rc", ">=1.24.0"),
                )
            ],
        }
    )


def test_catalog_selects_latest_compatible_build_and_honors_channel():
    item = catalog_item()
    assert installer.select_release(item, "1.25.0rc4", "dev", None).version == "2.0.0rc1"
    assert installer.select_release(item, "1.25.0rc4", "prod", None).version == "1.0.0"
    assert installer.select_release(item, "1.25.0rc4", "dev", "3.0.0") is None


def test_distributor_uses_application_configuration_unless_overridden(monkeypatch):
    monkeypatch.setenv("EXTENSIONS_DISTRIBUTOR_URL", "https://catalog.example/")
    assert (
        installer.resolve_distributor_url(installer.parse_args([]).distributor_url)
        == "https://catalog.example"
    )
    assert installer.resolve_distributor_url("https://cli.example") == "https://cli.example"


@pytest.mark.parametrize("strict", [True, False])
def test_invalid_hash_does_not_replace_existing_files(monkeypatch, tmp_path: Path, strict):
    monkeypatch.setattr(installer, "fetch_extension_list", lambda _: [catalog_item()])
    monkeypatch.setattr(installer.urllib.request, "urlopen", lambda *a, **kw: BytesIO(b"bad"))
    existing = tmp_path / "sample-extension"
    existing.mkdir()
    (existing / "original").write_text("old")
    args = ["--target-dir", str(tmp_path)]
    if strict:
        with pytest.raises(SystemExit, match="1"):
            installer.run([*args, "--strict"])
    else:
        installer.run(args)
    assert (existing / "original").read_text() == "old"


def test_strict_mode_rejects_missing_expected_packages(monkeypatch, tmp_path):
    monkeypatch.setenv("DVT_EXPECTED_EXTENSIONS", "absent")
    monkeypatch.setattr(installer, "fetch_extension_list", lambda _: [])
    with pytest.raises(SystemExit, match="1"):
        installer.run(["--target-dir", str(tmp_path), "--strict"])
