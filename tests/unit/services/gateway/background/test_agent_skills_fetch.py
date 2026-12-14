import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from services.gateway.background import agent_skills_fetch as module
from services.gateway.deps import ai_mcp as ai_mcp_deps

from src.modules.agent_skills.domain import (
    SkillBundleRefreshOutcome,
    SkillBundleRefreshResult,
    SkillSource,
    StoredSkillBundle,
)
from src.modules.agent_skills.infra import SQLSkillBundleRepository
from src.modules.app_settings.public.dvt_app_settings import AIMCPSettings

ADDRESS = "https://downloads.invalid/releases/dvt-1.24/dvt-skills.zip"
START = 1000.0
FIRST_DELAY = 30.0

OFF = AIMCPSettings(enabled=False)
ON = AIMCPSettings(enabled=True, skills_fetch_enabled=True, skills_fetch_interval_sec=3600)
FETCH_OFF = AIMCPSettings(enabled=True, skills_fetch_enabled=False)


class _SessionContext:
    def __init__(self, session) -> None:
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc_info) -> None:
        return None


class _FakeSession:
    def __init__(self) -> None:
        self.commit = AsyncMock()


def _result(outcome: SkillBundleRefreshOutcome) -> SkillBundleRefreshResult:
    return SkillBundleRefreshResult(
        outcome=outcome,
        address=ADDRESS,
        checked_at=datetime(2026, 12, 4, tzinfo=UTC),
        detail=f"{outcome.value} detail",
    )


class _ScriptedRefresh:
    """Each `execute` takes the next step: a result to return or an exception to raise."""

    def __init__(self, *steps, clock=None) -> None:
        self.steps = list(steps)
        self.calls = 0
        self.clock = clock
        self.checked_at: list[float] = []
        """Seconds after the loop started at which each check ran."""

    def build(self, session, *, address, fetcher):
        assert address == ADDRESS
        script = self

        class _Refresh:
            async def execute(self):
                script.calls += 1
                if script.clock is not None:
                    script.checked_at.append(script.clock.now - START)
                step = script.steps.pop(0) if script.steps else _result(
                    SkillBundleRefreshOutcome.UNCHANGED
                )
                if isinstance(step, Exception):
                    raise step
                return step

        return _Refresh()


class _Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


class _Stop(Exception):
    pass


def _settings_over_time(clock: _Clock, *timeline):
    """A settings reader: `timeline` is (seconds after start, settings or an exception) pairs."""

    async def read() -> AIMCPSettings:
        current = None
        for since, value in timeline:
            if clock.now - START >= since:
                current = value
        if isinstance(current, Exception):
            raise current
        return current

    return read


async def _run(loop: module.AgentSkillsFetchLoop, clock: _Clock, *, until: float) -> None:
    """Run the loop with a fake sleep that advances the clock, until `until` seconds passed."""

    async def fake_sleep(delay: float) -> None:
        assert 0 < delay <= module.TICK_SEC
        clock.now += delay
        if clock.now - START >= until:
            raise _Stop

    loop.sleep = fake_sleep
    with pytest.raises(_Stop):
        await loop.run()


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    monkeypatch.setattr(module.config.AI_MCP, "SKILLS_FETCH_URL", ADDRESS)
    monkeypatch.setattr(module, "INTERVAL_JITTER", 0.0)
    return _Clock()


def _loop(clock: _Clock, reader, session_factory=None, **kwargs) -> module.AgentSkillsFetchLoop:
    return module.AgentSkillsFetchLoop(
        state=module.AgentSkillsFetchState(),
        session_factory=session_factory or (lambda: _SessionContext(_FakeSession())),
        clock=clock,
        settings_reader=reader,
        first_delay_sec=FIRST_DELAY,
        **kwargs,
    )


def _count_removals(monkeypatch) -> list[None]:
    """Count removals while still removing the stored bundle."""
    calls: list[None] = []
    remove = module.remove_fetched_bundle

    async def counting(session_factory):
        calls.append(None)
        return await remove(session_factory)

    monkeypatch.setattr(module, "remove_fetched_bundle", counting)
    return calls


async def _store_bundles(session) -> None:
    repository = SQLSkillBundleRepository(session)
    for source in (SkillSource.IMPORTED, SkillSource.FETCHED):
        await repository.save(
            StoredSkillBundle(
                source=source,
                archive=b"archive",
                sha256="c" * 64,
                file_name="dvt-skills.zip",
                received_at=datetime(2026, 12, 1, tzinfo=UTC),
                received_by_user_id=None,
            )
        )
    await session.commit()


@pytest.mark.asyncio
async def test_nothing_happens_while_mcp_is_off_and_switching_it_on_checks_at_once(
    monkeypatch, clock
) -> None:
    refresh = _ScriptedRefresh(clock=clock)
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    removals = _count_removals(monkeypatch)
    loop = _loop(clock, _settings_over_time(clock, (0, OFF), (300, ON)))

    await _run(loop, clock, until=1200)

    assert removals == []
    assert refresh.checked_at == [300]


@pytest.mark.asyncio
async def test_the_first_check_waits_the_first_delay_then_follows_the_interval(
    monkeypatch, clock
) -> None:
    refresh = _ScriptedRefresh(clock=clock)
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    loop = _loop(clock, _settings_over_time(clock, (0, ON)))

    await _run(loop, clock, until=7800)

    assert refresh.checked_at == [FIRST_DELAY, FIRST_DELAY + 3600, FIRST_DELAY + 7200]


@pytest.mark.asyncio
async def test_a_shortened_interval_takes_effect_without_waiting_out_the_old_one(
    monkeypatch, clock
) -> None:
    refresh = _ScriptedRefresh(clock=clock)
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    daily = AIMCPSettings(enabled=True, skills_fetch_interval_sec=86400)
    loop = _loop(clock, _settings_over_time(clock, (0, daily), (600, ON)))

    await _run(loop, clock, until=4000)

    assert refresh.checked_at == [FIRST_DELAY, FIRST_DELAY + 3600]


@pytest.mark.asyncio
async def test_a_failing_check_does_not_end_the_loop(monkeypatch, clock) -> None:
    refresh = _ScriptedRefresh(
        RuntimeError("database is down"),
        _result(SkillBundleRefreshOutcome.UPDATED),
        _result(SkillBundleRefreshOutcome.NOT_PUBLISHED),
        clock=clock,
    )
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    sessions: list[_FakeSession] = []

    def session_factory():
        sessions.append(_FakeSession())
        return _SessionContext(sessions[-1])

    loop = _loop(clock, _settings_over_time(clock, (0, ON)), session_factory)

    await _run(loop, clock, until=7800)

    assert refresh.calls == 3
    # The failed check did not commit; the next ones did.
    assert [session.commit.await_count for session in sessions] == [0, 1, 1]
    assert loop.state.last_result.outcome is SkillBundleRefreshOutcome.NOT_PUBLISHED


@pytest.mark.asyncio
async def test_a_failing_settings_read_does_not_end_the_loop(monkeypatch, clock) -> None:
    refresh = _ScriptedRefresh(clock=clock)
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    removals = _count_removals(monkeypatch)
    reader = _settings_over_time(clock, (0, ConnectionError("database is down")), (300, ON))
    loop = _loop(clock, reader)

    await _run(loop, clock, until=600)

    assert removals == []
    assert refresh.checked_at == [300]


@pytest.mark.asyncio
async def test_turning_fetch_off_removes_the_fetched_bundle_once(
    monkeypatch, clock, async_test_db_session
) -> None:
    refresh = _ScriptedRefresh(clock=clock)
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    removals = _count_removals(monkeypatch)
    await _store_bundles(async_test_db_session)
    loop = _loop(
        clock,
        _settings_over_time(clock, (0, ON), (210, FETCH_OFF), (870, ON)),
        lambda: _SessionContext(async_test_db_session),
    )

    await _run(loop, clock, until=1200)

    assert len(removals) == 1
    repository = SQLSkillBundleRepository(async_test_db_session)
    assert await repository.get(SkillSource.FETCHED) is None
    assert await repository.get(SkillSource.IMPORTED) is not None
    # Switching fetching on again checks at once.
    assert refresh.checked_at == [FIRST_DELAY, 870]


@pytest.mark.asyncio
@pytest.mark.parametrize(("settings", "url"), [(FETCH_OFF, ADDRESS), (ON, "")])
async def test_with_fetching_off_at_startup_the_fetched_bundle_is_removed_at_the_first_tick(
    monkeypatch, clock, async_test_db_session, settings, url
) -> None:
    monkeypatch.setattr(module.config.AI_MCP, "SKILLS_FETCH_URL", url)
    removals = _count_removals(monkeypatch)
    await _store_bundles(async_test_db_session)
    loop = _loop(
        clock,
        _settings_over_time(clock, (0, settings)),
        lambda: _SessionContext(async_test_db_session),
    )

    await _run(loop, clock, until=1)
    assert len(removals) == 1
    assert await SQLSkillBundleRepository(async_test_db_session).get(SkillSource.FETCHED) is None

    await _run(loop, clock, until=600)
    assert len(removals) == 1


@pytest.mark.asyncio
async def test_an_unexpected_error_is_kept_as_a_failed_last_result(monkeypatch) -> None:
    refresh = _ScriptedRefresh(RuntimeError("database is down"))
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", refresh.build)
    state = module.AgentSkillsFetchState()
    loop = module.AgentSkillsFetchLoop(
        address=ADDRESS,
        state=state,
        session_factory=lambda: _SessionContext(_FakeSession()),
        first_delay_sec=0,
    )

    result = await loop.run_once()

    assert result.outcome is SkillBundleRefreshOutcome.FAILED
    assert "RuntimeError" in result.detail
    assert state.last_result is result


@pytest.mark.asyncio
async def test_the_last_result_is_exposed(monkeypatch) -> None:
    updated = _result(SkillBundleRefreshOutcome.UPDATED)
    monkeypatch.setattr(module, "build_fetched_bundle_refresh", _ScriptedRefresh(updated).build)
    state = module.AgentSkillsFetchState()
    loop = module.AgentSkillsFetchLoop(
        address=ADDRESS,
        state=state,
        session_factory=lambda: _SessionContext(_FakeSession()),
        first_delay_sec=0,
    )

    assert state.last_result is None
    await loop.run_once()

    assert state.last_result is updated


@pytest.mark.asyncio
async def test_the_loop_always_starts_and_shutdown_stops_it(monkeypatch) -> None:
    reads: list[None] = []

    async def mcp_off() -> AIMCPSettings:
        reads.append(None)
        return OFF

    monkeypatch.setattr(ai_mcp_deps, "read_ai_mcp_settings", mcp_off)

    def no_session():
        raise AssertionError("nothing is touched while MCP is off")

    app = FastAPI()
    task = await module.start_agent_skills_fetch(app, session_factory=no_session)
    await asyncio.sleep(0)

    assert not task.done()
    assert len(reads) == 1

    await module.stop_agent_skills_fetch(app)
    assert task.cancelled()
