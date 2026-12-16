import json
from types import SimpleNamespace

import pytest

from core.settings_contract import DeploymentConfig, HostInterface, NetworkSettings, ProxyBinding

from services.installation_manager.infrastructure import deployment_host as host


def network(address="127.0.0.1", port=81, origin="https://public.example"):
    return NetworkSettings(
        bindings=[ProxyBinding(address=address, port=port)], public_urls=[origin]
    )


def test_projection_replaces_entire_port_list_and_removes_only_supported_limits():
    services = {
        "gateway": {
            "environment": {"GATEWAY_ORIGINS": "https://before", "GATEWAY_COOKIE_SECURE": "true"}
        },
        "proxy": {"ports": [{"target": 80, "published": "80"}]},
        "task-worker": {
            "environment": {"CELERY_WORKER_MAX_TASKS_PER_CHILD": "7"},
            "cpus": 4,
            "mem_limit": "1g",
            "deploy": {"resources": {"limits": {"cpus": 4, "memory": "2g", "pids": 40}}},
        },
        "installation_manager": {"ports": [{"published": "8888"}]},
    }
    model = {"services": services}
    config = DeploymentConfig.model_validate(
        {
            "network": {
                "bindings": [{"address": "127.0.0.1", "port": 81}, {"address": "::1", "port": 81}],
                "public_urls": ["http://localhost:81"],
            },
            "workers": {"count": 4, "cpu_limit": 1.5, "memory_mib": 123},
        }
    )
    host.project(model, config)
    assert host.equivalent(config, host.resolved(model))
    assert services["gateway"]["environment"]["GATEWAY_COOKIE_SECURE"] == "false"
    assert [p["host_ip"] for p in services["proxy"]["ports"]] == ["127.0.0.1", "::1"]
    assert services["task-worker"]["deploy"]["resources"]["limits"]["memory"] == str(123 * 1024**2)
    assert services["task-worker"]["environment"] == {"CELERY_WORKER_MAX_TASKS_PER_CHILD": "7"}
    assert services["installation_manager"]["ports"] == [{"published": "8888"}]
    config.workers.memory_mib = None
    config.workers.cpu_limit = None
    host.project(model, config)
    assert host.equivalent(config, host.resolved(model))
    assert services["task-worker"]["deploy"]["resources"]["limits"] == {"pids": 40}


def test_network_conflicts_reuse_and_direct_origin_validation(monkeypatch):
    config = {"address": "127.0.0.1", "port": 8888, "project": "dvt"}
    previous = [ProxyBinding(address="0.0.0.0", port=81)]
    checked = []

    def probe(_config, checks):
        checked.extend(checks)
        return [HostInterface(name="lo", address="127.0.0.1")]

    monkeypatch.setattr(host, "_probe", probe)
    publications = [["dvt", "proxy", {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "81"}]}]]

    def docker(*args, **kwargs):
        return SimpleNamespace(
            stdout="abc" if args[0] == "ps" else "\n".join(map(json.dumps, publications))
        )

    monkeypatch.setattr(host, "docker", docker)
    host.validate_network(config, network(), previous)
    assert checked == [("127.0.0.1", 0)]
    with pytest.raises(host.DeploymentError, match="Installation Manager"):
        host.validate_network(config, network(port=8888), previous)
    with pytest.raises(host.DeploymentError, match="another container"):
        host.validate_network(config, network(), [])
    with pytest.raises(host.DeploymentError, match="not assigned"):
        host.validate_network(config, network(address="1.2.3.4"), previous)
    with pytest.raises(host.DeploymentError, match="primary direct URL"):
        host.validate_network(config, network(port=82, origin="http://127.0.0.1:81"), previous)
    host.validate_network(config, network(port=82), previous)
    assert checked[-1] == ("127.0.0.1", 82)
    publications.append(["other", "proxy", {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "82"}]}])
    with pytest.raises(host.DeploymentError, match="another container"):
        host.validate_network(config, network(port=82), previous)


def test_http_primary_with_https_alias_cannot_be_confirmed_with_secure_cookies():
    mixed = network(origin="http://direct.example")
    mixed.public_urls.append("https://alias.example")
    with pytest.raises(host.DeploymentError, match="HTTPS primary"):
        host.validate_network({}, mixed, [])
