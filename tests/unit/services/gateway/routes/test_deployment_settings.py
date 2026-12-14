from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.gateway.routes.installation import settings
from services.gateway.update_runtime import operator

from src.modules.user.infra.fastapi import dependencies

ORIGIN = "https://dvt.example.com"
HEADERS = {"Origin": ORIGIN, "X-DVT-CSRF": "1"}
ROOT = "/installation/settings"
NETWORK = {"bindings": [{"address": "127.0.0.1", "port": 80}], "public_urls": [ORIGIN]}
CONFIG = {"network": NETWORK, "workers": {"count": 4}}


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    app.include_router(settings.router)
    user = SimpleNamespace(role="superadmin", is_active=True, is_verified=True, id="actor")
    app.dependency_overrides[dependencies.usrak_get_user_access_only] = lambda: user
    monkeypatch.setattr(operator.config.GATEWAY, "GATEWAY_ORIGINS", [ORIGIN])
    bridge = AsyncMock()
    monkeypatch.setattr(settings, "operator_request", bridge)
    return TestClient(app), user, bridge


def test_only_superadmin_can_read_or_change_settings(api):
    client, user, bridge = api
    body = {"revision": "1", "network": NETWORK}
    for role in ["user", "admin"]:
        user.role = role
        assert client.get(ROOT).status_code == 403
        assert client.post(ROOT + "/preview", json=body, headers=HEADERS).status_code == 403
    user.role = "superadmin"
    for headers in [{"Origin": ORIGIN}, {**HEADERS, "Origin": "https://other.example"}]:
        assert client.post(ROOT + "/preview", json=body, headers=headers).status_code == 403
    assert client.post(ROOT + "/apply", json=body, headers=HEADERS).status_code == 422
    bridge.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {},
        CONFIG,
        {"workers": {"count": 0}},
        {"workers": {"count": True}},
        {"workers": {"count": 2, "memory_mib": 0}},
        {"workers": {"count": 2, "cpu_limit": -1}},
        {"workers": {"count": 2, "CELERY_WORKER_MAX_TASKS_PER_CHILD": 3}},
        {"network": {**NETWORK, "bindings": []}},
        {"network": {**NETWORK, "public_urls": ["https://user:pass@dvt.example"]}},
        {"network": {**NETWORK, "bindings": [{"address": "localhost", "port": 80}]}},
        {"network": {**NETWORK, "bindings": [{"address": "10.0.0.1", "port": 65536}]}},
        {
            "network": {
                **NETWORK,
                "bindings": [
                    {"address": "0.0.0.0", "port": 80},
                    {"address": "192.168.0.2", "port": 80},
                ],
            }
        },
        {
            "network": {
                **NETWORK,
                "bindings": [
                    {"address": "::1", "port": 80},
                    {"address": "::01", "port": 80},
                ],
            }
        },
    ],
)
def test_refuse_ambiguous_invalid_or_unknown_changes_before_forwarding(api, change):
    client, _, bridge = api
    response = client.post(ROOT + "/preview", json={"revision": "a", **change}, headers=HEADERS)
    assert response.status_code == 422
    bridge.assert_not_called()


def test_facade_keeps_actor_origin_and_operation_key_under_gateway_control(api):
    client, _, bridge = api
    key, op_id = str(uuid4()), str(uuid4())
    state = {"config": CONFIG, "revision": "current", "interfaces": [], "ignored": "sensitive"}
    bridge.return_value = httpx.Response(200, json=state)
    assert "ignored" not in client.get(ROOT).json()
    headers = {
        **HEADERS,
        "Idempotency-Key": key,
        "X-DVT-Actor": "spoof",
        "X-DVT-Access-Origin": "https://spoof.example",
    }
    network = {
        **NETWORK,
        "bindings": [
            {"address": "127.0.0.1", "port": 80},
            {"address": "192.168.1.1", "port": 80},
        ],
    }
    body = {"revision": "current", "network": network}
    op = {
        "id": op_id,
        "group": "network",
        "actor": "actor",
        "created_at": "2026-01-01T00:00:00Z",
        "stage": "applying",
        "before": CONFIG,
        "after": {**CONFIG, "network": network},
    }
    bridge.return_value = httpx.Response(202, json=op)
    assert client.post(ROOT + "/apply", json=body, headers=headers).status_code == 202
    assert bridge.await_args.args == ("POST", "/api/operator/deployment-settings/apply")
    assert bridge.await_args.kwargs["headers"] == {"Idempotency-Key": key, "X-DVT-Actor": "actor"}
    response = client.post(f"{ROOT}/{op_id}/confirm", headers=headers, json={})
    assert response.status_code == 200
    assert bridge.await_args.kwargs["headers"] == {
        "X-DVT-Actor": "actor",
        "X-DVT-Access-Origin": ORIGIN,
    }
    bridge.return_value = httpx.Response(200, text="untrusted manager detail")
    result = client.get(ROOT)
    assert result.status_code == 502 and "untrusted" not in result.text
