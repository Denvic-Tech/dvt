from __future__ import annotations

import pytest

import config


def test_dialect_overrides_read_only_known_dialect_suffixes(monkeypatch) -> None:
    monkeypatch.setenv("DB_WRITE_WORKERS_POSTGRESQL", "2")
    monkeypatch.setenv("DB_WRITE_WORKERS_CLICKHOUSE", "12")
    monkeypatch.setenv("DB_WRITE_WORKERS_POSTGRES", "5")  # not a table key: ignored
    monkeypatch.setenv("DB_WRITE_WORKERS_MSSQL", "")  # empty: no override

    overrides = config._get_dialect_positive_int_envs("DB_WRITE_WORKERS_")

    assert overrides == {"postgresql": 2, "clickhouse": 12}


@pytest.mark.parametrize("value", ["0", "-1"])
def test_dialect_overrides_reject_non_positive_values(monkeypatch, value) -> None:
    monkeypatch.setenv("DB_READ_CONCURRENCY_MSSQL", value)

    with pytest.raises(ValueError, match="DB_READ_CONCURRENCY_MSSQL"):
        config._get_dialect_positive_int_envs("DB_READ_CONCURRENCY_")


_TEMPLATE = "https://downloads.invalid/releases/dvt-{minor}/dvt-skills.zip"


def _skills_fetch(monkeypatch, *, url: str, mcp: bool = True) -> None:
    monkeypatch.setattr(config.AI_MCP, "ENABLED", mcp)
    monkeypatch.setattr(config.AI_MCP, "SKILLS_FETCH_URL", url)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.24.0", "https://downloads.invalid/releases/dvt-1.24/dvt-skills.zip"),
        ("1.25.0rc1", "https://downloads.invalid/releases/dvt-1.25/dvt-skills.zip"),
        ("1.25.0.dev3", "https://downloads.invalid/releases/dvt-1.25/dvt-skills.zip"),
        ("2.0", "https://downloads.invalid/releases/dvt-2.0/dvt-skills.zip"),
    ],
)
def test_skills_fetch_url_replaces_the_minor_placeholder(monkeypatch, version, expected) -> None:
    _skills_fetch(monkeypatch, url=_TEMPLATE)

    assert config.AI_MCP.skills_fetch_url(version) == expected


def test_skills_fetch_url_without_placeholder_is_used_as_is(monkeypatch) -> None:
    _skills_fetch(monkeypatch, url="https://mirror.invalid/dvt-skills.zip")

    assert config.AI_MCP.skills_fetch_url("1.24.0") == "https://mirror.invalid/dvt-skills.zip"


def test_skills_fetch_url_is_empty_without_an_address(monkeypatch) -> None:
    _skills_fetch(monkeypatch, url="")

    assert config.AI_MCP.skills_fetch_url("1.24.0") == ""


def test_skills_fetch_url_defaults_to_the_running_version(monkeypatch) -> None:
    _skills_fetch(monkeypatch, url=_TEMPLATE)
    monkeypatch.setattr(config.APP, "VERSION", "1.26.0rc2")

    assert config.AI_MCP.skills_fetch_url() == (
        "https://downloads.invalid/releases/dvt-1.26/dvt-skills.zip"
    )


@pytest.mark.parametrize("mcp", [True, False])
@pytest.mark.parametrize(
    "url",
    ["ftp://downloads.invalid/dvt-skills.zip", "file:///tmp/dvt-skills.zip", "dvt-skills.zip"],
)
def test_validation_rejects_a_fetch_address_that_is_not_http(monkeypatch, url, mcp) -> None:
    # The switches are runtime settings, so a configured address is checked at every start.
    _skills_fetch(monkeypatch, url=url, mcp=mcp)

    with pytest.raises(RuntimeError, match="DVT_AI_MCP_SKILLS_FETCH_URL"):
        config.AI_MCP.validate()


def test_validation_accepts_no_fetch_address(monkeypatch) -> None:
    _skills_fetch(monkeypatch, url="")

    config.AI_MCP.validate()


def test_validation_accepts_http_and_https_addresses(monkeypatch) -> None:
    for url in (_TEMPLATE, "http://mirror.invalid:8080/dvt-{minor}/dvt-skills.zip"):
        _skills_fetch(monkeypatch, url=url)
        config.AI_MCP.validate()
