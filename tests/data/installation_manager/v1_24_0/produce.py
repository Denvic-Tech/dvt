"""Produce the 1.24.0 compatibility fixtures by running the code of release 1.24.0.

    git archive ffeca3d | tar -x -C <tree>
    unshare -r python -I produce.py <tree> <output-dir>

Runs the 1.24.0 functions in this process with Docker and the network faked; nothing of the
current checkout is imported. Run it as root or in a user namespace (``unshare -r``): the 1.24.0
code requires root-owned files. Paths under the temporary root are written as
absolute host paths (``/var/lib/dvt`` ...), so the tests can place them under their own root.
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

tree, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
sys.path[:0] = [str(tree)]

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

from services.installation_manager import (  # noqa: E402
    candidate_main as cm,
    host_bootstrap as hb,
)
from services.installation_manager.domain.operation_state import (  # noqa: E402
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    Observation,
    OperationKind,
    OperationRequest,
    OperationStage as S,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json  # noqa: E402
from services.installation_manager.infrastructure.operation_store import (  # noqa: E402
    STATE_DIR_NAME,
    OperationStore,
)
from services.installation_manager.infrastructure.staging_artifacts import (  # noqa: E402
    save_config,
    write_artifact,
)

IMAGE = "cr.distribution.denvic.tech/dvt/installation_manager@sha256:"
MANAGER = IMAGE + "4" * 64  # the 1.24.0 installer image
TLS_IMAGES = (IMAGE + "1" * 64, IMAGE + "2" * 64, IMAGE + "3" * 64)
DIGEST_1240 = "sha256:" + "c" * 64
DIGEST_1241 = "sha256:" + "d" * 64
DIGEST_1239 = "sha256:" + "b" * 64
PUBLIC_IP = "93.184.215.14"

root = Path(tempfile.mkdtemp(prefix="v1240-")).resolve()
docker_root = root / "var/lib/docker"
containerd_root = root / "var/lib/containerd"
for path in (docker_root, containerd_root):
    path.mkdir(parents=True)
os_release = root / "etc/os-release"
os_release.parent.mkdir()
os_release.write_text('ID=ubuntu\nVERSION_ID="24.04"\nVERSION_CODENAME=noble\n')
containerd = {"on": False}
calls: list[list[str]] = []
existing: dict = {}


def host_path(value: str) -> str:
    return value.replace(str(root), "")


def fake_docker(*args, check=True, timeout=None):
    calls.append(list(args))
    stdout, code = "", 0
    if args[0] == "info":
        status = [["driver-type", "io.containerd.snapshotter.v1"]] if containerd["on"] else []
        stdout = json.dumps({"DockerRootDir": str(docker_root), "DriverStatus": status})
    elif args[:2] == ("container", "inspect"):
        if existing:
            stdout = json.dumps([existing])
        else:
            code = 1
    return subprocess.CompletedProcess(args, code, stdout, "")


def init_container(config, action):
    """Run the 1.24.0 image action in this process, as `docker run <manager> <action> <data>`."""
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        cm.run(action, Path(config["data"]))
    return stdout.getvalue().strip()


hb.docker = fake_docker
# The parents of a temporary directory are not root-owned.
hb.safe_path = Path
hb.docker_ready = lambda: True
hb.check_image = lambda reference, pull=False: "sha256:" + "9" * 64
hb.check_port = hb.check_project = lambda *args: None
hb.install_docker = hb.install_unit = hb.apply_manager = lambda *args: None
hb.init_container = init_container
hb.HOST_OS_RELEASE = os_release
hb.host_os_release = lambda: os_release
# The managed bootstrap copies these launcher files from beside the saved script.
script_dir = Path(hb.__file__).parent
(script_dir / "host-launch.sh").write_text("#!/bin/sh\n# host launcher of 1.24.0\n")
(script_dir / "launch-host.conf").write_text("dvt\n" + MANAGER + "\n/var/lib/docker\n\n8888\n")
(script_dir / "wizard-public-ip").write_text(PUBLIC_IP + "\n")

catalog_file = root / "catalog.json"
catalog_file.write_text(json.dumps({
    "origin": "https://releases.example.com",
    "trust": {"roots": {"dvt-root-1": "e" * 64}, "revoked_signers": []},
}))


def tls_files() -> dict[str, Path]:
    """A CA and a localhost certificate, as an administrator supplies them to bootstrap."""
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture CA")])
    now = datetime.datetime.now(datetime.UTC)
    ca = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(ca_key.public_key()).serial_number(1)
        .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(name).public_key(key.public_key()).serial_number(2)
        .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    folder = root / "tls"
    folder.mkdir()
    pem = serialization.Encoding.PEM
    contents = {
        "cert": leaf.public_bytes(pem),
        "key": key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ),
        "ca": ca.public_bytes(pem),
    }
    for name_, value in contents.items():
        (folder / f"{name_}.pem").write_bytes(value)
    return {name_: folder / f"{name_}.pem" for name_ in contents}


def bootstrap(data: Path, **options) -> dict:
    fields = dict.fromkeys((
        "project", "port", "public_url", "release_catalog_config", "release_catalog_ca",
        "manager", "candidate", "executor", "cert", "key", "ca", "containerd_root",
        "temporary", "backup", "local_ui_image", "wizard_default", "wizard_host",
        "wizard_project", "wizard_source", "wizard_key",
    ))
    fields.update(
        dir=str(data), non_interactive=True, install_docker=False, new_pairing_token=False,
        managed=False, contained=False, local_images=False, wizard_auto_port=False,
        wizard_show_pairing=False, quiet=True,
    )
    fields.update(options)
    hb.bootstrap(argparse.Namespace(**fields))
    return hb.load_host(data)


def managed(data: Path, **options) -> dict:
    return bootstrap(
        data, managed=True, contained=True, manager=MANAGER,
        release_catalog_config=str(catalog_file), **options,
    )


def admit(store, kind, release, version, key, **settings):
    """The writes of the 1.24.0 operator admission (operator_api.py:317-328)."""
    intent = {"kind": kind.value, "version": version, "manifest_digest": release.manifest_digest,
              "confirm_rc": False}
    values = {"DVT_PUBLIC_URL": "http://dvt.example.com", "DVT_ALLOW_PRERELEASE": "false"}
    if kind is OperationKind.INSTALL:
        intent.update(task_workers_count=4, ai_mcp_enabled=False)
    config_id = save_config(store, values)
    saved = store.artifact_path(ArtifactKind.CONFIG, config_id)
    write_artifact(saved / "operator.json", canonical_json(intent))
    return store.admit(
        OperationRequest(kind, release, config_id=config_id, **settings), idempotency_key=key,
    )


def history(data: Path, *, full: bool) -> None:
    """The journal of an instance installed by 1.24.0 that is updating to 1.24.1.

    ``full`` adds the finished install and a cancelled update before the active update.
    """
    store = OperationStore.for_host(data)
    if full:
        finished(store)
    active = admit(store, OperationKind.UPDATE, ReleasePin("dvt-1.24.1", DIGEST_1241),
                   "1.24.1", "update-1241")
    with store.claim(active.id) as owner:
        for stage in (S.PREPARING, S.PREPARED, S.MAINTENANCE):
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(S.BACKUP, observation=Observation(backup_id=active.id)))
        store.log_message(active.id, "Backup verified")
        for stage in (S.MIGRATING, S.APPLYING):
            owner.checkpoint(Checkpoint(stage))
        store.log_message(active.id, "Starting the target installation manager")


def finished(store) -> None:
    installed = admit(store, OperationKind.INSTALL, ReleasePin("dvt-1.24.0", DIGEST_1240),
                      "1.24.0", "install-1", app_port=8080, task_workers_count=4,
                      ai_mcp_enabled=False)
    with store.claim(installed.id) as owner:
        for stage in (S.PREPARING, S.PREPARED, S.MIGRATING, S.APPLYING, S.VERIFYING, S.RESUMING):
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(S.SUCCEEDED, CheckpointOutcome.VERIFIED))
    store.log_message(installed.id, "Installation finished")
    cancelled = admit(store, OperationKind.UPDATE, ReleasePin("dvt-1.23.9", DIGEST_1239),
                      "1.23.9", "update-old")
    with store.claim(cancelled.id) as owner:
        owner.checkpoint(Checkpoint(S.PREPARING))
        owner.checkpoint(Checkpoint(
            S.PREPARING, CheckpointOutcome.RETRYABLE_ERROR, FailureReason.REGISTRY_UNAVAILABLE,
        ))
        owner.checkpoint(Checkpoint(S.CANCELLED))


def save(name: str, data: Path, config: dict) -> None:
    target = out / name
    target.mkdir(parents=True, exist_ok=True)
    (target / "host.json").write_text(host_path(json.dumps(config)) + "\n")
    journal = data / STATE_DIR_NAME / "journal.sqlite3"
    with sqlite3.connect(journal) as db:
        dump = "\n".join(db.iterdump())
    (target / "journal.sql").write_text(host_path(dump) + "\n")
    artifacts = data / STATE_DIR_NAME / "artifacts"
    if artifacts.exists():
        shutil.copytree(artifacts, target / "artifacts", dirs_exist_ok=True)


out.mkdir(parents=True, exist_ok=True)
variants = {}

data = root / "var/lib/dvt"
config = managed(data, public_url="http://dvt.example.com", port=8888,
                 temporary=str(root / "var/tmp/dvt"), backup=str(root / "var/backups/dvt"))
history(data, full=True)
save("managed-http", data, config)
variants["managed-http"] = config

setup = root / "var/lib/dvt-setup"
config = managed(setup, wizard_default="/var/lib/dvt", wizard_host=PUBLIC_IP,
                 wizard_project="dvt-setup", port=8888)
save("wizard-setup", setup, config)
variants["wizard-setup"] = config

wizard = root / "var/lib/dvt-wizard"
intent = {"key": "wizard-intent-1", "request": {
    "kind": "install", "install_dir": str(wizard), "public_urls": [f"http://{PUBLIC_IP}:8080"],
}}
hb.atomic_write(setup / hb.CONTROL / "install-intent.json", json.dumps(intent).encode())
config = managed(wizard, wizard_source=str(setup), wizard_key="wizard-intent-1")
init_container(config, "candidate-init")  # 1.24.0 resume --contained with an intent
history(wizard, full=False)
save("wizard-installed", wizard, config)
variants["wizard-installed"] = config

containerd["on"] = True
tls_data = root / "srv/dvt"
tls = tls_files()
config = bootstrap(
    tls_data, manager=TLS_IMAGES[0], candidate=TLS_IMAGES[1], executor=TLS_IMAGES[2],
    cert=str(tls["cert"]), key=str(tls["key"]), ca=str(tls["ca"]),
    containerd_root=str(containerd_root), port=8443,
)
history(tls_data, full=False)
save("tls", tls_data, config)
variants["tls"] = config
containerd["on"] = False

# Golden docker calls of the 1.24.0 launch(). The journal is moved away, so that
# restore_initial_manager reads none: the tests run as a user that does not own a root journal.
hb.HOST_OS_RELEASE = Path("/run/dvt-host-os")
launches = []
for name, action, container in (
    ("managed-http", "candidate-executor", None),
    ("managed-http", "candidate-maintenance", None),
    ("managed-http", "candidate-executor", "stopped"),
    ("managed-http", "candidate-executor", "running"),
    ("wizard-installed", "candidate-executor", None),
    ("tls", "candidate-executor", None),
    ("tls", "candidate-return-to-source", None),
):
    config = variants[name]
    containerd["on"] = bool(config["containerd_root"])
    operation = "0b7e7c4e-3c55-4f39-8e43-2a1a8f0fd3f1"
    existing.clear()
    if container:
        existing.update({
            "Config": {"Image": config["executor"], "Labels": {
                "dvt.executor.instance": config["instance"],
                "dvt.executor.operation": operation,
            }},
            "State": {"Running": container == "running"},
        })
    state = Path(config["data"]) / STATE_DIR_NAME
    moved = state.with_name(".state-aside")
    state.rename(moved)
    calls.clear()
    try:
        hb.launch(config, operation, action)
    finally:
        moved.rename(state)
    launches.append({
        "host": name, "action": action, "operation": operation, "container": container,
        "docker": [[host_path(arg) for arg in call] for call in calls],
    })
(out / "launch.json").write_text("[\n" + ",\n".join(
    json.dumps({**case, "docker": None})[:-len("null}")] + "[\n  "
    + ",\n  ".join(json.dumps(call) for call in case["docker"]) + "\n]}"
    for case in launches
) + "\n]\n")
shutil.copyfile(tree / "core/operator_contract.py", out / "operator_contract.py")
shutil.rmtree(root)
print("produced", sorted(p.name for p in out.iterdir()))
