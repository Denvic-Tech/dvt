import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from scripts.release import acceptance, renew_manifest
from scripts.release.renew_manifest import RenewalRefused, check_renewal, renew
from tests.unit.scripts.release.test_release import PROJECT_RELEASE, package  # noqa: F401

from services.installation_manager.domain.release_manifest import (
    StagingError,
    canonical_json,
    digest_of,
    strict_json,
)
from services.installation_manager.infrastructure.release_verification import (
    KEY_CONTEXT,
    MANIFEST_CONTEXT,
)

DATES = ("issued_at", "expires_at")


def utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def certify(root, key, **validity) -> dict:
    certificate = {
        "root_id": "unit", "key_id": "unit-renewal",
        "public_key": key.public_key().public_bytes_raw().hex(),
        **{name: utc(value) for name, value in validity.items()},
    }
    return {
        "signing_key": certificate,
        "key_signature": root.sign(KEY_CONTEXT + canonical_json(certificate)).hex(),
        "private_key": key.private_bytes_raw().hex(),
    }


def publish(state, issued: datetime, expires: datetime) -> None:
    """Write the built release as published with the given dates by the fixture's signer."""
    signer = strict_json(state.signer.read_bytes())
    envelope = strict_json(state.built.read_bytes())
    envelope["payload"].update(issued_at=utc(issued), expires_at=utc(expires))
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signer["private_key"]))
    envelope.update(
        signing_key=signer["signing_key"], key_signature=signer["key_signature"],
        manifest_signature=key.sign(MANIFEST_CONTEXT + canonical_json(envelope["payload"])).hex(),
    )
    state.manifest.write_bytes(canonical_json(envelope))


@pytest.fixture
def release(package, tmp_path):  # noqa: F811
    """A published release whose root key this test holds, issued 30 days ago."""
    built, _ = package
    root = Ed25519PrivateKey.generate()
    trust = strict_json(built.trust.read_bytes())
    trust["roots"]["unit"] = root.public_key().public_bytes_raw().hex()
    built.trust.write_bytes(canonical_json(trust))
    signer = strict_json(built.signer.read_bytes())
    signer["key_signature"] = root.sign(KEY_CONTEXT + canonical_json(signer["signing_key"])).hex()
    built.signer.write_bytes(canonical_json(signer))
    now = datetime.now(UTC).replace(microsecond=0)
    state = SimpleNamespace(
        root=root, now=now, built=built.output_dir / "manifest.json",
        manifest=tmp_path / "published.json", signer=built.signer, trust=built.trust,
        days=200, source=tmp_path, output_dir=tmp_path / "renewed",
        certificate=signer["signing_key"],
    )
    publish(state, now - timedelta(days=30), now + timedelta(days=10))
    return state


def run_cli(state, monkeypatch, *extra) -> int:
    command = [
        "renew_manifest", "--manifest", str(state.manifest), "--signer", str(state.signer),
        "--trust", str(state.trust), "--output-dir", str(state.output_dir),
        "--source", str(state.source),
    ]
    if state.days is not None:
        command += ["--days", str(state.days)]
    monkeypatch.setattr(sys, "argv", [*command, *extra])
    return renew_manifest.main()


def renewed_payloads(state) -> tuple[dict, dict, bytes]:
    content = (state.output_dir / "manifest.json").read_bytes()
    published = strict_json(state.manifest.read_bytes())["payload"]
    return published, strict_json(content)["payload"], content


def test_renewed_envelope_verifies_now_and_differs_only_in_dates(release, monkeypatch, capsys):
    assert run_cli(release, monkeypatch) == 0
    published, renewed, content = renewed_payloads(release)
    assert capsys.readouterr().out.strip() == digest_of(content)
    assert [path.name for path in release.output_dir.iterdir()] == ["manifest.json"]
    assert [path.name for path in release.output_dir.parent.glob(".*.partial")] == []
    # The installer's verification at the current time accepts the renewed envelope.
    manifest = acceptance.verified_manifest(content, release.trust)
    assert manifest.release_id == published["release_id"]
    assert {key: value for key, value in renewed.items() if key not in DATES} == {
        key: value for key, value in published.items() if key not in DATES
    }
    issued, expires = (datetime.fromisoformat(renewed[key]) for key in DATES)
    assert issued > datetime.fromisoformat(published["issued_at"])
    assert expires > datetime.fromisoformat(published["expires_at"])
    assert expires - issued == timedelta(days=200)


def test_expired_published_manifest_can_still_be_renewed(release):
    valid_from = datetime.fromisoformat(release.certificate["valid_from"])
    publish(release, valid_from + timedelta(days=1), valid_from + timedelta(days=30))
    with pytest.raises(StagingError):
        acceptance.verified_manifest(release.manifest.read_bytes(), release.trust)
    digest = renew(release)
    published, renewed, content = renewed_payloads(release)
    assert digest == digest_of(content)
    acceptance.verified_manifest(content, release.trust)
    check_renewal(published, renewed)


def test_renewal_with_a_new_certificate_under_the_same_root(release):
    ends = release.now + timedelta(days=20)
    credentials = certify(
        release.root, Ed25519PrivateKey.generate(),
        valid_from=release.now - timedelta(days=1), valid_until=ends,
    )
    release.signer = release.signer.with_name("new-signer.json")
    release.signer.write_bytes(canonical_json(credentials))
    renew(release)
    published, renewed, content = renewed_payloads(release)
    assert strict_json(content)["signing_key"] == credentials["signing_key"]
    acceptance.verified_manifest(content, release.trust)
    # The configured 200 days are capped at the end of the new certificate.
    assert datetime.fromisoformat(renewed["expires_at"]) == ends
    check_renewal(published, renewed)


def test_days_default_to_the_release_settings_of_pyproject(release):
    (release.source / "pyproject.toml").write_text(PROJECT_RELEASE, encoding="utf-8")
    release.days = None
    renew(release)
    _, renewed, _ = renewed_payloads(release)
    issued, expires = (datetime.fromisoformat(renewed[key]) for key in DATES)
    assert expires - issued == timedelta(days=180)


@pytest.mark.parametrize("problem", [
    "tampered", "revoked", "revoked_new_signer", "not_forward", "certificate_ended",
    "foreign_root", "output_exists",
])
def test_renewal_refuses_before_writing(release, monkeypatch, capsys, problem):
    private_keys = {strict_json(release.signer.read_bytes())["private_key"]}
    if problem == "output_exists":
        release.output_dir.mkdir()
        (release.output_dir / "manifest.json").write_bytes(b"earlier")
    elif problem == "tampered":
        envelope = strict_json(release.manifest.read_bytes())
        envelope["payload"]["platforms"]["linux/amd64"]["images"]["ui"]["unpacked_bytes"] = 999
        release.manifest.write_bytes(canonical_json(envelope))
    elif problem == "revoked":
        trust = strict_json(release.trust.read_bytes())
        trust["revoked_signers"] = [
            digest_of(bytes.fromhex(release.certificate["public_key"]))
        ]
        release.trust.write_bytes(canonical_json(trust))
    elif problem == "not_forward":
        # Published to the end of the certificate, which the same certificate cannot extend.
        publish(
            release, release.now - timedelta(days=30),
            datetime.fromisoformat(release.certificate["valid_until"]),
        )
        release.days = 10**6
    else:
        root = release.root if problem != "foreign_root" else Ed25519PrivateKey.generate()
        ends = timedelta(days=-1 if problem == "certificate_ended" else 300)
        credentials = certify(
            root, Ed25519PrivateKey.generate(),
            valid_from=release.now - timedelta(days=60), valid_until=release.now + ends,
        )
        private_keys.add(credentials["private_key"])
        release.signer = release.signer.with_name("new-signer.json")
        release.signer.write_bytes(canonical_json(credentials))
        if problem == "revoked_new_signer":
            trust = strict_json(release.trust.read_bytes())
            trust["revoked_signers"] = [
                digest_of(bytes.fromhex(credentials["signing_key"]["public_key"]))
            ]
            release.trust.write_bytes(canonical_json(trust))
    assert run_cli(release, monkeypatch) == 1
    output = capsys.readouterr()
    # Each case is a named refusal, not an unreadable input.
    assert output.out == "" and output.err.startswith("Renewal refused: ")
    assert not any(key in output.err for key in private_keys)
    if problem == "output_exists":
        assert (release.output_dir / "manifest.json").read_bytes() == b"earlier"
    else:
        assert not release.output_dir.exists()
    assert [path.name for path in release.output_dir.parent.glob(".*.partial")] == []


@pytest.mark.parametrize("change", ["release_id", "removed", "added", "earlier"])
def test_check_renewal_accepts_only_moved_dates(release, change):
    published = strict_json(release.manifest.read_bytes())["payload"]
    renewed = dict(published, issued_at=utc(release.now), expires_at=utc(
        release.now + timedelta(days=200)
    ))
    check_renewal(published, renewed)
    if change == "release_id":
        renewed["release_id"] = "other-release"
    elif change == "removed":
        del renewed["environment"]
    elif change == "added":
        renewed["notes"] = "unsigned before"
    else:
        renewed["expires_at"] = utc(
            datetime.fromisoformat(published["expires_at"]) - timedelta(days=1)
        )
    with pytest.raises(RenewalRefused):
        check_renewal(published, renewed)
