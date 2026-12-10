"""Renew a published signed release manifest: same payload, new dates, current signing key."""

import argparse
import os
import re
import secrets
import shutil
import sys
import tomllib
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from scripts.release.build_manifest import (
    load_signer,
    manifest_expiry,
    sign_envelope,
    ttl_days,
    utc_text,
)

from services.installation_manager.domain.operation_state import ReleasePin
from services.installation_manager.domain.release_manifest import (
    UTC_DATE_PATTERN,
    StagingError,
    canonical_json,
    digest_of,
    strict_json,
)
from services.installation_manager.infrastructure.release_verification import TrustPolicy

RENEWED_FIELDS = frozenset({"issued_at", "expires_at"})


class RenewalRefused(ValueError):
    """A refusal whose message names no input value, so it can be printed."""


def signer_digest(cert: object) -> str | None:
    """Return the revocation digest of a certificate's public key, if it is readable."""
    try:
        return digest_of(bytes.fromhex(cert["public_key"]))
    except (KeyError, TypeError, ValueError):
        return None


def published_release(content: bytes, trust: TrustPolicy) -> tuple[dict, ReleasePin, datetime]:
    """Verify the published envelope as of its own issue time and return its raw payload.

    Only the reference time moves back: roots, revocation, both signatures, the certificate
    interval and the payload model are checked exactly as an installer checks them.
    """
    try:
        envelope = strict_json(content)
        payload = envelope["payload"]
        release_id, issued_at = payload["release_id"], payload["issued_at"]
        cert = envelope["signing_key"]
    except (KeyError, TypeError, ValueError, RecursionError):
        raise RenewalRefused("The published manifest is not a signed release envelope") from None
    if not isinstance(issued_at, str) or re.fullmatch(UTC_DATE_PATTERN, issued_at) is None:
        raise RenewalRefused("The published manifest has no readable issue time")
    if signer_digest(cert) in trust.revoked_signers:
        raise RenewalRefused("The trust policy has revoked the published manifest's signer")
    issued = datetime.fromisoformat(issued_at)
    try:
        pin = ReleasePin(release_id, digest_of(content))
        trust.verify(content, pin, now=issued)
    except (StagingError, TypeError, ValueError):
        raise RenewalRefused(
            "The published manifest does not verify under the trust policy at its issue time"
        ) from None
    return payload, pin, issued


def check_renewal(published: dict, renewed: dict) -> None:
    """Require the signed payloads to differ in exactly the two dates, both moved forward."""
    changed = {
        key for key in published.keys() | renewed.keys()
        if key not in published or key not in renewed
        or canonical_json(published[key]) != canonical_json(renewed[key])
    }
    if changed != RENEWED_FIELDS:
        raise RenewalRefused("The renewed payload must differ from the published one in dates only")
    if any(
        datetime.fromisoformat(renewed[key]) <= datetime.fromisoformat(published[key])
        for key in RENEWED_FIELDS
    ):
        raise RenewalRefused("Both manifest dates must move forward")


def project_ttl(source: Path) -> object:
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    return project["tool"]["dvt"]["release"]["manifest_ttl_days"]


def write_output(directory: Path, content: bytes) -> None:
    """Make ``directory`` appear at once with ``manifest.json`` in it; nothing is replaced."""
    if directory.exists() or directory.is_symlink():
        raise RenewalRefused("The output directory already exists")
    directory.parent.mkdir(parents=True, exist_ok=True)
    partial = directory.with_name(f".{directory.name}.{secrets.token_hex(8)}.partial")
    partial.mkdir()
    try:
        with (partial / "manifest.json").open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if directory.exists() or directory.is_symlink():
            raise RenewalRefused("The output directory already exists")
        partial.rename(directory)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    descriptor = os.open(directory.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def renew(args: argparse.Namespace, *, now: datetime | None = None) -> str:
    """Write the renewed envelope into ``args.output_dir`` and return its digest."""
    if args.output_dir.exists() or args.output_dir.is_symlink():
        raise RenewalRefused("The output directory already exists")
    trust = TrustPolicy.from_document(strict_json(args.trust.read_bytes()))
    content = args.manifest.read_bytes()
    published, pin, published_issued = published_release(content, trust)

    issued = (now or datetime.now(UTC)).replace(microsecond=0)
    signer, cert = load_signer(args.signer)
    if signer_digest(signer["signing_key"]) in trust.revoked_signers:
        raise RenewalRefused("The trust policy has revoked the current signing key")
    if datetime.fromisoformat(cert.valid_until) <= issued:
        raise RenewalRefused("The signing certificate ends before the new issue time")
    if issued < datetime.fromisoformat(cert.valid_from):
        raise RenewalRefused("The signing certificate is not yet valid at the new issue time")
    days = ttl_days(args.days if args.days is not None else project_ttl(args.source))
    expires = manifest_expiry(issued, days, cert)
    if expires <= datetime.fromisoformat(published["expires_at"]):
        raise RenewalRefused("The renewal would not move the expiry forward")
    if issued <= published_issued:
        raise RenewalRefused("The renewal would not move the issue time forward")

    payload = deepcopy(published)
    payload.update(issued_at=utc_text(issued), expires_at=utc_text(expires))
    renewed = sign_envelope(payload, signer)
    digest = digest_of(renewed)
    try:
        # The installer's own check, at the current time; the release pin keeps its identifier.
        trust.verify(renewed, ReleasePin(pin.release_id, digest), now=now)
    except StagingError:
        raise RenewalRefused(
            "The renewed manifest does not verify under the trust policy"
        ) from None
    check_renewal(published, strict_json(renewed)["payload"])
    write_output(args.output_dir, renewed)
    return digest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Published manifest.json")
    for name in ("signer", "trust", "output-dir"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--days", type=int, help="Validity in days (default: from pyproject.toml)")
    parser.add_argument(
        "--source", type=Path, default=Path(), help="Directory of the pyproject.toml to read"
    )
    args = parser.parse_args()
    try:
        digest = renew(args)
    except RenewalRefused as refusal:
        print(f"Renewal refused: {refusal}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, RecursionError):
        # Input validation can include entire objects, including signing credentials.
        print("Could not read or verify the renewal inputs", file=sys.stderr)
        return 1
    print(digest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
