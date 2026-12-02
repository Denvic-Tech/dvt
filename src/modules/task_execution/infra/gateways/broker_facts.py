"""Read-only facts about the Valkey broker used to detect lost Celery messages."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

from kombu.transport.redis import PRIORITY_STEPS, Channel
from redis import asyncio as redis
from redis.exceptions import RedisError

from src.logger import logger

from ...domain.gateways import BrokerFacts
from ...domain.value_objects import BrokerSnapshot

_UNKNOWN = BrokerSnapshot(started_at=None, task_queue_depth=None)


def _kombu_priority_queue_keys(queue: str) -> tuple[str, ...]:
    """Name every Redis list Kombu uses for one queue, as ``Channel._q_for_pri`` does.

    Relies on Kombu's defaults: ``priority_steps`` and ``sep`` are not overridden in the
    broker transport options and no ``global_keyprefix`` is configured.
    """
    return tuple(queue if pri == 0 else f"{queue}{Channel.sep}{pri}" for pri in PRIORITY_STEPS)


class ValkeyBrokerFacts(BrokerFacts):
    def __init__(self, *, redis_url: str, task_queue: str, timeout_sec: float = 2.0) -> None:
        # No connection here: the facade is built in every service.
        self._redis_url = redis_url
        self._queue_keys = _kombu_priority_queue_keys(task_queue)
        self._timeout_sec = timeout_sec
        self._failing = False

    async def snapshot(self) -> BrokerSnapshot:
        client = redis.from_url(
            self._redis_url,
            socket_connect_timeout=self._timeout_sec,
            socket_timeout=self._timeout_sec,
        )
        try:
            try:
                info, depths = await asyncio.wait_for(
                    self._read(client),
                    timeout=self._timeout_sec * 2,
                )
            except (RedisError, OSError, TimeoutError) as exc:
                if not self._failing:
                    self._failing = True
                    logger.warning("Cannot read broker facts from Valkey", error=str(exc))
                return _UNKNOWN
        finally:
            with contextlib.suppress(RedisError, OSError):
                await client.aclose()

        if self._failing:
            self._failing = False
            logger.info("Broker facts can be read from Valkey again")
        uptime_sec = info.get("uptime_in_seconds")
        started_at = (
            datetime.now(tz=UTC) - timedelta(seconds=int(uptime_sec))
            if uptime_sec is not None
            else None
        )
        return BrokerSnapshot(started_at=started_at, task_queue_depth=sum(int(d) for d in depths))

    async def _read(self, client) -> tuple[dict, list]:
        async with client.pipeline(transaction=False) as pipe:
            pipe.info("server")
            for key in self._queue_keys:
                pipe.llen(key)
            info, *depths = await pipe.execute()
        return info, depths
