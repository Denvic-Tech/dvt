import io
import json
from types import SimpleNamespace

import pytest

from services.installation_manager.infrastructure import application_host
from services.installation_manager.infrastructure.application_host import (
    ApplyError,
    ComposeApplicationHost,
)

DIGEST = "sha256:" + "1" * 64
OTHER_DIGEST = "sha256:" + "2" * 64
LOCAL_MANAGER = f"dvt/installation_manager@{DIGEST}"
REGISTRY_MANAGER = f"cr.distribution.denvic.tech/dvt/installation_manager@{DIGEST}"
TARGET_MANAGER = f"cr.distribution.denvic.tech/dvt/installation_manager@{OTHER_DIGEST}"


@pytest.mark.parametrize(
    ("source", "repo_digest", "accepted"),
    [
        (LOCAL_MANAGER, "docker.io/" + LOCAL_MANAGER, True),
        (REGISTRY_MANAGER, REGISTRY_MANAGER, True),
        (LOCAL_MANAGER, f"docker.io/dvt/installation_manager@{OTHER_DIGEST}", False),
        (LOCAL_MANAGER, f"docker.io/other/installation_manager@{DIGEST}", False),
    ],
)
def test_observed_manager_matches_repository_and_digest(
    monkeypatch, tmp_path, source, repo_digest, accepted,
):
    running = {
        "Image": "running-image-id",
        "Config": {
            "Labels": {
                "com.docker.compose.project": "dvt",
                "com.docker.compose.service": "installation_manager",
                "com.docker.compose.oneoff": "False",
            },
        },
    }

    def docker(command, action, *_args, **_kwargs):
        payload = {
            ("container", "ls"): "manager-container-id",
            ("container", "inspect"): json.dumps([running]),
            ("image", "inspect"): json.dumps([{"RepoDigests": [repo_digest]}]),
        }[command, action]
        return SimpleNamespace(stdout=payload)

    monkeypatch.setattr(application_host, "docker", docker)
    monkeypatch.setattr(application_host, "StagingDocker", lambda *_: SimpleNamespace())
    host = ComposeApplicationHost(
        {"project": "dvt", "manager": source, "candidate": TARGET_MANAGER},
        tmp_path,
        {"services": {"installation_manager": {}}},
        {
            "platform": "linux/amd64",
            "services": {"installation_manager": TARGET_MANAGER},
            "observed_images": {"installation_manager": source},
        },
        None,
    )

    if accepted:
        assert host.containers() == {"installation_manager": [running]}
    else:
        with pytest.raises(ApplyError, match="outside the staged images"):
            host.containers()


def _host(monkeypatch, tmp_path, *, model_roles, planned_roles, profiles=(), retire=()):
    monkeypatch.setattr(application_host, "StagingDocker", lambda *_: SimpleNamespace())
    return ComposeApplicationHost(
        {"project": "dvt", "data": "/var/lib/dvt"},
        tmp_path,
        {"services": {role: {} for role in model_roles}},
        {
            "platform": "linux/amd64",
            "services": dict.fromkeys(planned_roles, TARGET_MANAGER),
            "observed_images": {},
            "profiles": list(profiles),
            "retire": list(retire),
        },
        None,
    )


class _Response:
    def __init__(self, status, body=b"", content_type="application/json"):
        self.status, self.body = status, body
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, _limit):
        return self.body


def _serve_mcp(monkeypatch, code, body):
    def open_(request, timeout):
        url = request if isinstance(request, str) else request.full_url
        if url.endswith("/api/health"):
            return _Response(200, b'{"status": "ok"}')
        if url.endswith("/mcp"):
            if code == 200:
                return _Response(200, b"{}")
            raise application_host.urllib.error.HTTPError(
                url, code, "test", {}, io.BytesIO(json.dumps(body).encode())
            )
        return _Response(200, b"<html></html>", "text/html")

    monkeypatch.setattr(
        application_host.urllib.request, "build_opener",
        lambda *_: SimpleNamespace(open=open_),
    )


BASE_ROLES = ("gateway", "proxy", "installation_manager")
AUTH_INVALID = (401, {"error": {"code": "AUTH_INVALID"}})
MCP_DISABLED = (503, {"error": {"code": "AI_MCP_DISABLED"}})
NOT_FOUND = (404, {"detail": "Not Found"})
SYSTEM_UPDATING = (503, {"name": "SYSTEM_UPDATING", "code": "SYSTEM_UPDATING"})
OTHER_AUTH = (401, {"error": {"code": "AUTH_REQUIRED"}})
REDIRECT = (302, {})
OPEN = (200, {})


@pytest.mark.parametrize(
    ("layout", "answer", "ready"),
    [
        # The Gateway serves /mcp whether the runtime switch is on or off.
        ("gateway", AUTH_INVALID, True),
        ("gateway", MCP_DISABLED, True),
        ("gateway", NOT_FOUND, False),
        # During an update the Gateway answers /mcp with its update answer.
        ("gateway", SYSTEM_UPDATING, True),
        ("gateway", OTHER_AUTH, False),
        ("gateway", REDIRECT, False),
        ("gateway", OPEN, False),
        # A release with the MCP container keeps its rule: the container answers when planned,
        # and the proxy finds nothing otherwise.
        ("container_on", AUTH_INVALID, True),
        ("container_on", MCP_DISABLED, False),
        ("container_on", NOT_FOUND, False),
        ("container_off", NOT_FOUND, True),
        ("container_off", AUTH_INVALID, False),
        ("container_off", MCP_DISABLED, False),
        ("container_off", SYSTEM_UPDATING, False),
    ],
)
def test_public_readiness_follows_the_signed_layout(monkeypatch, tmp_path, layout, answer, ready):
    model = BASE_ROLES if layout == "gateway" else (*BASE_ROLES, "dvt-ai-mcp")
    planned = (*BASE_ROLES, "dvt-ai-mcp") if layout == "container_on" else BASE_ROLES
    host = _host(monkeypatch, tmp_path, model_roles=model, planned_roles=planned)
    _serve_mcp(monkeypatch, *answer)

    assert host._public_ready(None, "http://127.0.0.1:14080") is ready


@pytest.mark.parametrize("running", [False, True])
def test_update_removes_the_stopped_mcp_container_of_the_earlier_release(
    monkeypatch, tmp_path, running,
):
    host = _host(
        monkeypatch, tmp_path, model_roles=BASE_ROLES, planned_roles=BASE_ROLES,
        retire=("dvt-ai-mcp",),
    )
    old = {
        "Id": "old-mcp-container",
        "State": {"Running": running},
        "HostConfig": {"RestartPolicy": {"Name": "no"}},
    }
    monkeypatch.setattr(host, "containers", lambda: {"dvt-ai-mcp": [old]})
    calls = []
    monkeypatch.setattr(application_host, "docker", lambda *args, **_: calls.append(args))

    if running:
        with pytest.raises(ApplyError, match="approved for retirement is active"):
            host.retire_stopped_services()
        assert calls == []
    else:
        host.retire_stopped_services()
        assert calls == [("container", "rm", "old-mcp-container")]


@pytest.mark.parametrize("profiles", [(), ("ai-mcp",)])
def test_full_start_removes_orphans_and_keeps_the_planned_profiles(monkeypatch, tmp_path, profiles):
    # () is a Gateway-layout target; ("ai-mcp",) is a return to a release with the container.
    host = _host(
        monkeypatch, tmp_path, model_roles=BASE_ROLES, planned_roles=BASE_ROLES, profiles=profiles,
    )
    calls = []

    def docker(*args, **_):
        calls.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(application_host, "docker", docker)

    assert host.up() is True
    (args,) = calls
    assert args[args.index("up"):][-1] == "--remove-orphans"
    assert [args[i + 1] for i, arg in enumerate(args) if arg == "--profile"] == list(profiles)


def test_return_to_a_container_release_restores_its_mcp_service(monkeypatch, tmp_path):
    # Restore builds the host from the committed source Compose and current-release.json.
    roles = (*BASE_ROLES, "dvt-ai-mcp")
    host = _host(
        monkeypatch, tmp_path, model_roles=roles, planned_roles=roles, profiles=("ai-mcp",),
    )
    calls = []
    monkeypatch.setattr(
        application_host, "docker",
        lambda *args, **_: calls.append(args) or SimpleNamespace(returncode=0),
    )
    assert host.up() is True
    assert calls[0][calls[0].index("--profile"):][:2] == ("--profile", "ai-mcp")
    # Until the MCP container runs again the application is not ready.
    monkeypatch.setattr(host, "containers", lambda: {role: [] for role in BASE_ROLES})
    assert host.app_ready("pg", None, None, "http://127.0.0.1:14080", 1) is False
    # The Gateway answer of a later release does not satisfy the restored release.
    _serve_mcp(monkeypatch, *MCP_DISABLED)
    assert host._public_ready(None, "http://127.0.0.1:14080") is False
    _serve_mcp(monkeypatch, *AUTH_INVALID)
    assert host._public_ready(None, "http://127.0.0.1:14080") is True
