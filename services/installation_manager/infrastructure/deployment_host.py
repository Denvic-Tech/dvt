"""Project typed settings onto a resolved, verified release, never a Compose override."""

from __future__ import annotations

import json
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from core.settings_contract import (
    DeploymentConfig,
    HostInterface,
    NetworkSettings,
    ProxyBinding,
    WorkerSettings,
)

from ..host_bootstrap import CONTROL, IMAGE, docker
from .application_host import _env, _healthy
from .staging_artifacts import read_artifact

MIB = 1024**2
NANO = 10**9
WORKER = "task-worker"


class DeploymentError(ValueError):
    """A non-sensitive diagnostic suitable for the operator."""


def _probe(config: dict, checks: list[tuple[str, int]]) -> list[HostInterface]:
    release = read_artifact(Path(config["data"]) / CONTROL / "current-release.json", 256 * 1024)
    image = json.loads(release)["images"]["installation_manager"] if release else config["manager"]
    if not IMAGE.fullmatch(image):
        raise DeploymentError("The installed manager image is not pinned")
    result = docker(
        "run",
        "--rm",
        "--pull=never",
        "--network=host",
        "--read-only",
        "--cap-drop=ALL",
        "--cap-add=NET_BIND_SERVICE",
        "--security-opt=no-new-privileges",
        "--pids-limit=16",
        "--entrypoint=python3",
        image,
        "-I",
        "-c",
        Path(__file__).with_name("host_network_probe.py").read_text(),
        json.dumps(checks),
        timeout=10,
    )
    value = json.loads(result.stdout)
    if value["unavailable"]:
        address, port = value["unavailable"][0]
        raise DeploymentError(f"Host address {address} or port {port} is unavailable")
    return [HostInterface.model_validate(item) for item in value["interfaces"]]


def interfaces(config: dict) -> list[HostInterface]:
    return _probe(config, [])


def _covers(address: str, other: str) -> bool:
    left, right = ip_address(address), ip_address(other)
    return left.version == right.version and (left == right or left.is_unspecified)


def _overlap(left: ProxyBinding, right: ProxyBinding) -> bool:
    return left.port == right.port and (
        _covers(left.address, right.address) or _covers(right.address, left.address)
    )


def validate_network(
    config: dict,
    network: NetworkSettings,
    previous: list[ProxyBinding],
    previous_url: str | None = None,
) -> list[HostInterface]:
    if network.public_urls[0].startswith("http://") and any(
        url.startswith("https://") for url in network.public_urls[1:]
    ):
        raise DeploymentError(
            "Choose an HTTPS primary URL or remove HTTPS aliases. Secure session cookies "
            "cannot be used over HTTP."
        )
    manager = ProxyBinding(address=config["address"], port=config["port"])
    checks = []
    for binding in network.bindings:
        if _overlap(manager, binding):
            raise DeploymentError(f"Port {binding.port} conflicts with the Installation Manager")
        owned = any(_overlap(old, binding) for old in previous)
        checks.append((binding.address, 0 if owned else binding.port))
    detected = _probe(config, checks)
    addresses = {row.address for row in detected}
    for binding in network.bindings:
        if not ip_address(binding.address).is_unspecified and binding.address not in addresses:
            raise DeploymentError(f"{binding.address} is not assigned to a host interface")

    # Bind probes alone cannot see ports forwarded by Docker without a userland proxy.
    ids = docker("ps", "--quiet", "--no-trunc", timeout=5).stdout.split()
    # Do not request environment variables or other private data from unrelated containers.
    fmt = (
        '[{{json (index .Config.Labels "com.docker.compose.project")}},'
        '{{json (index .Config.Labels "com.docker.compose.service")}},'
        "{{json .NetworkSettings.Ports}}]"
    )
    lines = docker("inspect", "--format", fmt, *ids, timeout=10).stdout.splitlines() if ids else []
    for line in lines:
        project_name, service, published = json.loads(line)
        if previous and project_name == config["project"] and service == "proxy":
            continue
        for key, ports in (published or {}).items():
            if not key.endswith("/tcp"):
                continue
            for entry in ports or []:
                other = ProxyBinding(
                    address=entry["HostIp"] or "0.0.0.0", port=int(entry["HostPort"])
                )
                if any(_overlap(other, item) for item in network.bindings):
                    raise DeploymentError(f"Port {other.port} belongs to another container")

    for origin in network.public_urls:
        url = urlsplit(origin)
        if url.hostname in {"0.0.0.0", "::"}:
            raise DeploymentError("A wildcard address cannot be a browser origin")

    def direct(origin, bindings):
        url = urlsplit(origin)
        candidates = {"127.0.0.1", "::1"} if url.hostname == "localhost" else {url.hostname}
        local = candidates.intersection(addresses)
        return (
            url.scheme == "http"
            and local
            and any(
                row.port == (url.port or 80) and _covers(row.address, address)
                for row in bindings
                for address in local
            )
        )

    primary = network.public_urls[0]
    url = urlsplit(primary)
    if (
        url.scheme == "http"
        and (url.hostname in addresses or url.hostname == "localhost")
        and not direct(primary, network.bindings)
        and (not previous or direct(previous_url or primary, previous))
    ):
        raise DeploymentError("Replace the primary direct URL to match a new binding")
    return detected


def project(model: dict, config: DeploymentConfig) -> None:
    """Modify only the supported fields. Replacing the whole list prevents wildcard merging."""
    services = model["services"]
    services["proxy"]["ports"] = [
        {"target": 80, "protocol": "tcp", "host_ip": row.address, "published": str(row.port)}
        for row in config.network.bindings
    ]
    gateway = services["gateway"]["environment"]
    origins = ";".join(config.network.public_urls)
    if gateway.get("GATEWAY_ORIGINS") != origins:
        secure = any(url.startswith("https://") for url in config.network.public_urls)
        gateway["GATEWAY_COOKIE_SECURE"] = "true" if secure else "false"
    gateway["GATEWAY_ORIGINS"] = origins

    worker = services[WORKER]
    limits = config.workers
    deploy = worker.setdefault("deploy", {})
    deploy["replicas"] = limits.count
    # Docker rejects inconsistent service and deploy limits. Set just one representation.
    for key in ("cpus", "mem_limit", "scale"):
        worker.pop(key, None)
    resources = deploy.setdefault("resources", {})
    hard = resources.setdefault("limits", {})
    if limits.cpu_limit is None:
        hard.pop("cpus", None)
    else:
        hard["cpus"] = str(limits.cpu_limit)
    if limits.memory_mib is None:
        hard.pop("memory", None)
    else:
        hard["memory"] = str(limits.memory_mib * MIB)
    if not hard:
        resources.pop("limits")
    if not resources:
        deploy.pop("resources")


def _workers(count: int, nano: int, memory: int) -> WorkerSettings:
    if memory % MIB:
        raise DeploymentError("The current memory limit is not a whole number of MiB")
    return WorkerSettings(
        count=count, cpu_limit=nano / NANO or None, memory_mib=memory // MIB or None
    )


def _network(bindings: list[ProxyBinding], origins: str) -> NetworkSettings:
    return NetworkSettings(
        bindings=sorted(bindings, key=lambda row: (row.address, row.port)),
        public_urls=[origin.strip() for origin in origins.split(";") if origin.strip()],
    )


def resolved(model: dict) -> DeploymentConfig:
    services = model["services"]
    ports = services["proxy"]["ports"]
    if any(int(row["target"]) != 80 or row.get("protocol", "tcp") != "tcp" for row in ports):
        raise DeploymentError("Only HTTP proxy bindings are supported")
    bindings = [
        ProxyBinding(address=row.get("host_ip") or "0.0.0.0", port=int(row["published"]))
        for row in ports
    ]
    worker = services[WORKER]
    deploy = worker.get("deploy", {})
    limits = deploy.get("resources", {}).get("limits", {})
    return DeploymentConfig(
        network=_network(bindings, services["gateway"]["environment"]["GATEWAY_ORIGINS"]),
        workers=_workers(
            int(deploy.get("replicas", worker.get("scale", 1))),
            round(float(limits.get("cpus", worker.get("cpus", 0))) * NANO),
            int(limits.get("memory", worker.get("mem_limit", 0))),
        ),
    )


def observed(roles: dict) -> DeploymentConfig:
    (proxy,) = roles["proxy"]
    (gateway,) = roles["gateway"]
    workers = roles[WORKER]
    if not all(_healthy(item) for item in [proxy, gateway, *workers]):
        raise DeploymentError("The proxy, Gateway and workers must be healthy")
    ports = proxy["NetworkSettings"]["Ports"]
    if {key for key, values in ports.items() if values} != {"80/tcp"}:
        raise DeploymentError("The running proxy has unexpected published ports")
    bindings = [
        ProxyBinding(address=row["HostIp"] or "0.0.0.0", port=int(row["HostPort"]))
        for row in ports["80/tcp"]
    ]
    limits = {(row["HostConfig"]["NanoCpus"], row["HostConfig"]["Memory"]) for row in workers}
    if len(limits) != 1:
        raise DeploymentError("The current workers have inconsistent resource limits")
    return DeploymentConfig(
        network=_network(bindings, _env(gateway)["GATEWAY_ORIGINS"]),
        workers=_workers(len(workers), *limits.pop()),
    )


def equivalent(left: DeploymentConfig, right: DeploymentConfig) -> bool:
    return (
        left.workers == right.workers
        and left.network.public_urls == right.network.public_urls
        and sorted((b.address, b.port) for b in left.network.bindings)
        == sorted((b.address, b.port) for b in right.network.bindings)
    )
