from __future__ import annotations

import json
from dataclasses import replace

import pytest
from tests.data.installation_manager.verified_staging.fixtures import (
    NOW,
    ROOT,
    SIGNER,
    SOURCE_IMAGE,
    TARGET_IMAGE,
    make_compose,
    make_manifest,
    sign_manifest,
)

from services.installation_manager.domain.operation_state import FailureReason, ReleasePin
from services.installation_manager.domain.release_manifest import (
    ReleaseManifest,
    StagingError,
    canonical_json,
    digest_of,
)
from services.installation_manager.infrastructure.release_verification import (
    MANIFEST_CONTEXT,
    TrustPolicy,
)
from services.installation_manager.kernel import read_header

TRUST = TrustPolicy({"beta-root": ROOT.public_key().public_bytes_raw()})
PLATFORM = "linux/amd64"


def manifest() -> dict:
    return make_manifest(make_compose(TARGET_IMAGE, infrastructure=SOURCE_IMAGE))


def repacked(pin: ReleasePin, content: bytes, change) -> tuple[ReleasePin, bytes]:
    """Change the envelope after signing and pin the changed bytes."""
    envelope = json.loads(content)
    change(envelope)
    content = canonical_json(envelope)
    return replace(pin, manifest_digest=digest_of(content)), content


def rejected(content: bytes, pin: ReleasePin | None = None) -> StagingError:
    pin = pin or ReleasePin("dvt-1.24.0-beta-fixture", digest_of(content))
    with pytest.raises(StagingError) as error:
        TRUST.verify_signed(content, pin, now=NOW)
    assert error.value.reason is FailureReason.INVALID_PACKAGE
    with pytest.raises(StagingError):
        TRUST.verify(content, pin, now=NOW)
    return error.value


def test_unknown_fields_at_every_level_are_signed_and_ignored():
    payload = manifest()
    future = {"added": ["by", "a", "newer", "producer"]}
    payload["future"] = future
    payload["platforms"][PLATFORM]["future"] = future
    for image in payload["platforms"][PLATFORM]["images"].values():
        image["future"] = future
    payload["compatibility"]["future"] = future
    payload["environment"]["base"]["future"] = future
    payload["schema"]["from_releases"][0]["future"] = future
    pin, content = sign_manifest(payload, key_changes={"future": future})
    pin, content = repacked(pin, content, lambda envelope: envelope.update(future=future))

    signed = TRUST.verify_signed(content, pin, now=NOW)
    assert signed == payload
    assert TRUST.verify(content, pin, now=NOW) == ReleaseManifest.model_validate(manifest())

    def tamper_payload(envelope):
        envelope["payload"]["platforms"][PLATFORM]["future"] = "changed"

    def tamper_key(envelope):
        envelope["signing_key"]["future"] = "changed"

    for tamper in (tamper_payload, tamper_key):
        tampered_pin, tampered = repacked(pin, content, tamper)
        assert "trust chain" in str(rejected(tampered, tampered_pin))


def test_signed_payload_the_typed_model_rejects_still_has_a_readable_header():
    payload = manifest()
    payload.update(format_version=2, environment={"layout": "future"})
    images = payload["platforms"][PLATFORM]["images"]
    images["web"] = images.pop("gateway")
    payload["compatibility"]["minimum_preparer_version"] = "1.30.0"
    pin, content = sign_manifest(payload)

    header = read_header(TRUST.verify_signed(content, pin, now=NOW), PLATFORM)
    assert (header.version, header.minimum_preparer_version) == ("1.24.0", "1.30.0")
    with pytest.raises(StagingError, match="trust chain"):
        TRUST.verify(content, pin, now=NOW)


def resigned(**changes):
    """A correctly signed envelope whose payload or key carries the given values."""
    payload = dict(manifest(), **changes.pop("payload", {}))
    envelope = json.loads(sign_manifest(manifest(), key_changes=changes)[1])
    envelope["payload"] = payload
    signature = SIGNER.sign(MANIFEST_CONTEXT + canonical_json(payload))
    envelope["manifest_signature"] = signature.hex()
    return canonical_json(envelope)


def envelope_with(**changes) -> bytes:
    _, content = sign_manifest(manifest())
    envelope = json.loads(content)
    envelope.update(changes)
    return canonical_json(envelope)


@pytest.mark.parametrize("content", [
    b"[]",
    b'"payload"',
    b"\xff",
    b"[" * 100_000 + b"]" * 100_000,
    envelope_with(payload=[]),
    envelope_with(payload=None),
    envelope_with(signing_key="beta-root"),
    envelope_with(key_signature=7),
    envelope_with(manifest_signature="ab"),
    envelope_with(manifest_signature="AB" * 64),
    envelope_with(manifest_signature="zz" * 64),
    envelope_with(key_signature=" " + "00" * 63 + "0"),
    resigned(root_id=["beta-root"]),
    resigned(root_id={"beta": "root"}),
    resigned(root_id="unknown-root"),
    resigned(public_key=12),
    resigned(public_key="00" * 31),
    resigned(valid_from="2025-01-01T00:00:00"),
    resigned(valid_until=20320101),
    resigned(payload={"issued_at": "2026-01-01T00:00:00+00:00"}),
    resigned(payload={"expires_at": "2030-13-01T00:00:00Z"}),
    resigned(payload={"issued_at": "2030-01-01T00:00:00Z"}),
    resigned(payload={"release_id": 7}),
    resigned(payload={"release_id": ["dvt-1.24.0-beta-fixture"]}),
])
def test_malformed_envelopes_and_payloads_end_as_invalid_packages(content):
    assert "trust chain" in str(rejected(content))


def test_existing_failure_messages_are_kept():
    pin, content = sign_manifest(manifest())
    assert "pinned digest" in str(rejected(content + b"\n", pin))
    assert "identifier does not match" in str(
        rejected(content, replace(pin, release_id="another-release"))
    )
    with pytest.raises(StagingError, match="validity interval"):
        TRUST.verify_signed(content, pin, now=NOW.replace(year=2031))
