"""Update a published release to a signed candidate in disposable Docker, then issue a receipt.

Phase 1 installs the published source release with its own signed launcher bootstrap and its
installer API. Phase 2 lets the source installer apply the candidate, which a catalog inside the
disposable host serves with the exact signed files; it first cancels one attempt at
``prepared``. Phase 3 lets the candidate's installer update to a generated next release whose
installer image has another digest and version (local registry and a test signer inside the
disposable host), so that the installer hand-over runs; one attempt is cancelled after the
hand-over and must return to the candidate's installer.

Requires a Docker host that permits a privileged disposable daemon. The runner's daemon only gets
that daemon's container, its volume and its image. No request leaves the disposable host except
pulls of pinned images and the download of the published source release. The receipt has the
format of the clean-install receipt and is written only after cleanup.
"""

from __future__ import annotations

import argparse
import copy
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

try:
    from scripts.release import test_install_candidate as install_test
except ModuleNotFoundError:  # The controller copy runs beside a copy of the clean-install test.
    import test_install_candidate as install_test  # type: ignore[no-redef]

PLATFORM = "linux/amd64"
DEFAULT_DIND = install_test.DEFAULT_DIND
DIGEST_IMAGE = install_test.DIGEST_IMAGE
# The registry:2 image of the Docker Distribution project (2.8.3), pinned by digest.
REGISTRY_IMAGE = (
    "docker.io/library/registry@sha256:"
    "a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
)
TIMEOUT = 7200
MIN_TIMEOUT, MAX_TIMEOUT = 600, 14400
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-?rc[1-9][0-9]*)?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CATALOG_PATH = "/api/v1/dvt/releases"
MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_ASSET_BYTES = 4 * 1024 * 1024
# Where the repository records the production catalog origin and trust roots.
SOURCE_POLICY = (
    Path(__file__).resolve().parents[2] / "services/installation_manager/legacy_bridge/catalog.json"
)
TEST_ROOT_ID = "dvt-update-e2e-root"
TEST_KEY_ID = "dvt-update-e2e-signer"
# Room for the one changed file of the generated installer image in the disk preflight.
BUDGET_MARGIN = (1024 * 1024, 1024 * 1024, 16)

# Layout inside the disposable host.
CASE = Path("/case")
INPUTS = CASE / "input"
DATA = CASE / "data"
TLS = CASE / "tls"
PROJECT = "dvt-update-candidate"
MANAGER_PORT = 8888
APP_PORT = 8080
REGISTRY_PORT = 5443
REGISTRY_NAME = "dvt-update-e2e-registry"
PROBE_NAME = "dvt-update-e2e-probe"
CONTROL = ".bootstrap"
SWITCH = "installer-switch"
HISTORY = "installer-history"
INSTALL_SECONDS = 2700
PREPARE_SECONDS = 1800
APPLY_SECONDS = 2700
CANCEL_SECONDS = 900
TERMINAL = frozenset({"succeeded", "cancelled", "failed", "recovery_required"})
FAILURE_LINE = re.compile(rb"^DVT_UPDATE_FAILURE [a-z0-9_=.,:@/ -]{1,400}$", re.MULTILINE)


class Refusal(ValueError):
    """A check of this test failed. The message is fixed text and safe to print."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise Refusal(message)


def same_version(left: str, right: str) -> bool:
    from packaging.version import InvalidVersion, Version

    try:
        return Version(left) == Version(right)
    except (InvalidVersion, TypeError):
        return False


def version_tag(value: str) -> str:
    from services.installation_manager.application.release_catalog import version_tag as tag

    return tag(value)


def next_version(version: str) -> str:
    """The generated release follows the candidate as the next stable patch release."""
    from packaging.version import Version

    parsed = Version(version)
    require(len(parsed.release) == 3, "Use a three-part candidate version")
    major, minor, micro = parsed.release
    return f"{major}.{minor}.{micro + 1}"


def utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def trust_document(value: object) -> dict:
    """The exact two-key trust shape that every installer accepts as an override."""
    require(
        isinstance(value, dict)
        and isinstance(value.get("roots"), dict)
        and value["roots"]
        and all(
            isinstance(name, str) and isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)
            for name, key in value["roots"].items()
        )
        and isinstance(value.get("revoked_signers", []), list)
        and all(
            isinstance(item, str) and DIGEST.fullmatch(item)
            for item in value.get("revoked_signers", [])
        ),
        "Invalid release trust document",
    )
    return {
        "roots": dict(value["roots"]),
        "revoked_signers": list(value.get("revoked_signers", [])),
    }


def merged_trust(*documents: dict) -> dict:
    roots: dict[str, str] = {}
    revoked: set[str] = set()
    for document in map(trust_document, documents):
        for name, key in document["roots"].items():
            require(roots.setdefault(name, key) == key, "Two trust roots share one identifier")
        revoked.update(document["revoked_signers"])
    return {"roots": roots, "revoked_signers": sorted(revoked)}


@dataclass(frozen=True)
class Signed:
    """A signed release envelope verified against its trust policy, with verified files."""

    content: bytes
    release: object
    pin: object
    trust: dict
    files: dict[str, bytes]

    @property
    def images(self) -> dict[str, str]:
        return {
            role: image.reference for role, image in self.release.platforms[PLATFORM].images.items()
        }

    @property
    def installer(self) -> str:
        return self.images["installation_manager"]

    @property
    def revision(self) -> str:
        return self.release.database_schema.target_revision


def verify_release(content: bytes, trust: dict, files: dict[str, bytes]) -> Signed:
    """Verify an envelope and the packaged files that are supplied with it."""
    from services.installation_manager.domain.operation_state import ReleasePin
    from services.installation_manager.domain.release_manifest import (
        SignedRelease,
        digest_of,
        strict_json,
    )
    from services.installation_manager.infrastructure.release_verification import (
        MAX_MANIFEST_BYTES,
        TrustPolicy,
        verify_file,
    )

    require(len(content) <= MAX_MANIFEST_BYTES, "The manifest is too large")
    envelope = SignedRelease.model_validate(strict_json(content))
    pin = ReleasePin(envelope.payload.release_id, digest_of(content))
    trust = trust_document(trust)
    release = TrustPolicy.from_document(trust).verify(content, pin)
    require(PLATFORM in release.platforms, "The release has no linux/amd64 platform")
    platform = release.platforms[PLATFORM]
    descriptors = {"compose.yaml": platform.compose, "bootstrap.py": platform.bootstrap}
    for name, data in files.items():
        verify_file(data, descriptors[name], name)
    return Signed(content, release, pin, trust, dict(files))


def verified_candidate(manifest: Path, assets: Path, trust_path: Path) -> Signed:
    """The candidate and its content-addressed packaged assets, as the publisher holds them."""
    from services.installation_manager.domain.release_manifest import (
        SignedRelease,
        strict_json,
    )

    content = manifest.read_bytes()
    envelope = SignedRelease.model_validate(strict_json(content))
    require(set(envelope.payload.platforms) == {PLATFORM}, "Only linux/amd64 is tested")
    platform = envelope.payload.platforms[PLATFORM]
    files = {}
    for name, descriptor in (
        ("compose.yaml", platform.compose),
        ("bootstrap.py", platform.bootstrap),
    ):
        # Publisher's packaged assets, never a source checkout fallback.
        relative = Path(urlsplit(descriptor.url).path.lstrip("/"))
        source = (assets / relative).resolve(strict=True)
        require(source.is_relative_to(assets.resolve()), "A packaged asset escapes its directory")
        files[name] = source.read_bytes()
    return verify_release(content, strict_json(trust_path.read_bytes()), files)


def source_policy(origin: str | None, trust_file: Path | None) -> tuple[str, dict]:
    """The published catalog of the source: production by default, as the repository records it."""
    from services.installation_manager.domain.release_manifest import strict_json
    from services.installation_manager.infrastructure.staging_downloads import https_origin

    recorded = strict_json(SOURCE_POLICY.read_bytes())
    trust = strict_json(trust_file.read_bytes()) if trust_file else recorded["trust"]
    return https_origin(origin or recorded["origin"]), trust_document(trust)


def https_fetch(url: str, limit: int) -> bytes:
    """One bounded HTTPS download with the system CAs and no redirects."""
    import ssl
    import urllib.request

    require(urlsplit(url).scheme == "https", "Only HTTPS downloads are allowed")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        NoRedirect,
    )
    request = urllib.request.Request(url, headers={"User-Agent": "dvt-release-update-test"})
    with opener.open(request, timeout=60) as response:
        require(response.status == 200, "A published source file is unavailable")
        content = response.read(limit + 1)
    require(len(content) <= limit, "A published source file exceeds its size limit")
    return content


def fetch_source(origin: str, trust: dict, version: str, fetch) -> Signed:
    """Find the published source release in its catalog and verify it and its launcher."""
    from services.installation_manager.domain.release_manifest import digest_of, strict_json
    from services.installation_manager.infrastructure.release_verification import (
        MAX_MANIFEST_BYTES,
    )

    listing = strict_json(fetch(origin + CATALOG_PATH, MAX_CATALOG_BYTES))
    rows = listing.get("releases") if isinstance(listing, dict) else None
    require(isinstance(rows, list), "The source catalog is unreadable")
    rows = [
        row
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("version"), str)
        and same_version(row["version"], version)
    ]
    require(len(rows) == 1, "The source catalog does not list the source release exactly once")
    (row,) = rows
    digest = row.get("manifest_digest")
    require(
        isinstance(digest, str)
        and DIGEST.fullmatch(digest)
        and row.get("manifest_url")
        == f"{origin}{CATALOG_PATH}/{version_tag(version)}/manifest/{digest}",
        "The source catalog entry has no immutable manifest address",
    )
    content = fetch(row["manifest_url"], MAX_MANIFEST_BYTES)
    require(digest_of(content) == digest, "The source manifest differs from its catalog digest")
    envelope = strict_json(content)
    descriptor = envelope["payload"]["platforms"][PLATFORM]["bootstrap"]
    require(urlsplit(descriptor["url"]).scheme == "https", "The source launcher is not on HTTPS")
    bootstrap = fetch(descriptor["url"], MAX_ASSET_BYTES)
    source = verify_release(content, trust, {"bootstrap.py": bootstrap})
    require(
        same_version(source.release.version, version), "The source manifest names another version"
    )
    require(
        source.release.database_schema.initial_install,
        "The source release does not permit a first installation",
    )
    return source


def source_catalog(origin: str, source: Signed) -> dict:
    """The catalog configuration that the public launcher would hand to the source bootstrap."""
    from services.installation_manager.infrastructure.staging_downloads import https_origin

    platform = source.release.platforms[PLATFORM]
    assets = [origin, https_origin(platform.compose.url), https_origin(platform.bootstrap.url)]
    return {
        "origin": origin,
        "trust": source.trust,
        "registry_hosts": sorted({image.partition("/")[0] for image in source.images.values()}),
        "asset_origins": list(dict.fromkeys(assets)),
    }


@dataclass(frozen=True)
class Expectations:
    """What the signed manifests say the update must look like."""

    source_version: str
    source_revision: str
    candidate_version: str
    candidate_revision: str
    source_installer: str
    candidate_installer: str
    migration: bool
    gateway_reused: bool
    next_version: str

    def application_version(self, before: str) -> str:
        """A release that reuses the Gateway image keeps reporting the application it reuses."""
        return before if self.gateway_reused else self.candidate_version


def derive_expectations(source: Signed, candidate: Signed) -> Expectations:
    from packaging.version import Version

    old, new = source.release, candidate.release
    require(
        Version(new.version) > Version(old.version), "The candidate must be newer than the source"
    )
    routes = [
        route
        for route in new.database_schema.from_releases
        if same_version(route.version, old.version)
    ]
    require(
        len(routes) == 1, "The candidate does not accept the source release as an update source"
    )
    (route,) = routes
    require(
        route.revision == source.revision,
        "The candidate expects the source release at another schema revision",
    )
    require(
        Version(old.version) >= Version(new.compatibility.minimum_preparer_version),
        "The candidate requires a newer installer than the source release",
    )
    asset_hosts = {
        urlsplit(descriptor.url).hostname
        for descriptor in (new.platforms[PLATFORM].compose, new.platforms[PLATFORM].bootstrap)
    }
    require(
        not asset_hosts & {image.partition("/")[0] for image in candidate.images.values()},
        "The candidate's asset host is also an image registry",
    )
    return Expectations(
        source_version=old.version,
        source_revision=source.revision,
        candidate_version=new.version,
        candidate_revision=candidate.revision,
        source_installer=source.installer,
        candidate_installer=candidate.installer,
        migration=route.migration != "none",
        gateway_reused=candidate.images["gateway"] == source.images["gateway"],
        next_version=next_version(new.version),
    )


def expect_handover(has_kernel: bool, installed: str, target: str) -> bool:
    """An installer with the kernel hands an update over unless the installer image stays."""
    return has_kernel and installed != target


def kernel_probe(returncode: int | None, output: str) -> bool:
    """Read ``installer-info``. An installer without the kernel fails, prints something else or
    never ends (None); the hand-over checks then catch a wrong guess."""
    if returncode != 0:
        return False
    from services.installation_manager.kernel import (
        KERNEL,
        InstallerInfoError,
        parse_installer_info,
    )

    try:
        return KERNEL in parse_installer_info(output).kernels
    except InstallerInfoError:
        return False


def generate_signer(now: datetime, days: int = 2) -> tuple[dict, dict]:
    """A throwaway root and signer; the root's private key never leaves this function."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from services.installation_manager.domain.release_manifest import canonical_json
    from services.installation_manager.infrastructure.release_verification import KEY_CONTEXT

    root, signer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    certificate = {
        "root_id": TEST_ROOT_ID,
        "key_id": TEST_KEY_ID,
        "public_key": signer.public_key().public_bytes_raw().hex(),
        "valid_from": utc_text(now - timedelta(minutes=10)),
        "valid_until": utc_text(now + timedelta(days=days)),
    }
    credentials = {
        "signing_key": certificate,
        "key_signature": root.sign(KEY_CONTEXT + canonical_json(certificate)).hex(),
        "private_key": signer.private_bytes_raw().hex(),
    }
    trust = {
        "roots": {TEST_ROOT_ID: root.public_key().public_bytes_raw().hex()},
        "revoked_signers": [],
    }
    return credentials, trust


def sign_release(payload: dict, signer: dict) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from services.installation_manager.domain.release_manifest import canonical_json
    from services.installation_manager.infrastructure.release_verification import (
        MANIFEST_CONTEXT,
    )

    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signer["private_key"]))
    return canonical_json(
        {
            "payload": payload,
            "signing_key": signer["signing_key"],
            "key_signature": signer["key_signature"],
            "manifest_signature": key.sign(MANIFEST_CONTEXT + canonical_json(payload)).hex(),
        }
    )


def replace_installer(compose: bytes, current: str, installer: str) -> bytes:
    """Pin another installer image in a pinned Compose, the way the release producer writes it."""
    import yaml

    model = yaml.safe_load(compose)
    service = model["services"]["installation_manager"]
    require(service["image"] == current, "The candidate Compose pins another installer image")
    service["image"] = installer
    return yaml.safe_dump(model, sort_keys=False, allow_unicode=True).encode("utf-8")


def asset_descriptor(origin: str, filename: str, content: bytes) -> tuple[dict, str]:
    from services.installation_manager.domain.release_manifest import digest_of

    digest = digest_of(content)
    url = f"{origin}/dvt/release-assets/{digest.removeprefix('sha256:')}/{filename}"
    return {"url": url, "digest": digest, "size": len(content)}, url


def next_release(
    candidate: Signed,
    *,
    version: str,
    installer: str,
    origin: str,
    signer: dict,
    now: datetime,
) -> tuple[bytes, dict[str, bytes]]:
    """The candidate re-signed as the next release: only the installer image and its version change.

    Returns the envelope and the packaged assets by URL.
    """
    from services.installation_manager.domain.release_manifest import strict_json

    payload = copy.deepcopy(strict_json(candidate.content)["payload"])
    platform = payload["platforms"][PLATFORM]
    previous = platform["images"]["installation_manager"]
    compose = replace_installer(candidate.files["compose.yaml"], previous["reference"], installer)
    bootstrap = candidate.files["bootstrap.py"]
    compose_info, compose_url = asset_descriptor(origin, "compose.yaml", compose)
    bootstrap_info, bootstrap_url = asset_descriptor(origin, "bootstrap.py", bootstrap)
    current = payload["version"]
    payload.update(
        release_id=f"dvt-{version}-update-e2e",
        version=version,
        channel="rc" if "rc" in version else "stable",
        issued_at=utc_text(now - timedelta(minutes=1)),
        expires_at=utc_text(now + timedelta(days=1)),
        compatibility={
            **payload["compatibility"],
            "manager_version": version,
            "executor_version": version,
            "minimum_preparer_version": current,
        },
        schema={
            **payload["schema"],
            "initial_install": False,
            "from_releases": [
                {
                    "version": current,
                    "revision": payload["schema"]["target_revision"],
                    "migration": "none",
                    "rollback": "compatible_apps",
                }
            ],
        },
    )
    compressed, unpacked, inodes = BUDGET_MARGIN
    platform.update(
        compose=compose_info,
        bootstrap=bootstrap_info,
        images={
            **platform["images"],
            "installation_manager": {
                "reference": installer,
                "compressed_bytes": previous["compressed_bytes"] + compressed,
                "unpacked_bytes": previous["unpacked_bytes"] + unpacked,
                "unpacked_inodes": previous["unpacked_inodes"] + inodes,
            },
        },
    )
    payload["platforms"] = {PLATFORM: platform}
    return sign_release(payload, signer), {compose_url: compose, bootstrap_url: bootstrap}


def set_project_version(pyproject: str, version: str) -> str:
    """Change only the ``[project]`` version, which an installer reports as its own."""
    import tomllib

    lines = pyproject.splitlines(keepends=True)
    table = None
    found = []
    for index, line in enumerate(lines):
        header = re.fullmatch(r"\s*\[([^\[\]]+)\]\s*", line)
        if header:
            table = header[1].strip()
        elif table == "project" and re.fullmatch(r'version = "[^"]+"\s*', line):
            found.append(index)
    require(len(found) == 1, "The installer image has no single project version line")
    ending = lines[found[0]][len(lines[found[0]].rstrip("\r\n")) :]
    lines[found[0]] = f'version = "{version}"{ending}'
    result = "".join(lines)
    require(
        tomllib.loads(result)["project"]["version"] == version,
        "The installer image version was not changed",
    )
    return result


def catalog_row(content: bytes, origin: str, published_at: str) -> dict:
    """One catalog entry with exactly the fields of the first catalog format."""
    from services.installation_manager.domain.release_manifest import digest_of, strict_json

    payload = strict_json(content)["payload"]
    schema = payload["schema"]
    tag = version_tag(payload["version"])
    digest = digest_of(content)
    return {
        "format_version": 1,
        "version": tag,
        "channel": payload["channel"],
        "release_id": payload["release_id"],
        "published_at": published_at,
        "platforms": sorted(payload["platforms"]),
        "distributions": payload["environment"]["distributions"],
        "initial_install": schema["initial_install"],
        "target_revision": schema["target_revision"],
        "from_releases": [
            {"version": route["version"], "revision": route["revision"]}
            for route in schema["from_releases"]
        ],
        "manifest_digest": digest,
        "manifest_url": f"{origin}{CATALOG_PATH}/{tag}/manifest/{digest}",
    }


class CatalogFiles:
    """The exact bytes a Distributor serves for the releases offered inside the disposable host."""

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._rows: list[dict] = []
        self._files: dict[str, bytes] = {}

    def add(self, content: bytes, origin: str, assets: dict[str, bytes], published_at: str) -> dict:
        from services.installation_manager.domain.release_manifest import canonical_json

        row = catalog_row(content, origin, published_at)
        files = {urlsplit(row["manifest_url"]).path: content}
        files.update((urlsplit(url).path, data) for url, data in assets.items())
        with self._lock:
            for path, data in files.items():
                require(self._files.setdefault(path, data) == data, "Two files claim one address")
            self._rows.append(row)
            self._files[CATALOG_PATH] = canonical_json(
                {"format_version": 1, "releases": self._rows}
            )
        return row

    def get(self, path: str) -> bytes | None:
        with self._lock:
            return self._files.get(path)


def tls_material(address: str, hosts: list[str], now: datetime) -> tuple[bytes, bytes, bytes]:
    """A throwaway CA and one server certificate for the catalog, its assets and the registry.

    Returns the CA certificate, the server certificate and the server key. The CA key is
    discarded, so the CA can certify nothing else.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def name(text: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])

    start, end = now - timedelta(minutes=10), now + timedelta(days=2)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    usage = dict.fromkeys(
        (
            "digital_signature",
            "content_commitment",
            "key_encipherment",
            "data_encipherment",
            "key_agreement",
            "key_cert_sign",
            "crl_sign",
            "encipher_only",
            "decipher_only",
        ),
        False,
    )
    ca = (
        x509.CertificateBuilder()
        .subject_name(name("DVT update test CA"))
        .issuer_name(name("DVT update test CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                **{**usage, "digital_signature": True, "key_cert_sign": True, "crl_sign": True}
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )
    names = [x509.IPAddress(ipaddress.ip_address(address)), *map(x509.DNSName, hosts)]
    server = (
        x509.CertificateBuilder()
        .subject_name(name("dvt-update-test"))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(**{**usage, "digital_signature": True}),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.SubjectAlternativeName(names), False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    return (
        ca.public_bytes(pem),
        server.public_bytes(pem),
        key.private_bytes(
            pem,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def private_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    """Atomically replace a root-owned installer file with the given mode."""
    descriptor, temporary = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def repoint(
    data: Path,
    *,
    origin: str,
    ca: bytes,
    trust: list[dict],
    registry_hosts: list[str],
    asset_origins: list[str],
) -> None:
    """Point an idle installation at another catalog, keeping the roots it already trusts.

    Changes only what every installer reads on each catalog request and at each executor
    start: ``host.json`` (catalog origin, registry and asset allowlists), the owner's trust
    override and the catalog CA. ``host.json`` is rewritten under ``launch.lock``, the lock
    under which installers read and write it.
    """
    import fcntl

    control = data / CONTROL
    with (control / "launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads((control / "host.json").read_bytes())
        catalog = config["release_catalog"]
        override = control / "release-trust.json"
        installed = json.loads(override.read_bytes()) if override.exists() else catalog["trust"]
        merged = merged_trust(installed, *trust)
        catalog["origin"] = origin
        catalog["registry_hosts"] = sorted({*catalog.get("registry_hosts", []), *registry_hosts})
        catalog["asset_origins"] = list(
            dict.fromkeys([*catalog.get("asset_origins", []), *asset_origins])
        )
        private_write(control / "release-catalog-ca.pem", ca)
        private_write(override, json.dumps(merged, sort_keys=True).encode("ascii"))
        private_write(control / "host.json", json.dumps(config).encode("utf-8"))


def eventually(
    check,
    timeout: float,
    message: str,
    *,
    poll: float = 3.0,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Repeat a check until it returns a true value; transient errors count as not yet."""
    import httpx

    deadline = clock() + timeout
    while True:
        try:
            value = check()
        except (
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            OSError,
            httpx.HTTPError,
            subprocess.SubprocessError,
        ):
            value = None
        if value:
            return value
        require(clock() < deadline, message)
        sleep(poll)


def note(progress: dict, view: dict) -> None:
    progress["stage"] = view.get("stage")
    progress["failure"] = view.get("failure")
    progress["actions"] = ",".join(view.get("actions") or ()) or "none"


def wait_stage(
    read_view,
    wanted: set[str],
    *,
    timeout: float,
    executor_running,
    progress: dict,
    clock=time.monotonic,
    sleep=time.sleep,
    poll: float = 3.0,
    pause_confirm: float = 12.0,
    idle_limit: float = 300.0,
) -> dict:
    """Follow an operation until it shows a wanted stage.

    Refuses when it ends at another terminal stage, rests on a failure with an action offered
    and no executor running, waits for an action without a failure for ``idle_limit``, or the
    time is up. An unreachable installer (a manager restart) is waited for.
    """
    deadline = clock() + timeout
    paused = None
    while True:
        view = read_view()
        if view is not None:
            note(progress, view)
            stage = view.get("stage")
            if stage in wanted:
                return view
            require(stage not in TERMINAL, "The operation ended at another stage")
            if view.get("actions") and not executor_running():
                paused = clock() if paused is None else paused
                require(
                    not view.get("failure") or clock() - paused < pause_confirm,
                    "The operation stopped on a failure",
                )
                require(clock() - paused < idle_limit, "The operation waits for an action")
            else:
                paused = None
        require(clock() < deadline, "The operation did not reach the expected stage in time")
        sleep(poll)


class ManagerApi:
    """The installer's machine API: the surfaces that every installer since 1.24.0 offers."""

    def __init__(self, client, progress: dict, *, sleep=time.sleep) -> None:
        self.client = client
        self.progress = progress
        self.sleep = sleep

    def _call(self, method: str, path: str, **kwargs):
        import httpx

        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.TransportError:
            self.progress["status"] = "unreachable"
            return None
        self.progress["status"] = str(response.status_code)
        return response

    def _json(self, method: str, path: str, *, expect: int = 200, **kwargs):
        response = self._call(method, path, **kwargs)
        if response is None or response.status_code != expect:
            return None
        return response.json()

    def health(self) -> bool:
        return (self._json("GET", "/health") or {}).get("status") == "ok"

    def view(self, operation: str) -> dict | None:
        return self._json("GET", f"/api/operator/operations/{operation}")

    def releases(self) -> dict | None:
        return self._json("GET", "/api/releases", params={"channel": "all"}, timeout=120)

    def offered(self, version: str, digest: str) -> dict | None:
        listing = self.releases() or {}
        rows = [
            row
            for row in listing.get("releases") or ()
            if same_version(row.get("version", ""), version)
            and row.get("manifest_digest") == digest
        ]
        return rows[0] if len(rows) == 1 else None

    def source(self) -> dict | None:
        return (self.releases() or {}).get("source")

    def settings(self) -> dict | None:
        return self._json("GET", "/api/operator/settings")

    def handover(self, operation: str) -> dict | None:
        return self._json("GET", f"/api/installer/handover/{operation}")

    def pairing(self, operation: str) -> str:
        value = self._json("POST", f"/api/operator/setup/{operation}/pairing", json={})
        require(value and value.get("code"), "The installer issued no setup code")
        return value["code"]

    def admit(self, body: dict, key: str, *, tries: int = 20, delay: float = 6.0) -> str:
        """Admit once; a busy installer (503) is asked again with the same idempotency key."""
        for _ in range(tries):
            response = self._call(
                "POST",
                "/api/operator/operations",
                json=body,
                headers={"Idempotency-Key": key},
                timeout=300,
            )
            if response is not None and response.status_code == 202:
                return response.json()["id"]
            require(
                response is None or response.status_code == 503,
                "The installer refused the admission",
            )
            self.sleep(delay)
        raise Refusal("The installer did not admit the operation")

    def action(self, operation: str, name: str, *, confirm: bool = False) -> None:
        body = {"confirm": True} if confirm else {}
        # An installer offers the actions as soon as the executor released the operation, and
        # answers 409 until that executor's container is gone; the action is sent again then.
        for _ in range(10):
            response = self._call(
                "POST",
                f"/api/operator/operations/{operation}/actions/{name}",
                json=body,
                timeout=120,
            )
            if response is not None and response.status_code == 202:
                return
            require(
                response is None or response.status_code == 409,
                "The installer refused an operator action",
            )
            self.sleep(6)
        raise Refusal("The installer did not accept an operator action")


def nested(*args: str, timeout: int = 600, check: bool = True) -> subprocess.CompletedProcess:
    """A Docker command on the disposable host's own daemon; its output is never printed."""
    result = subprocess.run(
        ["docker", "--host=unix:///var/run/docker.sock", *args],
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if check and result.returncode:
        raise RuntimeError(f"A Docker command in the disposable host failed ({args[0]})")
    return result


def serve_catalog(files: CatalogFiles, port: int, cert: Path, key: Path):
    """Serve the catalog over HTTPS from the disposable host's own network namespace."""
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60

        def setup(self) -> None:
            self.request.settimeout(30)
            self.request.do_handshake()
            super().setup()

        def _send(self, body: bool) -> None:
            path = urlsplit(self.path).path
            content = files.get(path)
            if content is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            json_document = path.startswith(CATALOG_PATH)
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "application/json" if json_document else "application/octet-stream",
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            if body:
                self.wfile.write(content)

        def do_GET(self) -> None:
            self._send(True)

        def do_HEAD(self) -> None:
            self._send(False)

        def log_message(self, *_args) -> None:
            return

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self):
            connection, address = self.socket.accept()
            return context.wrap_socket(
                connection,
                server_side=True,
                do_handshake_on_connect=False,
            ), address

        def handle_error(self, *_args) -> None:
            return

    server = Server(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@dataclass
class HostState:
    release: bytes
    manager: str
    pointer: str
    executor: str


class Disposable:
    """The controller inside the disposable host. All Docker calls go to its own daemon."""

    def __init__(self, pipeline_id: str, progress: dict) -> None:
        import socket

        from services.installation_manager.domain.release_manifest import strict_json

        self.pipeline_id = pipeline_id
        self.progress = progress
        self.address = socket.gethostbyname(socket.gethostname())
        self.origin = f"https://{self.address}"
        self.registry = f"{self.address}:{REGISTRY_PORT}"
        self.control = DATA / CONTROL
        read = (INPUTS / "{}").as_posix().format
        self.candidate = verify_release(
            Path(read("manifest.json")).read_bytes(),
            strict_json(Path(read("trust.json")).read_bytes()),
            {name: Path(read(name)).read_bytes() for name in ("compose.yaml", "bootstrap.py")},
        )
        self.catalog_config = strict_json(Path(read("source-catalog.json")).read_bytes())
        self.source = verify_release(
            Path(read("source-manifest.json")).read_bytes(),
            self.catalog_config["trust"],
            {"bootstrap.py": Path(read("source-bootstrap.py")).read_bytes()},
        )
        self.expected = derive_expectations(self.source, self.candidate)
        self.auth = INPUTS / "registry-config.json"
        self.signer, self.test_trust = generate_signer(datetime.now(UTC))
        self.email = f"ci-{pipeline_id}@example.org"
        self.password = uuid4().hex + "aA9!"
        self.api = None
        self.config: dict = {}
        self.files = CatalogFiles()
        self.project_id = None
        self.application_version = None
        self.has_kernel = False

    # Observation of the host files and containers, as an operator on the host sees them.

    def host(self) -> dict:
        return json.loads((self.control / "host.json").read_bytes())

    def committed(self) -> dict:
        return json.loads((self.control / "current-release.json").read_bytes())

    def pointer(self) -> str:
        return (self.control / "current-manager").read_text("ascii").strip()

    def switch_record(self) -> dict | None:
        path = self.control / SWITCH / "switch.json"
        return json.loads(path.read_bytes()) if path.exists() else None

    def running_manager(self) -> str:
        ids = nested(
            "ps",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            "--filter",
            "label=com.docker.compose.service=installation_manager",
        ).stdout.split()
        require(len(ids) == 1, "Exactly one installation manager must run")
        return (
            nested("inspect", "--format", "{{.Config.Image}}", ids[0].decode())
            .stdout.decode()
            .strip()
        )

    def executor_running(self) -> bool:
        result = nested(
            "container",
            "inspect",
            "--format",
            "{{.State.Running}}",
            f"dvt-bootstrap-executor-{self.config['instance']}",
            check=False,
        )
        return result.returncode == 0 and result.stdout.strip() == b"true"

    def state(self) -> HostState:
        return HostState(
            (self.control / "current-release.json").read_bytes(),
            self.running_manager(),
            self.pointer(),
            self.host()["executor"],
        )

    def wait(self, operation: str, wanted: set[str], timeout: int) -> dict:
        return wait_stage(
            lambda: self.api.view(operation),
            wanted,
            timeout=timeout,
            executor_running=self.executor_running,
            progress=self.progress,
        )

    def wait_actions(self, operation: str) -> list[str]:
        # The view offers no action while an executor still holds its claim.
        view = eventually(
            lambda: (view := self.api.view(operation)) and view.get("actions") and view,
            300,
            "No operator action was offered",
        )
        note(self.progress, view)
        return view["actions"]

    # Phase 1: the published source release, installed with its own launcher and installer.

    def install_source(self) -> None:
        import runpy
        from types import SimpleNamespace

        self.progress["phase"] = "source_bootstrap"
        manager = self.source.installer
        root = Path("/root/.docker")
        root.mkdir(mode=0o700, exist_ok=True)
        if self.auth.exists():
            private_write(root / "config.json", self.auth.read_bytes())
        nested("pull", "--platform", PLATFORM, manager, timeout=900)
        self.has_kernel = self.probe_kernel(manager)
        launcher = CASE / "source"
        launcher.mkdir(mode=0o700)
        root_dir = nested("info", "--format", "{{.DockerRootDir}}").stdout.decode().strip()
        pin = f"{version_tag(self.source.release.version)} {self.source.pin.manifest_digest}"
        for name, content in (
            ("bootstrap.py", self.source.files["bootstrap.py"]),
            ("host-launch.sh", (INPUTS / "host-launch.sh").read_bytes()),
            (
                "launch-host.conf",
                f"{PROJECT}\n{manager}\n{root_dir}\n\n{MANAGER_PORT}\n{pin}\n".encode(),
            ),
            ("catalog.json", json.dumps(self.catalog_config).encode()),
        ):
            private_write(launcher / name, content)
        # The daemon container is the installation host; the bootstrap reads its OS release.
        Path("/run/dvt-host-os").write_bytes(Path("/etc/os-release").read_bytes())
        bootstrap = runpy.run_path(str(launcher / "bootstrap.py"), run_name="packaged_bootstrap")
        bootstrap["bootstrap_with_lock"](
            SimpleNamespace(
                dir=str(DATA),
                project=PROJECT,
                port=MANAGER_PORT,
                public_url=f"http://{self.address}:{APP_PORT}",
                manager=manager,
                candidate=None,
                executor=None,
                cert=None,
                key=None,
                ca=None,
                containerd_root=None,
                temporary=None,
                backup=None,
                non_interactive=True,
                release_catalog_config=str(launcher / "catalog.json"),
                release_catalog_ca=None,
                new_pairing_token=False,
                local_images=True,
                quiet=True,
                managed=True,
                contained=True,
            )
        )
        self.config = self.host()
        require(self.config.get("manager_http") is True, "The source manager is not on HTTP")
        registry = self.control / "docker"
        registry.mkdir(mode=0o700, exist_ok=True)
        if self.auth.exists():
            private_write(registry / "config.json", self.auth.read_bytes())
        import httpx

        token = (self.control / "machine-token").read_text("ascii").strip()
        self.api = ManagerApi(
            httpx.Client(
                base_url=f"http://{self.address}:{MANAGER_PORT}",
                trust_env=False,
                timeout=30,
                headers={"Authorization": f"Bearer {token}"},
            ),
            self.progress,
        )
        eventually(self.api.health, 300, "The source installer did not start")

        self.progress["phase"] = "source_install"
        row = eventually(
            lambda: self.api.offered(self.source.release.version, self.source.pin.manifest_digest),
            300,
            "The source installer does not offer the published source release",
        )
        operation = self.api.admit(
            {
                "kind": "install",
                "version": row["version"],
                "manifest_digest": row["manifest_digest"],
                "confirm_rc": row["channel"] == "rc",
                "task_workers_count": 1,
                "app_port": APP_PORT,
                "ai_mcp_enabled": False,
            },
            f"update-e2e-{self.pipeline_id}-install",
        )
        # A first installation passes through prepared without waiting for an action.
        self.wait(operation, {"succeeded"}, INSTALL_SECONDS)
        marker = self.committed()
        require(
            marker["manifest_digest"] == self.source.pin.manifest_digest
            and marker["operation"] == operation
            and same_version(marker["version"], self.source.release.version),
            "The installed release differs from the published source",
        )
        self.setup(operation)

    def setup(self, operation: str) -> None:
        self.progress["phase"] = "source_setup"
        settings = eventually(self.api.settings, 120, "The installer settings are unavailable")
        require(settings.get("setup_operation_id") == operation, "The installer expects no setup")
        code = self.api.pairing(operation)
        with self.product() as product:
            eventually(
                lambda: product.get("/api/health").json() == {"status": "ok"},
                600,
                "The source application did not become healthy",
            )
            response = product.post(
                "/api/setup/pairing",
                json={"operation_id": operation, "code": code},
            )
            response.raise_for_status()
            install_test.finish_setup(product, response.json(), self.email, self.password)

            def acknowledged() -> bool:
                # The application repeats a lost acknowledgement when its status is read.
                product.get("/api/setup/status")
                current = self.api.settings() or {}
                return current.get("installed") is True and current.get("setup_required") is False

            eventually(acknowledged, 180, "The installer did not record the completed setup")
            self.progress["phase"] = "source_marker"
            self.sign_in(product)
            version = product.get("/api/system/version")
            version.raise_for_status()
            self.application_version = version.json()["version"]
            created = product.post(
                "/api/projects",
                json={"name": f"update-e2e-marker-{self.pipeline_id}"},
            )
            created.raise_for_status()
            self.project_id = created.json()["id"]
            require(self.project_id, "The marker project was not created")

    def product(self):
        import httpx

        origin = self.config["public_url"]
        return httpx.Client(
            base_url=origin,
            trust_env=False,
            timeout=30,
            headers={"Origin": origin, "X-DVT-CSRF": "1"},
        )

    def sign_in(self, product) -> None:
        response = product.post(
            "/api/auth/sign-in",
            json={
                "auth_provider": "email",
                "email": self.email,
                "password": self.password,
            },
        )
        response.raise_for_status()
        require(response.json().get("success") is True, "The first administrator cannot sign in")

    def probe_kernel(self, image: str) -> bool:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "--host=unix:///var/run/docker.sock",
                    "run",
                    "--rm",
                    "--name",
                    PROBE_NAME,
                    "--pull=never",
                    "--network",
                    "none",
                    image,
                    "installer-info",
                ],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            nested("rm", "--force", PROBE_NAME, check=False)
            return kernel_probe(None, "")
        return kernel_probe(result.returncode, result.stdout.decode("utf-8", "replace"))

    # Offer the candidate from inside the disposable host.

    def offer_candidate(self) -> None:
        import httpx

        from services.installation_manager.infrastructure.staging_downloads import https_origin

        self.progress["phase"] = "catalog"
        platform = self.candidate.release.platforms[PLATFORM]
        urls = [platform.compose.url, platform.bootstrap.url]
        hosts = sorted(
            {
                urlsplit(url).hostname
                for url in urls
                if not re.fullmatch(r"[0-9.]+", urlsplit(url).hostname)
            }
        )
        ca, cert, key = tls_material(self.address, hosts, datetime.now(UTC))
        TLS.mkdir(mode=0o700)
        private_write(TLS / "ca.pem", ca, 0o644)
        private_write(TLS / "server.pem", cert, 0o644)
        private_write(TLS / "server.key", key)
        certs = Path("/etc/docker/certs.d") / self.registry
        certs.mkdir(mode=0o755, parents=True, exist_ok=True)
        private_write(certs / "ca.crt", ca, 0o644)
        published = utc_text(datetime.now(UTC))
        self.files.add(
            self.candidate.content,
            self.origin,
            {
                url: self.candidate.files[name]
                for url, name in zip(urls, ("compose.yaml", "bootstrap.py"), strict=True)
            },
            published,
        )
        for port in sorted({443, *(urlsplit(url).port or 443 for url in urls)}):
            serve_catalog(self.files, port, TLS / "server.pem", TLS / "server.key")
        if hosts:
            # The executor runs in this namespace and resolves the asset hosts here.
            with Path("/etc/hosts").open("a", encoding="ascii") as stream:
                stream.writelines(f"{self.address} {host}\n" for host in hosts)
        with httpx.Client(verify=str(TLS / "ca.pem"), trust_env=False, timeout=10) as client:
            eventually(
                lambda: client.get(self.origin + CATALOG_PATH).status_code == 200,
                60,
                "The test catalog did not start",
            )
        eventually(self.api.health, 120, "No installer answers before the repoint")
        repoint(
            DATA,
            origin=self.origin,
            ca=ca,
            trust=[self.candidate.trust, self.test_trust],
            registry_hosts=[
                *{image.partition("/")[0] for image in self.candidate.images.values()},
                self.registry,
            ],
            asset_origins=[self.origin, *(https_origin(url) for url in urls)],
        )

    # Phases 2 and 3: an update with a cancel at prepared, then a full update.

    def update(self, target: Signed, *, handover: bool, label: str) -> None:
        before = self.state()
        version, digest = target.release.version, target.pin.manifest_digest
        for attempt in ("cancel", "apply"):
            self.progress["phase"] = f"{label}_{attempt}_admission"
            row = eventually(
                lambda: self.api.offered(version, digest),
                300,
                "The installer does not offer the release",
            )
            operation = self.api.admit(
                {
                    "kind": "update",
                    "version": row["version"],
                    "manifest_digest": row["manifest_digest"],
                    "confirm_rc": row["channel"] == "rc",
                },
                f"update-e2e-{self.pipeline_id}-{label}-{attempt}",
            )
            self.progress["phase"] = f"{label}_{attempt}_prepare"
            self.wait(operation, {"prepared"}, PREPARE_SECONDS)
            actions = self.wait_actions(operation)
            require(
                {"apply", "cancel_preparation"} <= set(actions),
                "Apply and cancel are not offered at prepared",
            )
            self.check_prepared(operation, target, before, handover)
            if attempt == "cancel":
                self.api.action(operation, "cancel_preparation")
                self.progress["phase"] = f"{label}_cancel"
                self.wait(operation, {"cancelled"}, CANCEL_SECONDS)
                self.check_returned(operation, before, handover)
            else:
                self.api.action(operation, "apply", confirm=True)
                self.progress["phase"] = f"{label}_apply"
                self.wait(operation, {"succeeded"}, APPLY_SECONDS)
                self.check_applied(operation, target, handover)

    def check_prepared(
        self, operation: str, target: Signed, before: HostState, handover: bool
    ) -> None:
        self.progress["phase"] = "prepared_checks"
        record = self.switch_record()
        require(bool(record) == handover, "The installer hand-over differs from the expectation")
        if handover:
            require(
                record["state"] == "switched"
                and record["operation"] == operation
                and record["from"]["image"] == before.manager
                and record["to"]["image"] == target.installer
                and same_version(record["to"]["version"], target.release.version),
                "The switch record does not describe this hand-over",
            )
        expected = target.installer if handover else before.manager
        eventually(
            lambda: self.running_manager() == expected,
            180,
            "The expected installer does not run at prepared",
        )
        if handover:
            require(
                self.pointer() == target.installer and self.host()["executor"] == target.installer,
                "The installer pointers do not name the target installer",
            )
            answer = self.api.handover(operation) or {}
            require(
                answer.get("stage") == "prepared"
                and answer.get("operation") == operation
                and answer.get("instance") == self.config["instance"]
                and same_version(answer.get("version", ""), target.release.version),
                "The target installer does not report the handed-over operation",
            )
        require(
            (self.control / "current-release.json").read_bytes() == before.release,
            "The committed release changed before apply",
        )

    def switch_closed(self) -> bool:
        return not (self.control / SWITCH).exists()

    def check_returned(self, operation: str, before: HostState, handover: bool) -> None:
        self.progress["phase"] = "cancel_checks"
        eventually(self.switch_closed, 180, "The installer switch was not closed")
        if handover:
            history = self.control / HISTORY / operation
            record = json.loads((history / "switch.json").read_bytes())
            require(
                record["state"] == "returned"
                and (record.get("outcome") or {}).get("result") == "cancelled",
                "The archived switch record does not show a cancelled return",
            )
            require(
                (history / "journal.sqlite3").stat().st_size > 0,
                "The target installer's journal was not kept",
            )
        eventually(
            lambda: self.running_manager() == before.manager,
            300,
            "The previous installer does not run again after the cancel",
        )
        eventually(self.api.health, 300, "The previous installer does not answer after the cancel")
        require(
            self.pointer() == before.pointer and self.host()["executor"] == before.executor,
            "The installer pointers were not restored",
        )
        require(
            (self.control / "current-release.json").read_bytes() == before.release,
            "The committed release changed after the cancel",
        )
        answer = self.api.handover(operation) if handover else None
        if handover and (answer is not None or before.manager == self.candidate.installer):
            # Installers since the kernel report the returned operation; the candidate must.
            require(
                (answer or {}).get("stage") == "cancelled"
                and answer.get("operation") == operation
                and answer.get("instance") == self.config["instance"],
                "The previous installer does not report the cancelled operation",
            )
        view = self.api.view(operation) or {}
        require(view.get("stage") == "cancelled", "The operation is not cancelled")
        self.check_application(self.application_version)

    def check_applied(self, operation: str, target: Signed, handover: bool) -> None:
        self.progress["phase"] = "applied_checks"
        eventually(self.switch_closed, 180, "The installer switch was not closed")
        if handover:
            record = json.loads((self.control / HISTORY / operation / "switch.json").read_bytes())
            require(record["state"] == "switched", "The archived switch record is not switched")
        marker = self.committed()
        platform = target.images
        require(
            marker["manifest_digest"] == target.pin.manifest_digest
            and marker["release_id"] == target.release.release_id
            and same_version(marker["version"], target.release.version)
            and marker["revision"] == target.revision
            and marker["operation"] == operation
            and marker["instance"] == self.config["instance"],
            "The committed release disagrees with the signed target",
        )
        images = marker["images"]
        require(
            {"gateway", "installation_manager"} <= images.keys() <= platform.keys()
            and all(platform[role] == reference for role, reference in images.items()),
            "The committed release runs images outside the signed target",
        )
        eventually(
            lambda: self.running_manager() == target.installer,
            300,
            "The target installer is not the manager after the update",
        )
        eventually(self.api.health, 300, "The target installer does not answer")
        require(self.pointer() == target.installer, "The manager pointer does not name the target")
        if handover:
            require(
                self.host()["executor"] == target.installer,
                "The executor pointer does not name the target",
            )
        settings = eventually(self.api.settings, 120, "The installer settings are unavailable")
        if "host_files" in settings:
            # An installer that keeps the host launcher files must take them over.
            eventually(
                lambda: (
                    ((self.api.settings() or {}).get("host_files") or {}).get("state") == "current"
                ),
                600,
                "The installer did not take over the host launcher files",
            )
        eventually(
            lambda: (
                (source := self.api.source())
                and same_version(source["version"], target.release.version)
                and source["revision"] == target.revision
            ),
            300,
            "The installer does not observe the target release and schema",
        )

    def check_application(self, version: str) -> None:
        def ready() -> bool:
            with self.product() as product:
                if product.get("/api/health").json() != {"status": "ok"}:
                    return False
                self.sign_in(product)
                reported = product.get("/api/system/version").json()["version"]
                project = product.get(f"/api/projects/{self.project_id}")
                return (
                    same_version(reported, version)
                    and project.status_code == 200
                    and project.json().get("id") == self.project_id
                )

        eventually(
            ready, 300, "The application, its version or the marker project is not as expected"
        )

    # Phase 3: a generated next release with another installer image.

    def publish_next_installer(self) -> str:
        import tomllib

        import httpx

        from services.installation_manager.kernel import parse_installer_info

        self.progress["phase"] = "next_image"
        version = self.expected.next_version
        candidate = self.candidate.installer
        work = CASE / "next"
        work.mkdir(mode=0o755)
        container = nested("create", "--platform", PLATFORM, candidate).stdout.decode().strip()
        try:
            nested("cp", f"{container}:/app/pyproject.toml", str(work / "pyproject.original"))
            original = (work / "pyproject.original").read_text("utf-8")
            require(
                same_version(
                    tomllib.loads(original)["project"]["version"], self.candidate.release.version
                ),
                "The candidate installer image reports another version",
            )
            private_write(
                work / "pyproject.toml", set_project_version(original, version).encode(), 0o644
            )
            nested("cp", str(work / "pyproject.toml"), f"{container}:/app/pyproject.toml")
            tag = f"{self.registry}/dvt/installation_manager:update-e2e"
            nested("commit", container, tag)
        finally:
            nested("rm", "--force", container, check=False)
        nested(
            "run",
            "--detach",
            "--name",
            REGISTRY_NAME,
            "--network",
            "host",
            "--env",
            f"REGISTRY_HTTP_ADDR={self.registry}",
            "--env",
            "REGISTRY_HTTP_TLS_CERTIFICATE=/certs/server.pem",
            "--env",
            "REGISTRY_HTTP_TLS_KEY=/certs/server.key",
            "--mount",
            f"type=bind,source={TLS},target=/certs,readonly",
            REGISTRY_IMAGE,
            timeout=900,
        )
        with httpx.Client(verify=str(TLS / "ca.pem"), trust_env=False, timeout=10) as client:
            eventually(
                lambda: client.get(f"https://{self.registry}/v2/").status_code == 200,
                120,
                "The test registry did not start",
            )
        nested("push", "--quiet", tag, timeout=900)
        digests = json.loads(
            nested("image", "inspect", "--format", "{{json .RepoDigests}}", tag).stdout
        )
        prefix = f"{self.registry}/dvt/installation_manager@"
        references = [item for item in digests if item.startswith(prefix)]
        require(len(references) == 1, "The registry did not confirm the generated installer")
        (reference,) = references
        require(reference != candidate, "The generated installer has the candidate's digest")
        info = parse_installer_info(
            nested(
                "run",
                "--rm",
                "--pull=never",
                "--network",
                "none",
                reference,
                "installer-info",
                timeout=120,
            ).stdout.decode("utf-8")
        )
        require(
            same_version(info.version, version), "The generated installer reports another version"
        )
        return reference

    def offer_next(self) -> Signed:
        installer = self.publish_next_installer()
        self.progress["phase"] = "next_release"
        content, assets = next_release(
            self.candidate,
            version=self.expected.next_version,
            installer=installer,
            origin=self.origin,
            signer=self.signer,
            now=datetime.now(UTC),
        )
        by_name = {urlsplit(url).path.rsplit("/", 1)[1]: data for url, data in assets.items()}
        generated = verify_release(content, self.test_trust, by_name)
        require(generated.installer == installer, "The generated release names another installer")
        self.files.add(content, self.origin, assets, utc_text(datetime.now(UTC)))
        return generated

    def run(self) -> dict:
        self.install_source()
        self.offer_candidate()
        handover = expect_handover(
            self.has_kernel,
            self.expected.source_installer,
            self.expected.candidate_installer,
        )
        self.update(self.candidate, handover=handover, label="candidate")
        self.application_version = self.expected.application_version(self.application_version)
        self.progress["phase"] = "candidate_application"
        self.check_application(self.application_version)
        generated = self.offer_next()
        self.update(generated, handover=True, label="next")
        self.progress["phase"] = "next_application"
        self.check_application(self.application_version)
        return install_test.receipt(
            self.candidate.content,
            self.candidate.release.version,
            self.pipeline_id,
        )


def safe(value: object) -> str:
    text = str(value).lower()
    return text if re.fullmatch(r"[a-z0-9_.,:@/-]{1,160}", text) else "unreadable"


def diagnose(progress: dict, error: Exception) -> None:
    """Fixed-format lines with codes, states and image names only; never secrets or bodies."""

    def emit(**fields) -> None:
        line = " ".join(f"{key}={safe(value)}" for key, value in fields.items())
        print(f"DVT_UPDATE_FAILURE {line}", file=sys.stderr)

    check = re.sub(r"[^a-z0-9]+", "_", str(error).lower()).strip("_")[:120]
    emit(
        phase=progress.get("phase"),
        error=type(error).__name__,
        check=check if isinstance(error, Refusal) else "none",
        status=progress.get("status"),
    )
    emit(
        stage=progress.get("stage"),
        failure=progress.get("failure"),
        actions=progress.get("actions"),
    )
    try:
        path = DATA / CONTROL / SWITCH / "switch.json"
        record = json.loads(path.read_bytes()) if path.exists() else {"state": "none"}
        emit(switch=record.get("state"))
        ids = nested("container", "ls", "--all", "--quiet", timeout=30).stdout.split()
        rows = (
            json.loads(nested("container", "inspect", *map(bytes.decode, ids), timeout=30).stdout)
            if ids
            else []
        )
        for row in rows:
            labels = row["Config"]["Labels"] or {}
            emit(
                service=labels.get("com.docker.compose.service") or row["Name"].strip("/"),
                state=row["State"]["Status"],
                health=row["State"].get("Health", {}).get("Status", "none"),
                image=row["Config"]["Image"].rsplit("/", 1)[-1][:60],
            )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        emit(diagnostics="unavailable")


def controller(pipeline_id: str, progress: dict) -> None:
    os.umask(0o077)
    result = Disposable(pipeline_id, progress).run()
    (CASE / "result.json").write_text(json.dumps(result), encoding="utf-8")


def runner_docker(*args: str, timeout: int = 600, stdin: bytes | None = None) -> bytes:
    """Run Docker on the runner, only for this test's uniquely named resources."""
    environment = os.environ.copy()
    environment.pop("DOCKER_CONTEXT", None)
    result = subprocess.run(
        ["docker", *args],
        input=stdin,
        capture_output=True,
        timeout=timeout,
        env=environment,
        check=False,
    )
    if result.returncode:
        for line in FAILURE_LINE.findall(result.stderr):
            print(line.decode("ascii"), file=sys.stderr)
        raise RuntimeError(f"Isolated Docker command failed ({args[0]})")
    return result.stdout


def managed_shim() -> bytes:
    """The POSIX shim that the public launcher persists beside the bootstrap."""
    launcher = (Path(__file__).resolve().parents[2] / "install.sh").read_text("utf-8")
    _, found, rest = launcher.partition("runtime=$(cat <<'ROOT_SH'\n")
    shim, end, _ = rest.partition("\nROOT_SH\n)")
    require(found and end and shim.strip(), "Missing managed host launcher")
    return shim.encode("utf-8")


def prepare(args, fetch=https_fetch) -> tuple[Signed, Signed, Expectations]:
    """Every input check that needs no Docker: candidate, published source and their pairing."""
    candidate = verified_candidate(args.manifest, args.assets_dir, args.trust)
    origin, trust = source_policy(args.source_origin, args.source_trust)
    source = fetch_source(origin, trust, args.source_version, fetch)
    return candidate, source, derive_expectations(source, candidate)


def run_outer(args, fetch=https_fetch) -> None:
    candidate, source, _expected = prepare(args, fetch)
    origin, _trust = source_policy(args.source_origin, args.source_trust)
    expected = install_test.receipt(candidate.content, candidate.release.version, args.pipeline_id)
    require(not args.output.exists(), "Receipt output already exists")
    require(DIGEST_IMAGE.fullmatch(args.dind_image), "Pin the DinD infrastructure image")
    require(DIGEST_IMAGE.fullmatch(REGISTRY_IMAGE), "Pin the registry infrastructure image")
    manager = candidate.installer
    name = "dvt-update-e2e-" + uuid4().hex
    image = name + ":daemon"
    volume = name + "-case"
    started = False
    volume_created = False
    try:
        with tempfile.TemporaryDirectory(prefix="dvt-update-e2e-") as temporary:
            context = Path(temporary)
            # Real host OS for the nested daemon is the candidate manager's Debian image.
            (context / "Dockerfile").write_text(
                f"FROM {args.dind_image} AS binaries\nFROM {manager}\n"
                "COPY --from=binaries /usr/local/bin/ /usr/local/bin/\n"
                "RUN apt-get update && apt-get install -y --no-install-recommends iptables "
                "&& rm -rf /var/lib/apt/lists/*\n"
                'ENTRYPOINT ["dind", "dockerd"]\n',
                encoding="utf-8",
            )
            runner_docker(
                "build",
                "--platform",
                PLATFORM,
                "--tag",
                image,
                str(context),
                timeout=900,
            )
            from scripts.release.launcher_gate import IMAGE_LAUNCHER, check_launcher, image_file

            check_launcher(
                candidate.files["bootstrap.py"],
                image_file(runner_docker, manager, IMAGE_LAUNCHER),
            )
            runner_docker("volume", "create", "--label", f"dvt.update-e2e={name}", volume)
            volume_created = True
            runner_docker(
                "run",
                "--detach",
                "--privileged",
                "--cgroupns=private",
                "--name",
                name,
                "--label",
                f"dvt.update-e2e={name}",
                "--env",
                "DOCKER_TLS_CERTDIR=",
                "--mount",
                f"type=volume,source={volume},target=/case",
                image,
                "--host=unix:///var/run/docker.sock",
                "--storage-driver=overlay2",
                "--data-root=/case/docker",
                "--feature=containerd-snapshotter=false",
                "--mtu=1400",
            )
            started = True
            inputs = context / "input"
            inputs.mkdir()
            files = {
                "manifest.json": candidate.content,
                "compose.yaml": candidate.files["compose.yaml"],
                "bootstrap.py": candidate.files["bootstrap.py"],
                "trust.json": json.dumps(candidate.trust).encode(),
                "source-manifest.json": source.content,
                "source-bootstrap.py": source.files["bootstrap.py"],
                "source-catalog.json": json.dumps(source_catalog(origin, source)).encode(),
                "host-launch.sh": managed_shim(),
                "test_update_candidate.py": Path(__file__).read_bytes(),
                "test_install_candidate.py": Path(install_test.__file__).read_bytes(),
            }
            if args.registry_config:
                config = json.loads(args.registry_config.read_bytes())
                require(
                    not config.get("credsStore") and not config.get("credHelpers"),
                    "Use an inline read-only registry auth config",
                )
                files["registry-config.json"] = json.dumps(config).encode()
            for filename, data in files.items():
                (inputs / filename).write_bytes(data)
            runner_docker("cp", str(inputs), f"{name}:/case/input")
            deadline = time.monotonic() + 60
            while True:
                probe = subprocess.run(
                    [
                        "docker",
                        "exec",
                        name,
                        "docker",
                        "--host=unix:///var/run/docker.sock",
                        "info",
                    ],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if probe.returncode == 0:
                    break
                require(time.monotonic() < deadline, "Disposable daemon did not become ready")
                time.sleep(1)
            runner_docker(
                "exec",
                name,
                "python",
                "/case/input/test_update_candidate.py",
                "--controller",
                "--pipeline-id",
                args.pipeline_id,
                timeout=args.timeout,
            )
            runner_docker("cp", f"{name}:/case/result.json", str(context / "result.json"))
            result = json.loads((context / "result.json").read_bytes())
            require(result == expected, "Test result does not bind the exact manifest")
        # Cleanup succeeds before a receipt becomes visible to the publisher.
        runner_docker("rm", "--force", "--volumes", name)
        started = False
        runner_docker("volume", "rm", volume)
        volume_created = False
        runner_docker("image", "rm", image)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("xb") as output:
            output.write(json.dumps(expected, sort_keys=True).encode())
    finally:
        if started:
            runner_docker("rm", "--force", "--volumes", name)
        if volume_created:
            runner_docker("volume", "rm", volume)
        # This image tag is unique to the current test. Cleanup never enumerates runner objects.
        subprocess.run(
            ["docker", "image", "rm", image],
            capture_output=True,
            timeout=30,
            check=False,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--assets-dir", type=Path)
    parser.add_argument("--trust", type=Path)
    parser.add_argument("--source-version")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pipeline-id", required=True)
    parser.add_argument(
        "--registry-config",
        type=Path,
        help="Existing read-only inline Docker auth JSON",
    )
    parser.add_argument("--dind-image", default=DEFAULT_DIND)
    parser.add_argument("--timeout", type=int, default=TIMEOUT)
    parser.add_argument(
        "--source-origin", help="HTTPS origin of the catalog that publishes the source"
    )
    parser.add_argument("--source-trust", type=Path, help="Trust roots of that catalog")
    parser.add_argument("--controller", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.controller:
        progress = {"phase": "inputs"}
        try:
            controller(args.pipeline_id, progress)
        except Exception as error:  # Bodies and messages may contain secrets; print codes only.
            diagnose(progress, error)
            return 1
        return 0
    try:
        require(
            all((args.manifest, args.assets_dir, args.trust, args.output, args.source_version)),
            "Missing input paths or source version",
        )
        require(VERSION.fullmatch(args.source_version), "Use --source-version X.Y.Z")
        require(re.fullmatch(r"[1-9][0-9]*", args.pipeline_id), "Invalid pipeline ID")
        require(
            MIN_TIMEOUT <= args.timeout <= MAX_TIMEOUT,
            f"Timeout outside {MIN_TIMEOUT}-{MAX_TIMEOUT} seconds",
        )
        run_outer(args)
    except Refusal as error:
        print(f"Candidate update E2E failed: {error}; no receipt issued", file=sys.stderr)
        return 1
    except Exception as error:  # HTTP errors may contain secrets; emit only the error type.
        print(
            f"Candidate update E2E failed ({type(error).__name__}); no receipt issued",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
