from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.gateway.routes.internal.ai_mcp import auth
from services.gateway.routes.internal.ai_mcp.auth import MCPPrincipal, authenticate_mcp_token
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError

from src.modules.ai_mcp_access.domain import (
    ExpiredMCPTokenError,
    InvalidMCPTokenError,
    RevokedMCPTokenError,
)

TOKEN = SimpleNamespace(id="token", user_id="user")


def _authenticate(monkeypatch, outcome) -> list[str]:
    """Replace the token use case: `outcome` is the token to return or the error to raise."""
    seen: list[str] = []

    class FakeAuthenticate:
        def __init__(self, repository) -> None:
            pass

        async def execute(self, *, raw_token: str):
            seen.append(raw_token)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(auth, "AuthenticateMCPToken", FakeAuthenticate)
    return seen


def _session(user) -> AsyncMock:
    session = AsyncMock()
    session.get.return_value = user
    return session


def _user(*, is_verified: bool = True, is_active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id="user", role="user", is_verified=is_verified, is_active=is_active)


@pytest.mark.asyncio
async def test_a_valid_token_resolves_to_its_user_and_token(monkeypatch) -> None:
    seen = _authenticate(monkeypatch, TOKEN)
    user = _user()

    principal = await authenticate_mcp_token(_session(user), "dvt_raw")

    assert principal == MCPPrincipal(user=user, token=TOKEN)
    assert seen == ["dvt_raw"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ExpiredMCPTokenError(), "TOKEN_EXPIRED"),
        (RevokedMCPTokenError(), "TOKEN_REVOKED"),
        (InvalidMCPTokenError(), "AUTH_INVALID"),
    ],
)
async def test_a_rejected_token_maps_to_its_error_code(monkeypatch, error, code) -> None:
    _authenticate(monkeypatch, error)

    with pytest.raises(AIMCPHTTPError) as raised:
        await authenticate_mcp_token(_session(_user()), "dvt_raw")

    assert raised.value.status_code == 401
    assert raised.value.detail["code"] == code


@pytest.mark.asyncio
async def test_an_empty_token_is_rejected_without_a_lookup(monkeypatch) -> None:
    seen = _authenticate(monkeypatch, TOKEN)

    with pytest.raises(AIMCPHTTPError) as raised:
        await authenticate_mcp_token(_session(_user()), "")

    assert raised.value.status_code == 401
    assert raised.value.detail["code"] == "AUTH_INVALID"
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user",
    [None, _user(is_verified=False), _user(is_active=False)],
    ids=["missing", "unverified", "inactive"],
)
async def test_a_token_of_an_unusable_user_is_rejected(monkeypatch, user) -> None:
    _authenticate(monkeypatch, TOKEN)

    with pytest.raises(AIMCPHTTPError) as raised:
        await authenticate_mcp_token(_session(user), "dvt_raw")

    assert raised.value.status_code == 401
    assert raised.value.detail["code"] == "AUTH_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["unknown", "master_forms_only"])
async def test_existing_mcp_token_rechecks_current_module_grant(monkeypatch, role) -> None:
    _authenticate(monkeypatch, TOKEN)
    user = _user()
    user.role = role
    with pytest.raises(AIMCPHTTPError) as raised:
        await authenticate_mcp_token(_session(user), "dvt_raw")
    assert raised.value.status_code == 403
