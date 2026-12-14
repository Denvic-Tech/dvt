"""Periodic download of the published agent skill bundle.

One loop always runs in the Gateway. Every tick it reads the runtime settings `ai_mcp.enabled`,
`ai_mcp.skills_fetch_enabled` and `ai_mcp.skills_fetch_interval_sec`; the address comes from
`config.AI_MCP.skills_fetch_url()`. With MCP off nothing is touched. With MCP on but fetching
off or no address, the stored fetched bundle is removed once each time that state is entered.
With fetching wanted, the first check after startup waits a short random delay, a check after
a switch is flipped runs at once, and later checks follow the interval with jitter, counted
from the last check with the current interval setting. Removal and checks run in this one loop,
so they never overlap. Every check opens its own session; no exception ends the loop. The last
result is kept in process memory for the status endpoint; nothing about checks is persisted.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import FastAPI

from src.db.session import AsyncSessionLocal
from src.logger import logger
from src.modules.agent_skills.domain import (
    SkillBundleRefreshOutcome,
    SkillBundleRefreshResult,
    SkillSource,
)
from src.modules.agent_skills.domain.gateways import SkillBundleFetcher
from src.modules.agent_skills.facade import (
    build_agent_skills_use_cases,
    build_fetched_bundle_refresh,
)

import config

if TYPE_CHECKING:
    from src.modules.app_settings.public.dvt_app_settings import AIMCPSettings

TICK_SEC = 60.0
"""How often the loop reads the settings and decides what to do."""
FIRST_CHECK_DELAY_SEC = (15.0, 120.0)
"""Bounds of the random delay before the first check, so restarts do not hit the address at once."""
INTERVAL_JITTER = 0.1

_TASK_STATE_ATTR = "agent_skills_fetch_task"
_WARNING_OUTCOMES = frozenset({SkillBundleRefreshOutcome.REJECTED, SkillBundleRefreshOutcome.FAILED})


@dataclass
class AgentSkillsFetchState:
    """The last check made by this process; None until the first check has run."""

    last_result: SkillBundleRefreshResult | None = None


fetch_state = AgentSkillsFetchState()


class _Mode(enum.Enum):
    MCP_OFF = "mcp_off"
    FETCH_OFF = "fetch_off"
    """MCP on, fetching off or no address; the fetched bundle has been removed."""
    FETCHING = "fetching"


def _log_result(result: SkillBundleRefreshResult) -> None:
    log = logger.warning if result.outcome in _WARNING_OUTCOMES else logger.info
    sha256 = f" (sha256 {result.sha256})" if result.sha256 else ""
    log(
        "Agent skills fetch from {}: {}{}. {}",
        result.address,
        result.outcome.value,
        sha256,
        result.detail,
    )


class AgentSkillsFetchLoop:
    def __init__(
        self,
        *,
        address: str = "",
        state: AgentSkillsFetchState = fetch_state,
        session_factory: Callable[[], object] = AsyncSessionLocal,
        fetcher: SkillBundleFetcher | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        settings_reader: Callable[[], Awaitable[AIMCPSettings]] | None = None,
        first_delay_sec: float | None = None,
    ) -> None:
        self.address = address
        """The address of the latest check; set from the configuration before every check."""
        self.state = state
        self.session_factory = session_factory
        self.fetcher = fetcher
        self.sleep = sleep
        self.clock = clock
        self.settings_reader = settings_reader
        self.first_delay_sec = (
            first_delay_sec if first_delay_sec is not None else random.uniform(*FIRST_CHECK_DELAY_SEC)
        )
        self._started_at: float | None = None
        self._mode: _Mode | None = None
        self._due_at = 0.0
        """While fetching is wanted: when the next check is due (clock seconds)."""
        self._last_check_at: float | None = None
        self._jitter = 1.0
        self._settings_failing = False

    async def run(self) -> None:
        self._started_at = self.clock()
        while True:
            delay = TICK_SEC
            try:
                delay = await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Agent skills fetch: a tick failed unexpectedly")
            await self.sleep(delay)

    async def tick(self) -> float:
        """Decide and do what the settings ask for; returns the seconds until the next tick."""
        settings = await self._read_settings()
        if settings is None:
            return TICK_SEC
        if not settings.enabled:
            self._mode = _Mode.MCP_OFF
            return TICK_SEC
        address = config.AI_MCP.skills_fetch_url()
        if not (settings.skills_fetch_enabled and address):
            # A failed removal is logged and retried at the next tick.
            if self._mode is not _Mode.FETCH_OFF and await remove_fetched_bundle(
                self.session_factory
            ):
                self._mode = _Mode.FETCH_OFF
            return TICK_SEC

        now = self.clock()
        if self._mode is not _Mode.FETCHING:
            at_startup = self._mode is None
            self._mode = _Mode.FETCHING
            self._last_check_at = None
            started_at = self._started_at if self._started_at is not None else now
            self._due_at = started_at + self.first_delay_sec if at_startup else now
            logger.info(
                "Agent skills fetch from {} every {} s, next check in {:.0f} s",
                address,
                settings.skills_fetch_interval_sec,
                max(self._due_at - now, 0.0),
            )
        if self._last_check_at is not None:
            self._due_at = (
                self._last_check_at + settings.skills_fetch_interval_sec * self._jitter
            )
        if now < self._due_at:
            return min(TICK_SEC, self._due_at - now)

        self.address = address
        self._last_check_at = now
        self._jitter = random.uniform(1 - INTERVAL_JITTER, 1 + INTERVAL_JITTER)
        await self.run_once()
        return TICK_SEC

    async def _read_settings(self) -> AIMCPSettings | None:
        """The runtime settings, or None when they cannot be read (logged once per streak)."""
        if self.settings_reader is not None:
            reader = self.settings_reader
        else:
            # Imported here: importing the Gateway dependencies package at module load would
            # change the exception registration order and with it the OpenAPI document.
            from services.gateway.deps import ai_mcp as ai_mcp_deps

            reader = ai_mcp_deps.read_ai_mcp_settings
        try:
            settings = await reader()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._settings_failing:
                logger.exception(
                    "Agent skills fetch: the AI MCP settings cannot be read; "
                    "skipping ticks until they can"
                )
            self._settings_failing = True
            return None
        if self._settings_failing:
            logger.info("Agent skills fetch: the AI MCP settings can be read again")
            self._settings_failing = False
        return settings

    async def run_once(self) -> SkillBundleRefreshResult:
        """One check; an unexpected error is logged and kept as a failed result."""
        try:
            async with self.session_factory() as session:
                refresh = build_fetched_bundle_refresh(
                    session, address=self.address, fetcher=self.fetcher
                )
                result = await refresh.execute()
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Agent skills fetch from {} failed unexpectedly", self.address)
            result = SkillBundleRefreshResult(
                outcome=SkillBundleRefreshOutcome.FAILED,
                address=self.address,
                checked_at=datetime.now(UTC),
                detail=f"The check failed unexpectedly: {type(exc).__name__}.",
            )
        else:
            _log_result(result)
        self.state.last_result = result
        return result


async def remove_fetched_bundle(
    session_factory: Callable[[], object] = AsyncSessionLocal,
) -> bool:
    """Remove a stored fetched bundle, so turning fetching off stops serving what was fetched.

    Returns False when the removal failed (logged).
    """
    try:
        async with session_factory() as session:
            removed = await build_agent_skills_use_cases(session).remove_fetched_bundle.execute()
            await session.commit()
    except Exception:
        logger.exception("Removing the fetched agent skill bundle failed")
        return False
    if removed is not None and removed.bundle is not None:
        logger.info(
            "Agent skills fetch is off: removed the {} bundle (sha256 {}, skills {})",
            SkillSource.FETCHED.value,
            removed.bundle.sha256,
            [f"{skill.id}@{skill.version}" for skill in removed.skills],
        )
    return True


async def start_agent_skills_fetch(
    app: FastAPI,
    *,
    session_factory: Callable[[], object] = AsyncSessionLocal,
) -> asyncio.Task:
    """Start the loop; it follows the runtime settings on every tick."""
    loop = AgentSkillsFetchLoop(session_factory=session_factory)
    task = asyncio.create_task(loop.run(), name="agent-skills-fetch")
    setattr(app.state, _TASK_STATE_ATTR, task)
    return task


async def stop_agent_skills_fetch(app: FastAPI) -> None:
    task: asyncio.Task | None = getattr(app.state, _TASK_STATE_ATTR, None)
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
