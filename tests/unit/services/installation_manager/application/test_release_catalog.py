from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from tests.data.installation_manager.verified_staging.fixtures import (
    ORIGIN,
    ROOT,
    SOURCE_IMAGE,
    TARGET_IMAGE,
    make_compose,
    make_manifest,
    sign_manifest,
)

from services.installation_manager import catalog_api
from services.installation_manager.application.release_catalog import (
    CATALOG_PATH,
    CatalogHost,
    ReleaseCatalog,
    SourceFacts,
    version_tag,
)
from services.installation_manager.domain.operation_state import FailureReason
from services.installation_manager.domain.release_manifest import (
    InstallerTooOld,
    StagingError,
    canonical_json,
    digest_of,
)
from services.installation_manager.host_bootstrap import CONTROL, atomic_write
from services.installation_manager.infrastructure.catalog_files import read_selected_manifest
from services.installation_manager.infrastructure.release_verification import TrustPolicy

HOST = CatalogHost("linux/amd64", "debian", "13")
LIST = ORIGIN + CATALOG_PATH


def offer(manifest, *, corrupt=False):
    pin, content = sign_manifest(manifest)
    if corrupt:
        envelope = json.loads(content)
        envelope["manifest_signature"] = "00" * 64
        content = canonical_json(envelope)
        pin = type(pin)(pin.release_id, digest_of(content))
    version = version_tag(manifest["version"])
    url = f"{LIST}/{version}/manifest/{pin.manifest_digest}"
    schema = manifest["schema"]
    return {
        "format_version": 1,
        "version": version,
        "channel": manifest["channel"],
        "release_id": pin.release_id,
        "published_at": "2026-11-16T08:00:00Z",
        "platforms": list(manifest["platforms"]),
        "distributions": manifest["environment"]["distributions"],
        "initial_install": schema["initial_install"],
        "target_revision": schema["target_revision"],
        "from_releases": [
            {"version": row["version"], "revision": row["revision"]}
            for row in schema["from_releases"]
        ],
        "manifest_digest": pin.manifest_digest,
        "manifest_url": url,
    }, content


class Network:
    def __init__(self, *offers):
        self.online = True
        self.requests = []
        self.files = {row["manifest_url"]: raw for row, raw in offers}
        self.publish(*(row for row, _ in offers))

    def publish(self, *rows):
        self.files[LIST] = canonical_json({"format_version": 1, "releases": rows})

    def get(self, url, _limit):
        self.requests.append(url)
        if not self.online:
            raise OSError("Distributor is offline")
        return self.files[url]


@pytest.fixture
def release(tmp_path):
    manifest = make_manifest(make_compose(TARGET_IMAGE, infrastructure=SOURCE_IMAGE))
    (tmp_path / CONTROL).mkdir(mode=0o700)
    return manifest


def client(path, network, *, trust=True, host=HOST, installer=None):
    verifier = TrustPolicy({"beta-root": ROOT.public_key().public_bytes_raw()})
    return ReleaseCatalog(
        data=path, origin=ORIGIN, host=host, download=network.get,
        verify=verifier.verify_signed if trust else None, installer=installer,
    )


def test_cache_preserves_catalog_date_and_the_same_verified_pin_when_distribution_is_down(
    tmp_path, release,
):
    row, raw = offer(release)
    network = Network((row, raw))
    catalog = client(tmp_path, network)
    snapshot = catalog.refresh()
    (entry,) = snapshot.releases
    source = SourceFacts("1.23.0", "0068")
    assert catalog.paths(snapshot, source)[entry.version] == (entry,)
    assert catalog.paths(snapshot, SourceFacts("1.23.0", "9999")) == {}
    selection = catalog.select(entry, source)
    network.files[row["manifest_url"]] = b"changed target"
    network.online = False

    restarted = client(tmp_path, network)
    cached = restarted.refresh()
    assert cached.fetched_at == snapshot.fetched_at
    assert cached.error == FailureReason.DISTRIBUTOR_UNAVAILABLE.value
    assert restarted.select(cached.releases[0], source) == selection
    assert network.requests.count(row["manifest_url"]) == 1
    with pytest.raises(StagingError, match="No DVT release trust verifier"):
        client(tmp_path, network, trust=False).select(entry, source)


def test_recommend_intermediate_stable_from_actual_revision_and_keep_rc_opt_in(tmp_path, release):
    intermediate = offer(release)
    release.update(version="1.25.0", release_id="final")
    schema = release["schema"]
    schema.update(
        target_revision="0070",
        from_releases=[{
            "version": "1.24.0", "revision": "0069",
            "migration": "from_revision", "rollback": "restore_backup",
        }],
    )
    end = offer(release)
    release.update(version="1.25.0rc2", release_id="rc", channel="rc")
    candidate = offer(release)
    network = Network(end, candidate, intermediate)
    catalog = client(tmp_path, network)
    snapshot = catalog.refresh()
    source = SourceFacts("1.23.0", "0068")
    stable = catalog.paths(snapshot, source)
    assert [row.version for row in stable["1.25.0"]] == ["1.24.0", "1.25.0"]
    selection = catalog.select_route(snapshot, stable["1.25.0"][-1], source)
    assert (selection.pin, *selection.following) == tuple(row.pin for row in stable["1.25.0"])
    assert "1.25.0-rc2" not in stable
    assert "1.25.0-rc2" in catalog.paths(snapshot, source, allow_rc=True)
    with pytest.raises(StagingError, match="different compatible release"):
        catalog.select(stable["1.25.0"][-1], source)
    rc = catalog.paths(snapshot, source, allow_rc=True)["1.25.0-rc2"][-1]
    advanced = SourceFacts("1.24.0", "0069")
    with pytest.raises(StagingError, match="explicit consent"):
        catalog.select(rc, advanced)
    assert catalog.select(rc, advanced, allow_rc=True).pin.release_id == "rc"


@pytest.mark.parametrize("distribution,version", [("debian", "12"), ("", "")])
def test_catalog_selects_signed_release_outside_declared_distributions(
    tmp_path, release, distribution, version,
):
    row, raw = offer(release)
    host = CatalogHost("linux/amd64", distribution, version)
    catalog = client(tmp_path, Network((row, raw)), host=host)
    snapshot = catalog.refresh()
    paths = catalog.paths(snapshot, observed=None)

    selected = catalog.select(paths[row["version"]][-1], observed=None)

    assert selected.pin.manifest_digest == row["manifest_digest"]


def test_catalog_cannot_authorize_a_transition_or_substitute_untrusted_content(tmp_path, release):
    row, raw = offer(release)
    forged = dict(row, from_releases=[{"version": "1.22.0", "revision": "0060"}])
    network = Network((forged, raw))
    catalog = client(tmp_path, network)
    snapshot = catalog.refresh()
    source = SourceFacts("1.22.0", "0060")
    with pytest.raises(StagingError, match="different compatible release"):
        catalog.select(snapshot.releases[0], source)

    network.files[LIST] = canonical_json({"format_version": 1, "releases": {}})
    cached = catalog.refresh()
    assert cached.error == FailureReason.INVALID_PACKAGE.value
    assert cached.releases == snapshot.releases
    # A row without its immutable manifest URL is skipped on its own.
    network.publish(dict(row, manifest_url=row["manifest_url"].rsplit("/", 1)[0]))
    skipped = catalog.refresh()
    assert (skipped.error, skipped.releases) == (None, ())
    assert all(not url.endswith("/manifest") for url in network.requests)

    invalid, invalid_raw = offer(release, corrupt=True)
    network = Network((invalid, invalid_raw))
    catalog = client(tmp_path, network)
    with pytest.raises(StagingError, match="trust chain"):
        catalog.select(catalog.refresh().releases[0], SourceFacts("1.23.0", "0068"))


def test_observer_uses_running_gateway_and_database_before_exposing_source(tmp_path, monkeypatch):
    (tmp_path / CONTROL).mkdir(mode=0o700)
    config = {"data": str(tmp_path), "instance": "fixture", "project": "fixture"}
    store = SimpleNamespace(active=lambda: None)
    roles = {"installation_manager": [{}]}
    monkeypatch.setattr(catalog_api, "_containers", lambda _: roles)
    assert catalog_api.observe_source(config, store) is None
    roles |= {
        "gateway": [{"State": {"Running": True}, "Image": "gateway-image"}],
        "postgres": [{"State": {"Running": True}, "Id": "postgres"}],
    }
    with pytest.raises(ValueError, match="No supported source"):
        catalog_api.observe_source(config, store)

    atomic_write(tmp_path / CONTROL / "current-release.json", canonical_json({
        "format_version": 1,
        "instance": "fixture",
        "version": "1.23.0rc2",
        "revision": "0068",
        "database": "123:456",
        "images": {"gateway": SOURCE_IMAGE},
    }))
    (tmp_path / ".env").write_text("DVT_VERSION=1.99.0\n")
    image = {"RepoDigests": [SOURCE_IMAGE]}
    monkeypatch.setattr(
        catalog_api, "docker", lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps([image])),
    )
    results = {
        "SELECT version_num FROM alembic_version": "0068",
        catalog_api.DATABASE_ID: "123:456",
    }
    monkeypatch.setattr(
        catalog_api.ComposeMaintenanceHost, "sql", lambda container, query: results[query],
    )
    assert catalog_api.observe_source(config, store) == SourceFacts("1.23.0-rc2", "0068")
    results["SELECT version_num FROM alembic_version"] = "0099"
    with pytest.raises(ValueError, match="database differs"):
        catalog_api.observe_source(config, store)
    image["RepoDigests"] = [TARGET_IMAGE]
    with pytest.raises(ValueError, match="Gateway image differs"):
        catalog_api.observe_source(config, store)


def test_current_trust_override_revokes_cached_pin_and_explicit_ca_is_used(
    tmp_path, release, monkeypatch,
):
    row, raw = offer(release)
    network = Network((row, raw))
    config = {
        "data": str(tmp_path), "instance": "fixture",
        "release_catalog": {
            "origin": ORIGIN, "platform": HOST.platform, "distribution": HOST.distribution,
            "distribution_version": HOST.distribution_version,
            "trust": {"roots": {"beta-root": ROOT.public_key().public_bytes_raw().hex()},
                      "revoked_signers": []},
        },
    }
    ca = tmp_path / CONTROL / "release-catalog-ca.pem"
    atomic_write(ca, b"supplied CA bundle")
    observed_ca = []

    def get(downloader, url, limit, **kwargs):
        observed_ca.append(downloader.ca_file)
        return network.get(url, limit)

    monkeypatch.setattr(catalog_api.ReleaseDownloader, "get", get)
    catalog = catalog_api.configured_catalog(config)
    (entry,) = catalog.refresh().releases
    source = SourceFacts("1.23.0", "0068")
    catalog.select(entry, source)
    assert observed_ca == [ca, ca]

    target = tmp_path / CONTROL / "release-trust.json"
    signer = json.loads(raw)["signing_key"]["public_key"]
    document = {**config["release_catalog"]["trust"],
                "revoked_signers": [digest_of(bytes.fromhex(signer))]}
    atomic_write(target, canonical_json(document))
    network.online = False
    next_catalog = catalog_api.configured_catalog(config)
    assert next_catalog.refresh().releases == (entry,)
    with pytest.raises(StagingError, match="trust chain"):
        next_catalog.select(entry, source)
    assert network.requests.count(row["manifest_url"]) == 1
    atomic_write(target, b"null")
    with pytest.raises(ValueError, match="trust policy"):
        catalog_api.configured_catalog(config)


def release_offer(release, version, *, minimum="1.23.0", source=("1.23.0", "0068"), **changes):
    release = json.loads(json.dumps(release))
    revision = {"1.24.0": "0069", "1.25.0": "0070"}.get(version, "0071")
    release.update(version=version, release_id=f"dvt-{version}", **changes)
    release["compatibility"]["minimum_preparer_version"] = minimum
    release["schema"].update(target_revision=revision, from_releases=[{
        "version": source[0], "revision": source[1],
        "migration": "from_revision", "rollback": "restore_backup",
    }])
    return offer(release)


def test_catalog_rows_are_read_one_by_one(tmp_path, release):
    good, raw = release_offer(release, "1.24.0")
    future, future_raw = release_offer(release, "1.24.1")
    future = dict(future, future_key={"added": True}, platforms=["linux/riscv64", "linux/amd64"])
    future["from_releases"] = [dict(future["from_releases"][0], migration="from_revision")]
    broken, broken_raw = release_offer(release, "1.24.2")
    unreadable_source, unreadable_raw = release_offer(release, "1.24.3")
    unreadable_source["from_releases"] = [{"version": "1.23.0"}]
    first, first_raw = release_offer(release, "1.24.4")
    second, second_raw = release_offer(release, "1.24.4", backend_sha="c" * 40)
    network = Network(
        (good, raw), (future, future_raw), (dict(broken, channel=7), broken_raw),
        (unreadable_source, unreadable_raw), (first, first_raw), (second, second_raw),
    )
    network.files[LIST] = canonical_json({
        "format_version": 2, "future": [], "releases": [
            good, future, dict(broken, channel=7), "not a row", unreadable_source, first, second,
        ],
    })
    catalog = client(tmp_path, network)

    snapshot = catalog.refresh()

    assert snapshot.error is None
    assert [row.version for row in snapshot.releases] == ["1.24.0", "1.24.1"]
    entry = snapshot.releases[1]
    assert entry.model_dump(mode="json") == {
        key: value for key, value in future.items() if key != "future_key"
    } | {"from_releases": [{"version": "1.23.0", "revision": "0068"}]}
    assert catalog.supports_host(entry)
    assert catalog.select(entry, SourceFacts("1.23.0", "0068")).pin == entry.pin


def unreadable(release):
    """A release whose header this installer reads but whose body its typed model rejects."""
    release = json.loads(json.dumps(release))
    images = release["platforms"][HOST.platform]["images"]
    images["web"] = images.pop("gateway")
    release.update(format_version=2, backend_sha="a layout this installer cannot read")
    return release


def test_too_old_installer_is_told_what_to_install_first_even_for_an_unreadable_release(
    tmp_path, release,
):
    row, raw = release_offer(unreadable(release), "1.24.0", minimum="1.24.0-rc8")
    source = SourceFacts("1.23.0", "0068")
    (entry,) = client(tmp_path, Network((row, raw))).refresh().releases

    with pytest.raises(InstallerTooOld) as error:
        client(tmp_path, Network((row, raw)), installer="1.23.9").select(entry, source)
    assert error.value.install_first == "1.24.0-rc8"
    assert error.value.reason is FailureReason.INCOMPATIBLE_RELEASE


def test_update_to_an_unreadable_body_is_selected_from_the_header_and_the_catalog_entry(
    tmp_path, release,
):
    row, raw = release_offer(unreadable(release), "1.24.0", minimum="1.24.0")
    source = SourceFacts("1.23.0", "0068")
    catalog = client(tmp_path, Network((row, raw)), installer="1.24.0")
    (entry,) = catalog.refresh().releases

    selected = catalog.select(entry, source)

    assert (selected.pin, selected.manifest_url) == (entry.pin, row["manifest_url"])
    # The target release's installer reads the same signed manifest after the switch.
    assert read_selected_manifest(tmp_path, entry.pin) == raw
    # A first installation is prepared by this installer, which must read the body.
    with pytest.raises(StagingError, match="trust chain"):
        catalog.select(entry, None)


@pytest.mark.parametrize("change,problem", [
    ({"from_releases": [{"version": "1.23.0", "revision": "0067"}]}, "different compatible"),
    ({"platforms": ["linux/arm64"]}, "does not provide images"),
])
def test_update_to_an_unreadable_body_still_needs_the_source_and_platform_in_the_entry(
    tmp_path, release, change, problem,
):
    row, raw = release_offer(unreadable(release), "1.24.0")
    catalog = client(tmp_path, Network((dict(row, **change), raw)))
    (entry,) = catalog.refresh().releases

    with pytest.raises(StagingError, match=problem):
        catalog.select(entry, SourceFacts("1.23.0", "0068"))
    assert read_selected_manifest(tmp_path, entry.pin) is None


@pytest.mark.parametrize("bad_header", [False, True])
def test_update_to_an_unreadable_body_still_needs_a_good_signature_and_header(
    tmp_path, release, bad_header,
):
    body = unreadable(release)
    if bad_header:
        del body["platforms"][HOST.platform]["images"]["installation_manager"]
    catalog = client(tmp_path, Network(offer(body, corrupt=not bad_header)))
    (entry,) = catalog.refresh().releases

    with pytest.raises(StagingError, match="trust chain"):
        catalog.select(entry, SourceFacts("1.23.0", "0068"))


def test_route_reaches_an_unreadable_last_step_from_the_previous_step(tmp_path, release):
    intermediate = release_offer(release, "1.24.0")
    final = release_offer(unreadable(release), "1.25.0", source=("1.24.0", "0069"))
    catalog = client(tmp_path, Network(intermediate, final), installer="1.23.0")
    snapshot = catalog.refresh()

    selected = catalog.select_route(snapshot, snapshot.releases[-1], SourceFacts("1.23.0", "0068"))

    assert (selected.pin, *selected.following) == tuple(row.pin for row in snapshot.releases)


@pytest.mark.parametrize("installer,minimum,install_first", [
    ("1.23.5", "1.24.0", None),
    ("1.23.5", "1.24.1", "1.24.1"),
    ("9.0.0", "1.24.1", "1.24.1"),
    ("1.22.0", "1.24.0", "1.23.0"),
])
def test_each_route_step_is_checked_against_the_installer_that_starts_it(
    tmp_path, release, installer, minimum, install_first,
):
    intermediate = release_offer(release, "1.24.0")
    final = release_offer(
        release, "1.25.0", minimum=minimum, source=("1.24.0", "0069"),
    )
    catalog = client(tmp_path, Network(intermediate, final), installer=installer)
    snapshot = catalog.refresh()
    source = SourceFacts("1.23.0", "0068")
    target = snapshot.releases[-1]

    if install_first is None:
        selected = catalog.select_route(snapshot, target, source)
        assert (selected.pin, *selected.following) == tuple(row.pin for row in snapshot.releases)
    else:
        with pytest.raises(InstallerTooOld) as error:
            catalog.select_route(snapshot, target, source)
        assert error.value.install_first == install_first


def test_selection_endpoint_reports_the_installer_to_install_first(tmp_path, release, monkeypatch):
    row, raw = release_offer(release, "1.24.0", minimum="1.24.0")
    catalog = client(tmp_path, Network((row, raw)), installer="1.23.0")
    monkeypatch.setattr(catalog_api, "catalog_client", lambda _: catalog)
    monkeypatch.setattr(catalog_api, "observe_source", lambda *_: None)
    selection = catalog_api.Selection(version="1.24.0", manifest_digest=row["manifest_digest"])

    with pytest.raises(HTTPException) as error:
        catalog_api.select_release({"data": str(tmp_path)}, None, selection)

    assert (error.value.status_code, error.value.detail) == (
        422, {"reason": "incompatible_release", "install_first": "1.24.0"},
    )


@pytest.mark.parametrize("source", ["0079", "0080"])
def test_zoned_schema_floor_applies_even_to_a_newer_signed_release(tmp_path, release, source):
    release["schema"]["from_releases"][0]["revision"] = source
    release["schema"]["target_revision"] = "0078"
    network = Network(offer(release))
    catalog = client(tmp_path, network)
    snapshot = catalog.refresh()
    observed = SourceFacts("1.23.0", source)
    assert not catalog.paths(snapshot, observed)
    with pytest.raises(StagingError, match="0079"):
        catalog.select(snapshot.releases[0], observed)
    assert len(network.requests) == 1
    release["schema"]["target_revision"] = "0081"
    compatible = client(tmp_path, Network(offer(release)))
    assert compatible.paths(compatible.refresh(), observed)
