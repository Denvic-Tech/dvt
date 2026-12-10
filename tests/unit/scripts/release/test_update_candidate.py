"""Checks of the candidate update gate that need no Docker and no network."""

import contextlib
import copy
import io
import json
import stat
import sys
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import yaml
from scripts.release import test_install_candidate as install_test, test_update_candidate as update

from services.installation_manager.application.release_catalog import CatalogRelease
from services.installation_manager.domain.release_manifest import (
    StagingError,
    digest_of,
    strict_json,
)

FIXTURES = Path(__file__).resolve().parents[3] / "data/installation_manager/verified_staging"
ORIGIN = "https://catalog.example.org"
SOURCE_MANAGER = "cr.example.org/dvt/installation_manager@sha256:" + "a" * 64
CANDIDATE_MANAGER = "cr.example.org/dvt/installation_manager@sha256:" + "b" * 64
NEXT_MANAGER = "10.0.0.2:5443/dvt/installation_manager@sha256:" + "c" * 64
GATEWAY = "cr.example.org/dvt/backend@sha256:" + "d" * 64
NOW = datetime.now(UTC)


@pytest.fixture(scope="module")
def keys():
    return update.generate_signer(NOW)


def make(
    keys,
    version,
    *,
    revision,
    routes,
    installer,
    gateway=None,
    initial=True,
    minimum="1.23.0",
):
    """A signed release built from the fixture, with its compose and launcher assets."""
    signer, trust = keys
    payload = copy.deepcopy(strict_json((FIXTURES / "manifest.json").read_bytes())["payload"])
    platform = payload["platforms"]["linux/amd64"]
    fixture_installer = platform["images"]["installation_manager"]["reference"]
    compose = update.replace_installer(
        (FIXTURES / "compose.yaml").read_bytes(), fixture_installer, installer
    )
    bootstrap = (FIXTURES / "bootstrap.sh").read_bytes()
    platform["compose"], _ = update.asset_descriptor(ORIGIN, "compose.yaml", compose)
    platform["bootstrap"], _ = update.asset_descriptor(ORIGIN, "bootstrap.py", bootstrap)
    images = platform["images"]
    images["installation_manager"] = {**images["installation_manager"], "reference": installer}
    if gateway:
        for role in ("gateway", "migrate"):
            images[role] = {**images[role], "reference": gateway}
    payload.update(
        version=version,
        release_id=f"dvt-{version}-test",
        channel="stable",
        issued_at=update.utc_text(NOW - timedelta(minutes=1)),
        expires_at=update.utc_text(NOW + timedelta(days=1)),
        compatibility={
            **payload["compatibility"],
            "manager_version": version,
            "executor_version": version,
            "minimum_preparer_version": minimum,
        },
        schema={
            "initial_install": initial,
            "target_revision": revision,
            "from_releases": [
                {
                    "version": source,
                    "revision": source_revision,
                    "migration": "none" if source_revision == revision else "from_revision",
                    "rollback": "compatible_apps"
                    if source_revision == revision
                    else "restore_backup",
                }
                for source, source_revision in routes
            ],
        },
    )
    content = update.sign_release(payload, signer)
    return update.verify_release(
        content, trust, {"compose.yaml": compose, "bootstrap.py": bootstrap}
    )


def source_release(keys, version="1.24.0", installer=SOURCE_MANAGER):
    return make(keys, version, revision="0069", routes=[("1.23.0", "0068")], installer=installer)


def same_schema_candidate(keys):
    return make(
        keys, "1.24.1", revision="0069", routes=[("1.24.0", "0069")], installer=CANDIDATE_MANAGER
    )


def candidate_inputs(tmp_path):
    manifest = tmp_path / "manifest.json"
    raw = (FIXTURES / "manifest.json").read_bytes()
    manifest.write_bytes(raw)
    platform = strict_json(raw)["payload"]["platforms"]["linux/amd64"]
    assets = tmp_path / "assets"
    for role, source in (("compose", "compose.yaml"), ("bootstrap", "bootstrap.sh")):
        output = assets / urlsplit(platform[role]["url"]).path.lstrip("/")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes((FIXTURES / source).read_bytes())
    trust = tmp_path / "trust.json"
    trust.write_bytes((FIXTURES / "trust.json").read_bytes())
    return manifest, assets, trust


def test_candidate_is_read_from_its_packaged_assets(tmp_path):
    manifest, assets, trust = candidate_inputs(tmp_path)
    candidate = update.verified_candidate(manifest, assets, trust)
    assert candidate.content == manifest.read_bytes()
    assert candidate.files["compose.yaml"] == (FIXTURES / "compose.yaml").read_bytes()
    # The controller receives the trust in the two-key shape every installer accepts.
    assert set(candidate.trust) == {"roots", "revoked_signers"}

    url = strict_json(manifest.read_bytes())["payload"]["platforms"]["linux/amd64"]["bootstrap"]
    bootstrap = assets / urlsplit(url["url"]).path.lstrip("/")
    bootstrap.write_bytes(bootstrap.read_bytes() + b"\n")
    with pytest.raises(StagingError):
        update.verified_candidate(manifest, assets, trust)


def catalog_fetch(source, *, rows=None, manifest=None, bootstrap=None):
    """A published catalog that serves exactly the given files."""
    tag = update.version_tag(source.release.version)
    digest = source.pin.manifest_digest
    row = {
        "version": tag,
        "manifest_digest": digest,
        "manifest_url": f"{ORIGIN}{update.CATALOG_PATH}/{tag}/manifest/{digest}",
    }
    files = {
        ORIGIN + update.CATALOG_PATH: json.dumps(
            {"format_version": 1, "releases": [row] if rows is None else rows(row)}
        ).encode(),
        row["manifest_url"]: manifest or source.content,
        source.release.platforms["linux/amd64"].bootstrap.url: bootstrap
        or source.files["bootstrap.py"],
    }
    requested = []

    def fetch(url, limit):
        requested.append(url)
        assert len(files[url]) <= limit
        return files[url]

    fetch.requested = requested
    return fetch


def test_source_release_is_found_in_its_catalog_and_verified_with_its_trust(keys):
    source = source_release(keys)
    fetch = catalog_fetch(source)
    found = update.fetch_source(ORIGIN, keys[1], "1.24.0", fetch)
    assert found.content == source.content
    assert found.files == {"bootstrap.py": source.files["bootstrap.py"]}
    # Only the catalog, the manifest and the launcher of the source are downloaded.
    assert len(fetch.requested) == 3

    other_signer = update.generate_signer(NOW)
    with pytest.raises(StagingError):
        update.fetch_source(ORIGIN, other_signer[1], "1.24.0", catalog_fetch(source))


@pytest.mark.parametrize(
    "case",
    ["listed_twice", "not_listed", "mutable_address", "other_manifest", "launcher", "no_install"],
)
def test_source_release_refusals(keys, case):
    source = source_release(keys)
    other = source_release(keys, installer=CANDIDATE_MANAGER)
    options = {
        "listed_twice": {"rows": lambda row: [row, dict(row)]},
        "not_listed": {"rows": lambda row: [{**row, "version": "1.23.0"}]},
        "mutable_address": {
            "rows": lambda row: [{**row, "manifest_url": f"{ORIGIN}/latest/manifest.json"}]
        },
        "other_manifest": {"manifest": other.content},
        "launcher": {"bootstrap": source.files["bootstrap.py"] + b"#"},
    }
    if case == "no_install":
        source = make(
            keys, "1.24.0", revision="0069", routes=[], installer=SOURCE_MANAGER, initial=False
        )
    with pytest.raises((update.Refusal, StagingError)):
        update.fetch_source(
            ORIGIN, keys[1], "1.24.0", catalog_fetch(source, **options.get(case, {}))
        )


def test_default_source_catalog_is_the_recorded_production_policy():
    recorded = strict_json(update.SOURCE_POLICY.read_bytes())
    origin, trust = update.source_policy(None, None)
    assert origin == recorded["origin"]
    assert trust["roots"] == recorded["trust"]["roots"]


def test_patch_release_reusing_application_images_keeps_schema_and_app_version(keys):
    source = source_release(keys)
    candidate = same_schema_candidate(keys)
    expected = update.derive_expectations(source, candidate)
    assert not expected.migration
    assert expected.gateway_reused
    assert expected.application_version("1.24.0") == "1.24.0"
    assert expected.next_version == "1.24.2"
    assert (expected.source_installer, expected.candidate_installer) == (
        SOURCE_MANAGER,
        CANDIDATE_MANAGER,
    )


def test_minor_release_with_new_application_migrates_and_reports_its_version(keys):
    source = source_release(keys, "1.24.1")
    candidate = make(
        keys,
        "1.25.0",
        revision="0070",
        routes=[("1.24.1", "0069")],
        installer=CANDIDATE_MANAGER,
        gateway=GATEWAY,
        minimum="1.24.1",
    )
    expected = update.derive_expectations(source, candidate)
    assert expected.migration
    assert not expected.gateway_reused
    assert expected.application_version("1.24.1") == "1.25.0"
    assert expected.next_version == "1.25.1"


@pytest.mark.parametrize("case", ["no_route", "other_revision", "preparer_too_old"])
def test_candidate_that_cannot_update_the_source_is_refused(keys, case):
    source = source_release(keys)
    candidate = {
        "no_route": lambda: make(
            keys,
            "1.24.1",
            revision="0069",
            routes=[("1.23.0", "0068")],
            installer=CANDIDATE_MANAGER,
        ),
        "other_revision": lambda: make(
            keys,
            "1.24.1",
            revision="0070",
            routes=[("1.24.0", "0068")],
            installer=CANDIDATE_MANAGER,
        ),
        "preparer_too_old": lambda: make(
            keys,
            "1.24.1",
            revision="0069",
            routes=[("1.24.0", "0069")],
            installer=CANDIDATE_MANAGER,
            minimum="1.24.1",
        ),
    }[case]()
    with pytest.raises(update.Refusal):
        update.derive_expectations(source, candidate)


@pytest.mark.parametrize(
    ("kernel", "installed", "target", "expected"),
    [
        (True, SOURCE_MANAGER, CANDIDATE_MANAGER, True),
        (True, CANDIDATE_MANAGER, CANDIDATE_MANAGER, False),
        (False, SOURCE_MANAGER, CANDIDATE_MANAGER, False),
    ],
)
def test_hand_over_is_expected_only_from_a_kernel_installer_to_another_image(
    kernel, installed, target, expected
):
    assert update.expect_handover(kernel, installed, target) is expected


def test_kernel_probe_reads_installer_info_and_treats_anything_else_as_no_kernel():
    info = json.dumps({"format": 1, "version": "1.24.1", "kernels": [1], "journal_formats": [1]})
    assert update.kernel_probe(0, info + "\n")
    assert not update.kernel_probe(0, info.replace("[1]", "[2]", 1))
    assert not update.kernel_probe(None, "")
    assert not update.kernel_probe(1, info)
    assert not update.kernel_probe(0, "INFO: Uvicorn running on http://0.0.0.0:8000\n")


def test_next_release_changes_only_the_installer_and_is_trusted_by_the_test_root(keys):
    candidate = same_schema_candidate(keys)
    signer, trust = update.generate_signer(NOW)
    content, assets = update.next_release(
        candidate,
        version="1.24.2",
        installer=NEXT_MANAGER,
        origin="https://10.0.0.2",
        signer=signer,
        now=NOW,
    )
    by_name = {urlsplit(url).path.rsplit("/", 1)[1]: data for url, data in assets.items()}
    generated = update.verify_release(content, trust, by_name)
    assert all(urlsplit(url).netloc == "10.0.0.2" for url in assets)
    release = generated.release
    assert release.version == "1.24.2"
    assert release.compatibility.minimum_preparer_version == "1.24.1"
    assert not release.database_schema.initial_install
    (route,) = release.database_schema.from_releases
    assert (route.version, route.revision, route.migration) == ("1.24.1", "0069", "none")
    assert generated.revision == candidate.revision
    assert generated.installer == NEXT_MANAGER
    assert {
        role: ref for role, ref in generated.images.items() if role != "installation_manager"
    } == {role: ref for role, ref in candidate.images.items() if role != "installation_manager"}
    compose = yaml.safe_load(by_name["compose.yaml"])
    original = yaml.safe_load(candidate.files["compose.yaml"])
    assert compose["services"].pop("installation_manager")["image"] == NEXT_MANAGER
    original["services"].pop("installation_manager")
    assert compose == original
    assert by_name["bootstrap.py"] == candidate.files["bootstrap.py"]
    # The published roots never trust the generated release.
    with pytest.raises(StagingError):
        update.verify_release(content, keys[1], by_name)


def test_generated_installer_version_changes_only_the_project_table():
    original = (
        '[build-system]\nrequires = ["setuptools"]\n\n'
        '[project]\nname = "dvt"\nversion = "1.24.1"\n\n'
        '[tool.other]\nversion = "9.9.9"\n'
    )
    changed = update.set_project_version(original, "1.24.2")
    assert changed == original.replace('version = "1.24.1"', 'version = "1.24.2"')
    with pytest.raises(update.Refusal):
        update.set_project_version('[tool.other]\nversion = "1.0.0"\n', "1.24.2")


@pytest.mark.parametrize(
    ("version", "expected"), [("1.24.1", "1.24.2"), ("1.25.0", "1.25.1"), ("1.25.0-rc2", "1.25.1")]
)
def test_next_version_is_the_following_patch_release(version, expected):
    assert update.next_version(version) == expected


def test_catalog_serves_rows_in_the_first_format_and_the_exact_signed_files(keys):
    candidate = same_schema_candidate(keys)
    platform = candidate.release.platforms["linux/amd64"]
    files = update.CatalogFiles()
    origin = "https://10.0.0.2"
    assets = {
        platform.compose.url: candidate.files["compose.yaml"],
        platform.bootstrap.url: candidate.files["bootstrap.py"],
    }
    row = files.add(candidate.content, origin, assets, "2026-12-10T10:00:00Z")
    # The first installer format forbids any other field.
    assert set(row) == set(CatalogRelease.model_fields)
    parsed = CatalogRelease.model_validate(row)
    assert parsed.pin == candidate.pin
    assert [(item.version, item.revision) for item in parsed.from_releases] == [("1.24.0", "0069")]
    assert files.get(urlsplit(row["manifest_url"]).path) == candidate.content
    assert files.get(urlsplit(platform.compose.url).path) == candidate.files["compose.yaml"]
    listing = json.loads(files.get(update.CATALOG_PATH))
    assert listing == {"format_version": 1, "releases": [row]}
    with pytest.raises(update.Refusal):
        files.add(
            candidate.content, origin, {platform.compose.url: b"other"}, "2026-12-10T10:00:00Z"
        )


def test_trust_merge_refuses_a_root_identifier_with_another_key():
    first = {"roots": {"a": "1" * 64}, "revoked_signers": ["sha256:" + "9" * 64]}
    merged = update.merged_trust(first, {"roots": {"b": "2" * 64}}, first)
    assert merged == {
        "roots": {"a": "1" * 64, "b": "2" * 64},
        "revoked_signers": first["revoked_signers"],
    }
    with pytest.raises(update.Refusal):
        update.merged_trust(first, {"roots": {"a": "3" * 64}})


def test_repoint_keeps_installed_roots_and_widens_the_allowlists(tmp_path):
    control = tmp_path / update.CONTROL
    control.mkdir(mode=0o700)
    production = {"roots": {"dvt-root-1": "1" * 64}, "revoked_signers": []}
    host = {
        "instance": "x",
        "release_catalog": {
            "origin": "https://dvt.example.org",
            "trust": production,
            "registry_hosts": ["cr.example.org"],
            "asset_origins": ["https://dvt.example.org"],
            "platform": "linux/amd64",
        },
    }
    (control / "host.json").write_text(json.dumps(host))
    test_root = {"roots": {update.TEST_ROOT_ID: "2" * 64}, "revoked_signers": []}
    update.repoint(
        tmp_path,
        origin="https://10.0.0.2",
        ca=b"CA",
        trust=[production, test_root],
        registry_hosts=["cr.example.org", "10.0.0.2:5443"],
        asset_origins=["https://10.0.0.2", "https://dvt.example.org"],
    )
    catalog = json.loads((control / "host.json").read_bytes())["release_catalog"]
    assert catalog["origin"] == "https://10.0.0.2"
    assert catalog["registry_hosts"] == ["10.0.0.2:5443", "cr.example.org"]
    assert catalog["asset_origins"] == ["https://dvt.example.org", "https://10.0.0.2"]
    assert catalog["platform"] == "linux/amd64"
    override = json.loads((control / "release-trust.json").read_bytes())
    assert override["roots"] == {**production["roots"], **test_root["roots"]}
    for name in ("host.json", "release-trust.json", "release-catalog-ca.pem"):
        assert stat.S_IMODE((control / name).stat().st_mode) == 0o600


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def follow(views, *, wanted=frozenset({"prepared"}), running=True, timeout=60):
    clock = Clock()
    remaining = iter(views)
    last = {}

    def read():
        with contextlib.suppress(StopIteration):
            last["view"] = next(remaining)
        return last.get("view")

    progress = {}
    result = update.wait_stage(
        read,
        set(wanted),
        timeout=timeout,
        executor_running=lambda: running,
        progress=progress,
        clock=clock,
        sleep=clock.sleep,
    )
    return result, progress


def test_operation_is_followed_through_an_installer_restart_to_the_wanted_stage():
    views = [
        {"stage": "preparing", "actions": []},
        None,
        None,
        {"stage": "prepared", "actions": ["apply"]},
    ]
    result, progress = follow(views)
    assert result["stage"] == "prepared"
    assert progress["actions"] == "apply"


@pytest.mark.parametrize(
    ("views", "running"),
    [
        ([{"stage": "preparing"}, {"stage": "cancelled"}], True),
        ([{"stage": "preparing", "failure": "pull_failed", "actions": ["resume"]}], False),
        ([{"stage": "preparing", "actions": ["resume"]}], False),
        ([{"stage": "preparing"}], True),
    ],
)
def test_operation_that_ends_elsewhere_rests_on_a_failure_or_stalls_is_refused(views, running):
    with pytest.raises(update.Refusal):
        follow(views, running=running, timeout=600)


def test_failure_with_a_running_executor_is_still_followed():
    views = [
        {"stage": "preparing", "failure": "busy", "actions": ["resume"]},
        {"stage": "preparing", "failure": "busy", "actions": ["resume"]},
        {"stage": "prepared", "actions": ["apply"]},
    ]
    result, _progress = follow(views, running=True)
    assert result["stage"] == "prepared"


def test_busy_installer_is_asked_again_with_the_same_idempotency_key():
    responses = iter(
        [
            SimpleNamespace(status_code=503),
            SimpleNamespace(status_code=202, json=lambda: {"id": "op"}),
        ]
    )
    keys = []

    class Client:
        def request(self, method, path, **kwargs):
            keys.append(kwargs["headers"]["Idempotency-Key"])
            return next(responses)

    api = update.ManagerApi(Client(), {}, sleep=lambda _seconds: None)
    assert api.admit({"kind": "update"}, "key-1") == "op"
    assert keys == ["key-1", "key-1"]

    class Refusing:
        def request(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=409)

    with pytest.raises(update.Refusal):
        update.ManagerApi(Refusing(), {}, sleep=lambda _seconds: None).admit({}, "key-2")


def test_action_refused_while_the_executor_exits_is_sent_again():
    responses = iter([SimpleNamespace(status_code=409), SimpleNamespace(status_code=202)])
    sent = []

    class Client:
        def request(self, method, path, **kwargs):
            sent.append((path, kwargs["json"]))
            return next(responses)

    api = update.ManagerApi(Client(), {}, sleep=lambda _seconds: None)
    api.action("op", "apply", confirm=True)
    assert sent == [("/api/operator/operations/op/actions/apply", {"confirm": True})] * 2

    class Refusing:
        def __init__(self, status):
            self.status = status

        def request(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=self.status)

    for status in (409, 422):
        with pytest.raises(update.Refusal):
            update.ManagerApi(Refusing(status), {}, sleep=lambda _seconds: None).action(
                "op", "cancel_preparation"
            )


def outer_args(tmp_path, manifest, assets, trust, **changes):
    values = {
        "manifest": manifest,
        "assets_dir": assets,
        "trust": trust,
        "source_version": "1.24.0",
        "output": tmp_path / "out" / "receipt.json",
        "pipeline_id": "77",
        "registry_config": None,
        "dind_image": update.DEFAULT_DIND,
        "timeout": 3600,
        "source_origin": ORIGIN,
        "source_trust": None,
    }
    return SimpleNamespace(**{**values, **changes})


def single_file_tar(content):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        member = tarfile.TarInfo("host_bootstrap.py")
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture
def outer(tmp_path, keys, monkeypatch):
    """A candidate on disk that updates a catalog-published source, with Docker replaced."""
    source = source_release(keys)
    candidate = same_schema_candidate(keys)
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(candidate.content)
    assets = tmp_path / "assets"
    for name, descriptor in (
        ("compose.yaml", candidate.release.platforms["linux/amd64"].compose),
        ("bootstrap.py", candidate.release.platforms["linux/amd64"].bootstrap),
    ):
        path = assets / urlsplit(descriptor.url).path.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(candidate.files[name])
    trust = tmp_path / "trust.json"
    trust.write_text(json.dumps(keys[1]))
    source_trust = tmp_path / "source-trust.json"
    source_trust.write_text(json.dumps(keys[1]))
    monkeypatch.setattr(update, "REGISTRY_IMAGE", "docker.io/library/registry@sha256:" + "e" * 64)
    monkeypatch.setattr(
        update.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0)
    )
    calls = []
    state = {"result": install_test.receipt(candidate.content, "1.24.1", "77"), "fail": None}

    def docker(*args, **_kwargs):
        calls.append(args)
        if args[0] == state["fail"]:
            raise RuntimeError("failed")
        if args[0] == "create":
            return b"c" * 64 + b"\n"
        if args[0] == "cp" and args[-1] == "-":
            return single_file_tar(candidate.files["bootstrap.py"])
        if args[0] == "cp" and args[1].endswith(":/case/result.json"):
            Path(args[2]).write_text(json.dumps(state["result"]))
        return b""

    monkeypatch.setattr(update, "runner_docker", docker)
    args = outer_args(tmp_path, manifest, assets, trust, source_trust=source_trust)
    return SimpleNamespace(
        args=args, fetch=catalog_fetch(source), calls=calls, state=state, candidate=candidate
    )


def test_receipt_binds_the_candidate_and_is_written_after_cleanup(outer):
    update.run_outer(outer.args, outer.fetch)
    receipt = json.loads(outer.args.output.read_bytes())
    assert receipt == install_test.receipt(outer.candidate.content, "1.24.1", "77")
    assert receipt["manifest_digest"] == digest_of(outer.args.manifest.read_bytes())
    kinds = [call[0] for call in outer.calls]
    assert kinds.index("exec") < kinds.index("volume", kinds.index("exec"))
    assert kinds[-1] == "image"
    run = next(call for call in outer.calls if call[0] == "run")
    assert "--privileged" in run and "--publish" not in run
    mounts = [run[index + 1] for index, value in enumerate(run) if value == "--mount"]
    assert all("docker.sock" not in mount and "type=bind" not in mount for mount in mounts)
    with pytest.raises(update.Refusal):
        update.run_outer(outer.args, outer.fetch)


@pytest.mark.parametrize("stage", ["exec", "result", "rm"])
def test_failure_leaves_no_receipt(outer, stage):
    if stage == "result":
        outer.state["result"] = {**outer.state["result"], "manifest_digest": "sha256:" + "0" * 64}
    else:
        outer.state["fail"] = stage
    with pytest.raises((RuntimeError, ValueError)):
        update.run_outer(outer.args, outer.fetch)
    assert not outer.args.output.exists()
    assert all("prune" not in call for call in outer.calls)


def test_unpinned_registry_image_stops_before_docker(outer, monkeypatch):
    monkeypatch.setattr(update, "REGISTRY_IMAGE", "registry:2")
    with pytest.raises(update.Refusal):
        update.run_outer(outer.args, outer.fetch)
    assert not outer.calls


@pytest.mark.parametrize(
    "argv",
    [
        ["--pipeline-id", "0"],
        ["--pipeline-id", "5", "--source-version", "latest"],
        ["--pipeline-id", "5", "--timeout", "30"],
        ["--pipeline-id", "5", "--source-version", None],
    ],
)
def test_command_line_refusals_issue_no_receipt(tmp_path, monkeypatch, argv):
    base = {
        "--manifest": "m.json",
        "--assets-dir": "assets",
        "--trust": "t.json",
        "--source-version": "1.24.0",
        "--output": str(tmp_path / "receipt.json"),
    }
    pairs = dict(zip(argv[::2], argv[1::2], strict=True))
    merged = {**base, **pairs}
    arguments = [
        item for key, value in merged.items() if value is not None for item in (key, value)
    ]
    monkeypatch.setattr(sys, "argv", ["test_update_candidate", *arguments])
    monkeypatch.setattr(update, "run_outer", lambda *_args: pytest.fail("ran"))
    assert update.main() == 1
    assert not (tmp_path / "receipt.json").exists()
