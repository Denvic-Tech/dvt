"""Pinned trust and integrity checks for online or cached release material."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Self

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ..domain.operation_state import FailureReason, ReleasePin
from ..domain.release_manifest import (
    UTC_DATE_PATTERN,
    FileDescriptor,
    ReleaseManifest,
    StagingError,
    canonical_json,
    digest_of,
    strict_json,
)
from ..kernel import RELEASE_ID_PATTERN

KEY_CONTEXT = b"DVT release signing key v1\0"
MANIFEST_CONTEXT = b"DVT release manifest v1\0"
MAX_MANIFEST_BYTES = 256 * 1024
FORMAT_OR_TRUST = "The manifest format or release trust chain is invalid"


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise TypeError("A JSON object is required")
    return value


def _hex(value: object, size: int) -> bytes:
    if not isinstance(value, str):
        raise TypeError("A hexadecimal string is required")
    raw = bytes.fromhex(value)
    if len(raw) != size or raw.hex() != value:
        raise ValueError("A lowercase hexadecimal value of the expected size is required")
    return raw


def _date(value: object) -> datetime:
    if not isinstance(value, str) or re.fullmatch(UTC_DATE_PATTERN, value) is None:
        raise ValueError("A UTC date is required")
    return datetime.fromisoformat(value)


@dataclass(frozen=True)
class TrustPolicy:
    # Bootstrap pins public roots and configures revoked key fingerprints out of band.
    roots: Mapping[str, bytes]
    revoked_signers: frozenset[str] = field(default_factory=frozenset)

    def as_document(self) -> dict:
        return {
            "roots": {name: value.hex() for name, value in self.roots.items()},
            "revoked_signers": sorted(self.revoked_signers),
        }

    @classmethod
    def from_document(cls, document: dict) -> Self:
        return cls(
            {name: bytes.fromhex(value) for name, value in document["roots"].items()},
            frozenset(document["revoked_signers"]),
        )

    def verify_signed(
        self, content: bytes, pin: ReleasePin, *, now: datetime | None = None
    ) -> dict:
        """Return the raw signed payload; only the signature envelope is interpreted."""
        if len(content) > MAX_MANIFEST_BYTES or digest_of(content) != pin.manifest_digest:
            raise invalid_package("The signed manifest does not match the pinned digest")

        try:
            # Unknown envelope keys are ignored and never used.
            envelope = _object(strict_json(content))
            manifest = _object(envelope.get("payload"))
            cert = _object(envelope.get("signing_key"))
            key_signature = _hex(envelope.get("key_signature"), 64)
            manifest_signature = _hex(envelope.get("manifest_signature"), 64)
            root_id = cert.get("root_id")
            if not isinstance(root_id, str):
                raise TypeError("The signing key names no root")
            root = Ed25519PublicKey.from_public_bytes(self.roots[root_id])
            signer_bytes = _hex(cert.get("public_key"), 32)
            if digest_of(signer_bytes) in self.revoked_signers:
                raise InvalidSignature
            signer = Ed25519PublicKey.from_public_bytes(signer_bytes)
            # Both signatures cover the plain documents exactly as the producer signed them.
            root.verify(key_signature, KEY_CONTEXT + canonical_json(cert))
            signer.verify(manifest_signature, MANIFEST_CONTEXT + canonical_json(manifest))
            release_id = manifest.get("release_id")
            if not isinstance(release_id, str) or not re.fullmatch(RELEASE_ID_PATTERN, release_id):
                raise ValueError("The signed release identifier is malformed")
            issued = _date(manifest.get("issued_at"))
            expires = _date(manifest.get("expires_at"))
            valid_from = _date(cert.get("valid_from"))
            valid_until = _date(cert.get("valid_until"))
            if issued >= expires:
                raise ValueError("Invalid manifest validity interval")
            if not (
                valid_from <= issued < expires <= valid_until
                and issued <= (now or datetime.now(UTC)) < expires
            ):
                raise invalid_package("The release signature is outside its validity interval")
        except (InvalidSignature, KeyError, TypeError, ValueError, RecursionError):
            raise invalid_package(FORMAT_OR_TRUST) from None
        if release_id != pin.release_id:
            raise invalid_package("The signed release identifier does not match the operation")
        return manifest

    def verify(
        self, content: bytes, pin: ReleasePin, *, now: datetime | None = None
    ) -> ReleaseManifest:
        manifest = self.verify_signed(content, pin, now=now)
        try:
            return ReleaseManifest.model_validate(manifest)
        except (ValueError, RecursionError):
            raise invalid_package(FORMAT_OR_TRUST) from None


def invalid_package(problem: str) -> StagingError:
    return StagingError(
        FailureReason.INVALID_PACKAGE, problem, "Obtain the matching verified release package"
    )


def verify_file(content: bytes, descriptor: FileDescriptor, artifact: str) -> None:
    if len(content) != descriptor.size or digest_of(content) != descriptor.digest:
        raise invalid_package(f"The {artifact} artifact does not match the manifest")
