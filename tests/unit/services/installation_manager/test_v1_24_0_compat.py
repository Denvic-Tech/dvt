"""What the installer of release 1.24.0 (commit ffeca3d) relies on in this installer's image.

Customers' hosts run the 1.24.0 installer, and it applies the next release with its own code.
This image only (a) runs as ``candidate-inspect`` / ``candidate-inspect-wizard``, (b) starts as
the web manager with ``candidate-web <data>``, (c) is probed over HTTP by the 1.24.0 executor,
(d) is called by the 1.24.0 Gateway, and (e) leaves its journal to the 1.24.0 saved launcher,
which reads it at boot. The 1.24.0 side of each contract is frozen here as a copy (cited as
``ffeca3d <file>:<lines>``), never imported from the current code.

The fixtures in ``tests/data/installation_manager/v1_24_0`` were produced by running the 1.24.0
code; see the README there.
"""

from __future__ import annotations

import contextlib
import datetime
import functools
import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import runpy
import socket
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from services.installation_manager import (
    candidate_api,
    candidate_main,
    catalog_api,
    host_bootstrap,
)
from services.installation_manager.candidate_api import create_app
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import (
    artifact_directory,
    write_artifact,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux file locks, modes, and symlinks",
)

REPOSITORY = Path(__file__).resolve().parents[4]
FIXTURES = REPOSITORY / "tests/data/installation_manager/v1_24_0"
HOSTS = ("managed-http", "wizard-setup", "wizard-installed", "tls")
PATH_KEYS = ("data", "docker_root", "containerd_root", "temporary", "backup")
MACHINE_TOKEN = b"machine-token-written-by-1.24.0-candidate-init"
SESSION_KEY = b"s" * 32
THIS_INSTALLER = "cr.distribution.denvic.tech/dvt/installation_manager@sha256:" + "5" * 64
LAUNCHER_FILES = ("host.json", "current-manager", "launch-host.conf", "host_bootstrap.py",
                  "host-launch.sh")

# Every action the 1.24.0 code runs on an installer image: ffeca3d candidate_main.py:86-134,
# host_bootstrap.py (init_container, launch and `candidate-{args.action}`), candidate_api.py
# and application_apply.py:405-436.
V1_24_0_ACTIONS = (
    "candidate-init", "candidate-inspect", "candidate-inspect-wizard", "candidate-pair",
    "candidate-web", "candidate-executor", "candidate-cancel-preparation",
    "candidate-recover-manager", "candidate-return-to-source", "candidate-restore-start",
    "candidate-maintenance", "candidate-maintenance-extend", "candidate-maintenance-defer",
)


# ---------------------------------------------------------------------------------------------
# The 1.24.0 side, frozen.


def load_host_1240(data: Path) -> dict:
    """ffeca3d host_bootstrap.py:144-157; the root owner is replaced by the test user."""
    path = data / ".bootstrap" / "host.json"
    for entry, mode, kind in ((path.parent, 0o700, stat.S_ISDIR), (path, 0o600, stat.S_ISREG)):
        info = entry.lstat()
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != mode
            or not kind(info.st_mode)
        ):
            raise PermissionError("Bootstrap configuration ownership or mode is invalid")
    value = json.loads(path.read_bytes())
    if (
        value["version"] != 1
        or value["data"] != str(data)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value["project"])
    ):
        raise ValueError("Invalid host configuration")
    return value


def boot_query_1240(config: dict):
    """The saved launcher's journal read at boot: ffeca3d host_bootstrap.py:253-276.

    Returns ``(id, stage, request)`` of the open operation or None; raises like 1.24.0 does.
    """
    journal = Path(config["data"]) / ".installation-state" / "journal.sqlite3"
    if not journal.exists():
        return None
    checks = ((journal.parent, 0o700, stat.S_ISDIR), (journal, 0o600, stat.S_ISREG))
    for entry, mode, kind in checks:
        info = entry.lstat()
        if stat.S_IMODE(info.st_mode) != mode or not kind(info.st_mode):
            raise ValueError("Unsafe installation journal")
    with contextlib.closing(sqlite3.connect(f"{journal.as_uri()}?mode=rw", uri=True)) as db:
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != 0x44565449
            or db.execute("PRAGMA user_version").fetchone()[0] != 1
        ):
            raise ValueError("Unsupported installation journal")
        return db.execute(
            "SELECT id, stage, request FROM operations WHERE instance_id = ? "
            "AND finished_at IS NULL",
            (config["instance"],),
        ).fetchone()


def launch_request_1240(row) -> tuple:
    """What the 1.24.0 launch reads of the boot row: ffeca3d host_bootstrap.py:290-293."""
    request = json.loads(row[2])
    return row[1], request["kind"], request["bundle_id"], request["config_id"]


def manager_origin_1240(config: dict) -> str:
    """ffeca3d host_bootstrap.py:608-615; the probe and the Gateway send its authority as Host."""
    if config.get("manager_origins"):
        return config["manager_origins"][0]
    if config.get("manager_http") is True:
        host = urlsplit(config["public_url"]).hostname
        authority = f"[{host}]" if ":" in host else host
        return f"http://{authority}:{config['port']}"
    return f"https://localhost:{config['port']}"


def probe_accepts_1240(status: int, raw: bytes, operation_id, instance_id, claim_id) -> bool:
    """The 1.24.0 executor's manager probe: ffeca3d candidate_executor.py:161-198."""
    response_limit = 256 * 1024
    if status != 200 or not 0 < len(raw) <= response_limit:
        return False
    try:
        data = json.loads(raw)
        return (
            data["journal_format"] == 1
            and data["operation"]["id"] == str(operation_id)
            and data["operation"]["instance_id"] == str(instance_id)
            and data["operation"]["last_owner"]["claim_id"] == str(claim_id)
        )
    except (KeyError, TypeError, ValueError):
        return False


def gateway_token_1240(session_key: bytes) -> str:
    """The Gateway token 1.24.0 writes for the Gateway: ffeca3d candidate_auth.py:114-116."""
    return hmac.new(session_key, b"DVT Gateway operation bridge v1", hashlib.sha256).hexdigest()


def job_summary_1240(payload: dict) -> tuple:
    """ffeca3d services/gateway/update_runtime/client.py:32-45 (UpdateJobSummary.from_payload)."""
    return (
        str(payload["id"]), str(payload["kind"]), str(payload["state"]),
        str(payload.get("version", "")),
        datetime.datetime.fromisoformat(str(payload["started_at"])),
        datetime.datetime.fromisoformat(str(payload["finished_at"]))
        if payload.get("finished_at") else None,
    )


@functools.cache
def contract_1240():
    """The verbatim ffeca3d core/operator_contract.py, under its own module name."""
    name = "dvt_v1_24_0_operator_contract"
    spec = importlib.util.spec_from_file_location(name, FIXTURES / "operator_contract.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------------------------
# A 1.24.0 host placed under the test's root.


@functools.cache
def tls_material() -> dict[str, bytes]:
    """A CA and a localhost certificate, as an administrator gives them to the TLS bootstrap."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture CA")])
    now = datetime.datetime.now(datetime.UTC)
    validity = (now - datetime.timedelta(hours=1), now + datetime.timedelta(days=1))
    ca = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(ca_key.public_key()).serial_number(1)
        .not_valid_before(validity[0]).not_valid_after(validity[1])
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(name).public_key(key.public_key()).serial_number(2)
        .not_valid_before(validity[0]).not_valid_after(validity[1])
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    return {
        "cert.pem": leaf.public_bytes(pem),
        "key.pem": key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ),
        "ca.pem": ca.public_bytes(pem),
    }


def write_private(path: Path, content: bytes, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
    path.chmod(mode)


def place_host(root: Path, name: str, *, journal: bool = True) -> SimpleNamespace:
    """Lay out the 1.24.0 host ``name`` under ``root``: host files, journal and artifacts."""
    saved = json.loads((FIXTURES / name / "host.json").read_text())
    config = {key: str(root) + value if key in PATH_KEYS and value else value
              for key, value in saved.items()}
    data = Path(config["data"])
    control = data / ".bootstrap"
    control.mkdir(mode=0o700, parents=True)
    data.chmod(0o700)
    control.chmod(0o700)
    # The bytes 1.24.0 writes: json.dumps(config) (ffeca3d host_bootstrap.py:1001).
    write_private(control / "host.json", json.dumps(config).encode())
    write_private(control / "current-manager", config["manager"].encode())
    write_private(control / "machine-token", MACHINE_TOKEN)
    write_private(control / "session-key", SESSION_KEY)
    if config.get("manager_http") is not True:
        for file_name, content in tls_material().items():
            write_private(control / file_name, content)
    for key in ("temporary", "backup"):
        Path(config[key]).mkdir(mode=0o700, parents=True, exist_ok=True)
    state = data / ".installation-state"
    if journal:
        state.mkdir(mode=0o700)
        path = state / "journal.sqlite3"
        write_private(path, b"")
        dump = (FIXTURES / name / "journal.sql").read_text()
        dump = dump.replace(f'"data_dir":"{saved["data"]}"', f'"data_dir":"{data}"')
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript(dump)
            # ffeca3d operation_store.py _check_format: the pragmas the 1.24.0 store sets.
            db.execute("PRAGMA application_id=1146508361")
            db.execute("PRAGMA user_version=1")
            db.commit()
        artifacts = FIXTURES / name / "artifacts"
        for source in sorted(artifacts.rglob("*")) if artifacts.is_dir() else ():
            target = state / "artifacts" / source.relative_to(artifacts)
            if source.is_dir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                target.parent.chmod(0o700)
                target.chmod(0o700)
            else:
                write_private(target, source.read_bytes())
    return SimpleNamespace(root=root, name=name, data=data, control=control, config=config)


def journal_rows(host, sql: str, *args):
    path = host.data / ".installation-state" / "journal.sqlite3"
    with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(sql, args).fetchall()


def active_1240(host) -> tuple[str, str]:
    """The open operation written by 1.24.0 and the claim its executor holds."""
    ((operation, claim),) = journal_rows(
        host, "SELECT id, owner_claim FROM operations WHERE finished_at IS NULL",
    )
    return operation, claim


def journal_state(host) -> tuple:
    """Every 1.24.0 schema object and row, with the format pragmas."""
    path = host.data / ".installation-state" / "journal.sqlite3"
    with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        objects = db.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name",
        ).fetchall()
        tables = {name: db.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall()
                  for kind, name, _, _ in objects if kind == "table"}
        pragmas = (
            db.execute("PRAGMA application_id").fetchone()[0],
            db.execute("PRAGMA user_version").fetchone()[0],
            db.execute("PRAGMA journal_mode").fetchone()[0],
        )
    return pragmas, objects, tables


@contextlib.contextmanager
def executor_1240_running(host):
    """Hold the instance lock as the running 1.24.0 executor does (a flock on executor.lock)."""
    import fcntl

    fd = os.open(host.data / ".installation-state" / "executor.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def store_of(host) -> OperationStore:
    return OperationStore.for_host(host.data)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Place 1.24.0 hosts; the root-owner checks of the host files accept the test user."""
    monkeypatch.setattr(host_bootstrap, "load_host", load_host_1240)
    monkeypatch.setattr(candidate_main, "load_host", load_host_1240)
    monkeypatch.setattr(candidate_main.os, "umask", lambda _mask: 0o022)
    roots = iter(range(100))
    return lambda name, **options: place_host(tmp_path / f"root{next(roots)}", name, **options)


@pytest.fixture
def offline(monkeypatch):
    """No network and no Docker: the 1.24.0 inspect container has neither."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("The network or a subprocess was used")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


def image_action(action: str, data: Path, *extra: str) -> tuple[str, BaseException | None]:
    """Run ``python -m services.installation_manager <action> <data> ...`` as `docker run` does."""
    stdout = io.StringIO()
    argv = sys.argv
    sys.argv = ["services.installation_manager", action, str(data), *extra]
    try:
        with contextlib.redirect_stdout(stdout):
            runpy.run_module("services.installation_manager", run_name="__main__")
    except Exception as error:
        return stdout.getvalue(), error
    finally:
        sys.argv = argv
    return stdout.getvalue(), None


# ---------------------------------------------------------------------------------------------
# Image actions.


@pytest.mark.parametrize("action", V1_24_0_ACTIONS)
def test_every_v1_24_0_image_action_is_still_dispatched(host, offline, monkeypatch, action):
    """An action 1.24.0 runs is never treated like an unknown one (an unknown operation is used,
    so the dispatched handler stops at its own check)."""
    managed = host("managed-http")
    monkeypatch.setattr(candidate_main.uvicorn, "run", lambda *_args, **_kwargs: None)
    _, unknown = image_action("candidate-no-such-action", managed.data, str(uuid4()))
    assert isinstance(unknown, ValueError)

    _, outcome = image_action(action, managed.data, str(uuid4()))

    assert (type(outcome), str(outcome)) != (type(unknown), str(unknown))


@pytest.mark.parametrize(("name", "action"), [
    ("managed-http", "candidate-inspect"),
    ("tls", "candidate-inspect"),
    ("wizard-installed", "candidate-inspect-wizard"),
])
def test_inspect_prints_the_journal_format_and_keeps_the_v1_24_0_journal(
    host, offline, name, action,
):
    # ffeca3d application_apply.py:405-436 runs this with `--network none` and only the data
    # mounted, while its executor holds the claim, and requires the output "1".
    placed = host(name)
    before = journal_state(placed)

    with executor_1240_running(placed):
        stdout, error = image_action(action, placed.data)

    assert error is None
    assert stdout.strip() == "1"
    pragmas, objects, tables = journal_state(placed)
    assert pragmas == (0x44565449, 1, "delete")
    assert set(objects) >= set(before[1])
    assert {table: tables[table] for table in before[2]} == before[2]
    journal = placed.data / ".installation-state" / "journal.sqlite3"
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert stat.S_IMODE(journal.parent.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------------------------
# The web manager.

WEB_PROBE = textwrap.dedent("""
    import json, os, sys
    from pathlib import Path
    sys.path[:0] = sys.argv[1:3]
    from tests.unit.services.installation_manager import test_v1_24_0_compat as compat
    from fastapi.testclient import TestClient
    from services.installation_manager import candidate_main, host_bootstrap
    host_bootstrap.load_host = candidate_main.load_host = compat.load_host_1240
    results = {"environment": sorted(os.environ)}
    for data in sys.argv[3:]:
        served = {}
        def run(app, **options):
            served.update(options)
            client = TestClient(app)
            served["health"] = client.get("/health").status_code
            served["active"] = client.get(
                "/api/operations/active",
                headers={"Authorization": "Bearer " + compat.MACHINE_TOKEN.decode()},
            ).status_code
        candidate_main.uvicorn.run = run
        candidate_main.run("candidate-web", Path(data))
        results[data] = served
    print(json.dumps(results))
""")


def test_web_manager_serves_every_v1_24_0_host_on_port_8000_without_environment(host):
    # ffeca3d host_bootstrap.py manager_compose: `candidate-web <data>`, no environment, the
    # container port 8000 published; application_apply.py:438-462 starts it on 1.24.0 hosts.
    placed = {name: host(name) for name in HOSTS}
    result = subprocess.run(
        [sys.executable, "-I", "-c", WEB_PROBE, str(REPOSITORY),
         str(REPOSITORY / "contracts/src"), *(str(item.data) for item in placed.values())],
        env={}, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr
    served = json.loads(result.stdout.splitlines()[-1])
    # Python itself may set LC_CTYPE (PEP 538 locale coercion); nothing else is present.
    assert set(served.pop("environment")) <= {"LC_CTYPE"}
    for name, item in placed.items():
        options = served[str(item.data)]
        tls = {"ssl_certfile", "ssl_keyfile"} & set(options)
        assert options["host"] == "0.0.0.0" and options["port"] == 8000, name
        assert bool(tls) is (item.config.get("manager_http") is not True), name
        assert (options["health"], options["active"]) == (200, 200), name


def _probe_client(placed) -> tuple[TestClient, dict]:
    store = store_of(placed)
    origin = manager_origin_1240(placed.config)
    base = (f"http://127.0.0.1:{placed.config['port']}" if placed.config.get("manager_http")
            else f"https://localhost:{placed.config['port']}")
    headers = {
        "Host": origin.split("://", 1)[1],
        "Authorization": f"Bearer {MACHINE_TOKEN.decode()}",
    }
    return TestClient(create_app(placed.config, store, None), base_url=base), headers


@pytest.mark.parametrize("name", ["managed-http", "wizard-installed", "tls"])
def test_manager_answers_the_v1_24_0_executor_probe(host, name):
    placed = host(name)
    operation, claim = active_1240(placed)
    ((instance,),) = journal_rows(placed, "SELECT instance_id FROM identity")
    client, headers = _probe_client(placed)

    with executor_1240_running(placed):
        response = client.get(f"/api/operations/{operation}", headers=headers)

    assert probe_accepts_1240(response.status_code, response.content, operation, instance, claim)


def test_probe_predicate_refuses_another_claim(host):
    """The frozen predicate itself: the same answer fails for a claim the executor does not hold."""
    placed = host("managed-http")
    operation, _claim = active_1240(placed)
    ((instance,),) = journal_rows(placed, "SELECT instance_id FROM identity")
    client, headers = _probe_client(placed)

    response = client.get(f"/api/operations/{operation}", headers=headers)

    assert not probe_accepts_1240(
        response.status_code, response.content, operation, instance, uuid4(),
    )


# ---------------------------------------------------------------------------------------------
# The 1.24.0 Gateway.


def _gateway(placed, monkeypatch) -> tuple[TestClient, dict, list]:
    started = []
    monkeypatch.setattr(candidate_api, "launch", lambda _config, op, *_: started.append(op))
    origin = manager_origin_1240(placed.config)
    # ffeca3d services/gateway/update_runtime/operator.py:35-52.
    headers = {"Host": urlsplit(origin).netloc,
               "Authorization": f"Bearer {gateway_token_1240(SESSION_KEY)}"}
    client = TestClient(create_app(placed.config, store_of(placed), None),
                        base_url="http://installation_manager:8000")
    return client, headers, started


def _gateway_reads(client, headers, operation_id) -> dict:
    """Every read of the 1.24.0 Gateway, validated as it validates them."""
    contract = contract_1240()
    view = contract.OperationView.model_validate
    path = "/api/operator/operations"
    responses = {
        "active": client.get(f"{path}/active", headers=headers),
        "history": client.get(path, headers=headers),
        "operation": client.get(f"{path}/{operation_id}", headers=headers),
        "diagnostics": client.get(f"{path}/{operation_id}/diagnostics", headers=headers),
        "summary": client.get("/api/operator/update-summary", headers=headers),
    }
    assert {key: value.status_code for key, value in responses.items()} == dict.fromkeys(
        responses, 200,
    )
    active = responses["active"].json()
    summary = responses["summary"].json()
    return {
        # ffeca3d services/gateway/routes/installation/update.py:59-65, 136-160.
        "active": view(active) if active is not None else None,
        "history": [view(row) for row in responses["history"].json()],
        "operation": view(responses["operation"].json()),
        "diagnostics": responses["diagnostics"].text,
        "summary": job_summary_1240(summary) if summary is not None else None,
    }


def test_gateway_reads_of_a_v1_24_0_journal_validate_under_the_v1_24_0_contract(
    host, monkeypatch,
):
    placed = host("managed-http")
    operation, _claim = active_1240(placed)
    client, headers, _ = _gateway(placed, monkeypatch)

    with executor_1240_running(placed):
        reads = _gateway_reads(client, headers, operation)

    assert str(reads["active"].id) == operation and reads["active"].stage == "applying"
    assert reads["active"].version == "1.24.1"
    # The Gateway sees only updates: the 1.24.0 install is left out.
    assert [(row.version, row.stage) for row in reads["history"]] == [
        ("1.24.1", "applying"), ("1.23.9", "cancelled"),
    ]
    assert reads["summary"][:4] == (operation, "update", "running", "1.24.1")


def test_gateway_reads_of_the_installer_step_validate_under_the_v1_24_0_contract(
    host, monkeypatch,
):
    """On 1.24.1 the Gateway is still 1.24.0 code; an update of this installer can be at the
    new stage ``installer``, which that Gateway must see as ``preparing``."""
    placed = host("managed-http")
    store = store_of(placed)
    finished_id, _ = active_1240(placed)
    with store.claim(UUID(finished_id)) as owner:
        for stage in (OperationStage.VERIFYING, OperationStage.RESUMING):
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(OperationStage.SUCCEEDED, CheckpointOutcome.VERIFIED))
    digest = "sha256:" + "f" * 64
    config_id = uuid4()
    write_artifact(
        artifact_directory(store, ArtifactKind.CONFIG, config_id) / "operator.json",
        canonical_json({"kind": "update", "version": "1.25.0", "manifest_digest": digest,
                        "confirm_rc": False}),
    )
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.25.0", digest),
                         config_id=config_id),
        idempotency_key="update-installer-step",
    )
    with store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))
        owner.checkpoint(Checkpoint(
            OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.MANAGER_UNAVAILABLE,
        ))
    client, headers, started = _gateway(placed, monkeypatch)

    reads = _gateway_reads(client, headers, operation.id)
    path = f"/api/operator/operations/{operation.id}/actions/resume"
    resumed = client.post(path, headers=headers, json={})

    assert reads["active"].stage == reads["operation"].stage == "preparing"
    assert [row.stage for row in reads["history"]][:2] == ["preparing", "succeeded"]
    assert '"installer"' not in reads["diagnostics"]
    assert reads["summary"] is None  # preparation is not reported as a running update
    assert resumed.status_code == 202
    assert contract_1240().OperationView.model_validate(resumed.json()).stage == "preparing"
    assert started == [str(operation.id)]


def test_gateway_catalog_read_validates_under_the_v1_24_0_contract(host, monkeypatch):
    """GET /api/releases while the catalog cannot be reached (no network in the test)."""
    placed = host("managed-http")
    client, headers, _ = _gateway(placed, monkeypatch)

    def unreachable(_url, _limit):
        raise OSError("unreachable")

    configured = catalog_api.configured_catalog

    def offline_catalog(config):
        catalog = configured(config)
        catalog.download = unreachable
        return catalog

    monkeypatch.setattr(catalog_api, "configured_catalog", offline_catalog)

    response = client.get("/api/releases", params={"channel": "stable"}, headers=headers)

    assert response.status_code == 200
    view = contract_1240().CatalogView.model_validate(response.json())
    assert view.releases == [] and view.catalog_error


# ---------------------------------------------------------------------------------------------
# The 1.24.0 saved launcher.


def test_v1_24_0_boot_query_reads_the_journal_after_this_installer_used_it(host, monkeypatch):
    placed = host("managed-http")
    operation, _claim = active_1240(placed)
    monkeypatch.setattr(candidate_main.uvicorn, "run", lambda *_args, **_kwargs: None)
    assert image_action("candidate-inspect", placed.data)[1] is None
    assert image_action("candidate-web", placed.data)[1] is None
    client, headers, _ = _gateway(placed, monkeypatch)
    _gateway_reads(client, headers, operation)
    probe, probe_headers = _probe_client(placed)
    probe.get(f"/api/operations/{operation}", headers=probe_headers)
    probe.get(f"/api/operations/{operation}/diagnostics", headers=probe_headers)

    row = boot_query_1240(placed.config)

    assert row[0] == operation
    assert launch_request_1240(row)[:3] == ("applying", "update", None)


def test_v1_24_0_boot_query_reads_an_update_this_installer_admitted(host):
    """After 1.24.1 the saved launcher is still 1.24.0 and reads this installer's rows."""
    placed = host("managed-http")
    store = store_of(placed)
    finished_id, _ = active_1240(placed)
    with store.claim(UUID(finished_id)) as owner:
        for stage in (OperationStage.VERIFYING, OperationStage.RESUMING):
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(OperationStage.SUCCEEDED, CheckpointOutcome.VERIFIED))
    config_id = uuid4()
    artifact_directory(store, ArtifactKind.CONFIG, config_id)
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.25.0", "sha256:" + "f" * 64),
                         config_id=config_id),
        idempotency_key="route", following=(ReleasePin("dvt-1.26.0", "sha256:" + "e" * 64),),
    )
    with store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))

    row = boot_query_1240(placed.config)

    assert row[0] == str(operation.id)
    assert launch_request_1240(row) == ("installer", "update", None, str(config_id))


# ---------------------------------------------------------------------------------------------
# Launching the executor.


@pytest.fixture
def docker_1240(monkeypatch):
    """Docker as the golden run of the 1.24.0 launch saw it (see produce.py)."""
    calls: list[list[str]] = []
    state = {"container": None, "containerd": False, "docker_root": ""}

    def docker(*args, check=True, timeout=None):
        calls.append(list(args))
        stdout, code = "", 0
        if args[0] == "info":
            status = ([["driver-type", "io.containerd.snapshotter.v1"]]
                      if state["containerd"] else [])
            stdout = json.dumps({"DockerRootDir": state["docker_root"], "DriverStatus": status})
        elif args[:2] == ("container", "inspect"):
            if state["container"]:
                stdout = json.dumps([state["container"]])
            else:
                code = 1
        return subprocess.CompletedProcess(args, code, stdout, "")

    monkeypatch.setattr(host_bootstrap, "docker", docker)
    monkeypatch.setattr(
        host_bootstrap, "check_image", lambda _image, pull=False: "sha256:" + "9" * 64,
    )
    return SimpleNamespace(calls=calls, state=state)


GOLDEN_LAUNCHES = json.loads((FIXTURES / "launch.json").read_text())


@pytest.mark.parametrize("golden", GOLDEN_LAUNCHES, ids=lambda case: "-".join(
    filter(None, (case["host"], case["action"], case["container"]))))
def test_launch_runs_the_v1_24_0_docker_command(host, docker_1240, monkeypatch, golden):
    placed = host(golden["host"], journal=False)
    os_release = placed.root / "etc/os-release"
    os_release.parent.mkdir(parents=True)
    os_release.write_text("ID=ubuntu\n")
    monkeypatch.setattr(host_bootstrap, "host_os_release", lambda: os_release)
    # This installer as the manager: the executor still comes from host.json.
    (placed.control / "current-manager").write_text(THIS_INSTALLER)
    docker_1240.state.update(
        containerd=bool(placed.config["containerd_root"]),
        docker_root=placed.config["docker_root"],
    )
    if golden["container"]:
        docker_1240.state["container"] = {
            "Config": {"Image": placed.config["executor"], "Labels": {
                "dvt.executor.instance": placed.config["instance"],
                "dvt.executor.operation": golden["operation"],
            }},
            "State": {"Running": golden["container"] == "running"},
        }

    host_bootstrap.launch(placed.config, golden["operation"], golden["action"])

    seen = [[arg.replace(str(placed.root), "") for arg in call] for call in docker_1240.calls]
    for command in (["run"], ["container", "rm"]):
        assert [call for call in seen if call[:len(command)] == command] == [
            call for call in golden["docker"] if call[:len(command)] == command
        ]


# ---------------------------------------------------------------------------------------------
# Host files of another installer's operation.


def _launcher_files(placed) -> None:
    """The managed launcher files of a 1.24.0 host (ffeca3d host_bootstrap.py:988-993)."""
    config = placed.config
    write_private(placed.control / "launch-host.conf", (
        f"{config['project']}\n{config['manager']}\n{config['docker_root']}\n\n{config['port']}\n"
    ).encode())
    write_private(placed.control / "host_bootstrap.py", b"# the 1.24.0 saved launcher\n")
    write_private(placed.control / "host-launch.sh", b"#!/bin/sh\n# 1.24.0\n", 0o700)


def _snapshot(placed) -> dict:
    return {name: ((placed.control / name).read_bytes(),
                   stat.S_IMODE((placed.control / name).stat().st_mode))
            for name in LAUNCHER_FILES}


def test_reads_refusals_and_resume_leave_the_v1_24_0_host_files_unchanged(host, monkeypatch):
    placed = host("managed-http")
    _launcher_files(placed)
    before = _snapshot(placed)
    operation, _claim = active_1240(placed)
    client, gateway, started = _gateway(placed, monkeypatch)
    machine = {"Authorization": f"Bearer {MACHINE_TOKEN.decode()}"}
    update = {"kind": "update", "version": "1.25.0", "manifest_digest": "sha256:" + "f" * 64}

    with executor_1240_running(placed):
        refused = [
            client.post("/api/operator/operations", json=update,
                        headers={**gateway, "Idempotency-Key": "another"}),
            client.post("/api/operator/operations", json=update,
                        headers={**machine, "Idempotency-Key": "another"}),
            client.post("/api/operations", json={
                "kind": "manager_recovery", "release": dict(zip(
                    ("release_id", "manifest_digest"), host_bootstrap.candidate(placed.config),
                    strict=True,
                )),
            }, headers={**machine, "Idempotency-Key": "recovery"}),
        ]
        _gateway_reads(client, gateway, operation)
        reads = [client.get(path, headers=machine) for path in (
            "/health", "/api/operations", "/api/operations/active",
            f"/api/operations/{operation}", f"/api/operations/{operation}/events",
            f"/api/operations/{operation}/diagnostics", f"/api/installer/handover/{operation}",
            "/api/operations/candidate", "/api/operator/settings", "/api/operator/operations",
            "/api/operator/operations/active", f"/api/operator/operations/{operation}",
            f"/api/operator/operations/{operation}/log",
            f"/api/operator/operations/{operation}/diagnostics",
        )]

    launched = []
    monkeypatch.setattr(host_bootstrap, "active_id",
                        lambda config: (boot_query_1240(config) or [None])[0])
    monkeypatch.setattr(host_bootstrap, "launch", lambda _config, op, *_: launched.append(op))
    monkeypatch.setattr(host_bootstrap, "start_verified_manager",
                        lambda _config: pytest.fail("A manager was started"))
    _, resume_error = image_action("installer-resume", placed.data)

    assert [response.status_code for response in refused] == [409, 409, 409]
    assert [response.status_code for response in reads] == [200] * len(reads)
    assert started == []
    assert resume_error is None and launched == [operation]
    assert _snapshot(placed) == before


# ---------------------------------------------------------------------------------------------
# The executor pointer.


@pytest.mark.parametrize("name", HOSTS)
def test_select_installer_changes_only_the_executor_of_a_v1_24_0_host_file(host, name):
    placed = host(name, journal=False)
    path = placed.control / "host.json"
    before = json.loads(path.read_bytes())
    owner = path.stat().st_uid

    host_bootstrap.select_installer(placed.config, THIS_INSTALLER)

    after = load_host_1240(placed.data)
    assert {**after, "executor": before["executor"]} == before
    assert after["executor"] == THIS_INSTALLER
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_uid == owner
    assert (placed.control / "current-manager").read_text() == THIS_INSTALLER
