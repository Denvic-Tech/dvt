import pytest

from core.security import derive_legacy_auth_secret
from services.installation_manager.domain.models import InstallConfig
from services.installation_manager.domain.services import (
    AUTH_SECRET_FIELDS,
    check_ai_mcp_for_release,
    parse_bool_value,
    parse_compose_services,
    parse_env_file,
    populate_install_auth_secrets,
    render_env_file,
    resolve_auth_secrets,
    select_services,
)

OLD_COMPOSE = """
services:
  gateway: {image: gateway}
  proxy: {image: proxy}
  dvt-ai-mcp: {image: dvt-ai-mcp, profiles: [ai-mcp]}
"""
NEW_COMPOSE = """
services:
  gateway: {image: gateway}
  proxy: {image: proxy}
"""


def test_auth_secrets_are_generated_independently() -> None:
    resolved = resolve_auth_secrets({})

    assert set(resolved) == {env_name for _, env_name in AUTH_SECRET_FIELDS}
    assert all(len(value) >= 32 for value in resolved.values())
    assert len(set(resolved.values())) == len(AUTH_SECRET_FIELDS)


def test_auth_secrets_are_derived_stably_from_legacy_fernet_key() -> None:
    fernet_key = "Y8RFpaIxSaAFNsB352tpLXl5znUw5anEKIZgclOezak="
    resolved = resolve_auth_secrets({"DVT_FERNET_KEY": fernet_key})

    assert resolved == {
        env_name: derive_legacy_auth_secret(fernet_key, env_name.removeprefix("DVT_"))
        for _, env_name in AUTH_SECRET_FIELDS
    }
    assert len(set(resolved.values())) == len(AUTH_SECRET_FIELDS)


def test_install_auth_secrets_preserve_existing_values() -> None:
    existing = {
        env_name: f"existing-{index}-" + "x" * 32
        for index, (_, env_name) in enumerate(AUTH_SECRET_FIELDS)
    }
    cfg = InstallConfig()

    populate_install_auth_secrets(cfg, existing)

    for field_name, env_name in AUTH_SECRET_FIELDS:
        assert getattr(cfg, field_name) == existing[env_name]


def test_render_env_file_includes_celery_visibility_timeout() -> None:
    cfg = InstallConfig()
    populate_install_auth_secrets(cfg, {})
    content = render_env_file(cfg)

    parsed = parse_env_file(content)
    assert parsed["DVT_CELERY_VISIBILITY_TIMEOUT_SEC"] == "28800"
    assert parsed["DVT_AI_MCP_ENABLED"] == "false"
    assert all(parsed[env_name] for _, env_name in AUTH_SECRET_FIELDS)


def test_render_env_file_writes_mcp_flag_without_profile_or_secret() -> None:
    parsed = parse_env_file(render_env_file(InstallConfig(ai_mcp_enabled=True)))

    assert parsed["DVT_AI_MCP_ENABLED"] == "true"
    assert "COMPOSE_PROFILES" not in parsed
    assert "DVT_AI_MCP_INTERNAL_SECRET" not in parsed


def test_select_services_drops_targets_the_release_does_not_define() -> None:
    services = parse_compose_services(NEW_COMPOSE)

    assert select_services(["gateway", "dvt-ai-mcp", "proxy"], services, "ai-mcp") == [
        "gateway",
        "proxy",
    ]


def test_select_services_follows_saved_profiles_of_older_release() -> None:
    services = parse_compose_services(OLD_COMPOSE)

    assert select_services(["gateway", "dvt-ai-mcp"], services, "") == ["gateway"]
    assert select_services(["gateway"], services, "debug, ai-mcp") == ["gateway", "dvt-ai-mcp"]


def test_parse_compose_services_lets_later_files_set_profiles() -> None:
    services = parse_compose_services(
        NEW_COMPOSE, "services:\n  proxy: {profiles: [edge]}\n  ui: {image: ui}\n"
    )

    assert services == {
        "gateway": frozenset(),
        "proxy": frozenset({"edge"}),
        "ui": frozenset(),
    }


def test_mcp_check_only_concerns_enabled_mcp_on_older_release() -> None:
    saved = {"COMPOSE_PROFILES": "ai-mcp", "DVT_AI_MCP_INTERNAL_SECRET": "x" * 32}
    check_ai_mcp_for_release(parse_compose_services(NEW_COMPOSE), {}, enabled=True)
    check_ai_mcp_for_release(parse_compose_services(OLD_COMPOSE), {}, enabled=False)
    check_ai_mcp_for_release(parse_compose_services(OLD_COMPOSE), saved, enabled=True)
    for missing in ("COMPOSE_PROFILES", "DVT_AI_MCP_INTERNAL_SECRET"):
        with pytest.raises(ValueError):
            check_ai_mcp_for_release(
                parse_compose_services(OLD_COMPOSE), {**saved, missing: ""}, enabled=True
            )


def test_parse_bool_value_defaults_to_disabled_and_rejects_unknown_value() -> None:
    assert parse_bool_value(None) is False
    assert parse_bool_value("") is False
    assert parse_bool_value("ON") is True
    with pytest.raises(ValueError, match="DVT_AI_MCP_ENABLED"):
        parse_bool_value("sometimes")

