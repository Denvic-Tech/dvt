import asyncio
import contextlib
import time

import orjson
from pydantic import TypeAdapter
from redis import asyncio as redis
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    ResponseError,
    TimeoutError as RedisTimeoutError,
)

from services.orchestrator.deps.commands import (
    CommandPostponed,
    handle_nested_task_enqueue,
    handle_task_stop,
)

from src.logger import logger
from src.modules.task_execution.infra.transport import (
    NestedTaskEnqueueCommand,
    OrchestratorCommand,
    TaskStopCommand,
)

import config

RECONNECT_DELAY_SEC = 1.0
# A command whose handler keeps failing is retried for this long, then dropped. The time
# counts from this listener's first failed attempt, never from when the command was sent:
# after a long Orchestrator stop every waiting command is old but has not been tried once.
COMMAND_RETRY_MAX_AGE_SEC = 600.0
# The backlog state is trusted only this long after the poll that produced it.
BACKLOG_STATE_MAX_AGE_SEC = 10.0
_LOGGED_PAYLOAD_CHARS = 500
_COMMAND_ADAPTER: TypeAdapter[OrchestratorCommand] = TypeAdapter(OrchestratorCommand)


class CommandsStreamListener:
    def __init__(self) -> None:
        self._redis: redis.Redis | None = None
        self._task: asyncio.Task | None = None
        self._shutdown_event = asyncio.Event()
        self._group_ready = False
        self._backlog_clear = False
        self._backlog_checked_mono = 0.0
        self._first_failure_mono: dict[str, float] = {}

    def backlog_is_clear(self) -> bool:
        """True while a recent poll found no command delivered or waiting for redelivery."""
        return (
            self._backlog_clear
            and time.monotonic() - self._backlog_checked_mono <= BACKLOG_STATE_MAX_AGE_SEC
        )

    def _create_redis(self) -> redis.Redis:
        return redis.Redis(
            host=config.VALKEY.VALKEY_HOST,
            port=config.VALKEY.VALKEY_PORT,
            password=config.VALKEY.VALKEY_PASSWORD,
            decode_responses=True,
        )

    async def start(self) -> None:
        if self._task:
            return
        self._shutdown_event.clear()
        self._task = asyncio.create_task(self._listen(), name="orchestrator-commands-listener")

    async def stop(self) -> None:
        self._shutdown_event.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._disconnect()

    async def _ensure_group(self) -> None:
        assert self._redis is not None
        try:
            await self._redis.xgroup_create(
                name=config.ORCHESTRATOR.ORCH_COMMANDS_STREAM,
                groupname=config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
                id="0-0",
                mkstream=True,
            )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def _ensure_ready(self) -> None:
        if self._redis is None:
            self._redis = self._create_redis()
            self._group_ready = False

        if not self._group_ready:
            await self._ensure_group()
            self._group_ready = True

    async def _disconnect(self) -> None:
        client = self._redis
        self._redis = None
        self._group_ready = False
        self._backlog_clear = False
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

    async def _wait_before_retry(self) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=RECONNECT_DELAY_SEC)

    async def _handle_command(self, command: OrchestratorCommand) -> None:
        if isinstance(command, NestedTaskEnqueueCommand):
            await handle_nested_task_enqueue(command)
            return
        if isinstance(command, TaskStopCommand):
            await handle_task_stop(command)
            return
        logger.warning("Unhandled orchestrator command", command_type=type(command))

    def _retrying_for_sec(self, message_id: str) -> float:
        now = time.monotonic()
        # Entries trimmed from the stream never come back to be removed here.
        for stale_id in [
            key for key, first in self._first_failure_mono.items()
            if now - first > 2 * COMMAND_RETRY_MAX_AGE_SEC
        ]:
            del self._first_failure_mono[stale_id]
        return now - self._first_failure_mono.setdefault(message_id, now)

    async def _process_entry(self, message_id: str, fields: dict) -> bool:
        """Handle one stream entry; True means it must be acknowledged."""
        payload = fields.get("payload")
        try:
            command = _COMMAND_ADAPTER.validate_python(orjson.loads(payload))
        except (ValueError, TypeError) as exc:
            # Redelivery cannot make an unreadable entry readable.
            logger.error(
                "Dropping an orchestrator command that cannot be read",
                message_id=message_id,
                error=str(exc),
                payload=str(payload)[:_LOGGED_PAYLOAD_CHARS],
            )
            return True

        try:
            await self._handle_command(command)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            retrying_for_sec = self._retrying_for_sec(message_id)
            if retrying_for_sec > COMMAND_RETRY_MAX_AGE_SEC:
                self._first_failure_mono.pop(message_id, None)
                logger.exception(
                    "Dropping an orchestrator command that kept failing",
                    message_id=message_id,
                    command_type=command.type,
                    retrying_for_sec=retrying_for_sec,
                )
                return True
            if isinstance(exc, CommandPostponed):
                logger.info(
                    "Orchestrator command postponed",
                    message_id=message_id,
                    command_type=command.type,
                    reason=str(exc),
                )
            else:
                logger.exception("Failed to handle orchestrator command", message_id=message_id)
            return False
        self._first_failure_mono.pop(message_id, None)
        return True

    async def _record_backlog_state(self, *, delivered: bool) -> None:
        assert self._redis is not None
        clear = False
        if not delivered:
            summary = await self._redis.xpending(
                config.ORCHESTRATOR.ORCH_COMMANDS_STREAM,
                config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
            )
            clear = not int((summary or {}).get("pending") or 0)
        self._backlog_clear = clear
        self._backlog_checked_mono = time.monotonic()

    async def _listen(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                await self._ensure_ready()
                assert self._redis is not None

                claimed = await self._redis.xautoclaim(
                    name=config.ORCHESTRATOR.ORCH_COMMANDS_STREAM,
                    groupname=config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
                    consumername=config.ORCHESTRATOR.ORCH_COMMANDS_CONSUMER,
                    min_idle_time=int(config.ORCHESTRATOR.ORCH_STREAM_PENDING_IDLE_SEC * 1000),
                    start_id="0-0",
                    count=config.ORCHESTRATOR.ORCH_COMMANDS_BATCH_SIZE,
                )
                claimed_messages = claimed[1]
                entries = await self._redis.xreadgroup(
                    groupname=config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
                    consumername=config.ORCHESTRATOR.ORCH_COMMANDS_CONSUMER,
                    streams={config.ORCHESTRATOR.ORCH_COMMANDS_STREAM: ">"},
                    count=config.ORCHESTRATOR.ORCH_COMMANDS_BATCH_SIZE,
                    block=config.ORCHESTRATOR.ORCH_COMMANDS_BLOCK_MS,
                )

                batches = [(config.ORCHESTRATOR.ORCH_COMMANDS_STREAM, claimed_messages)]
                batches.extend(entries)
                delivered = any(messages for _stream, messages in batches)
                if delivered:
                    # Not clear from the moment an entry is delivered, not only after
                    # its handler has finished.
                    self._backlog_clear = False
                for _stream, messages in batches:
                    for message_id, fields in messages:
                        if not await self._process_entry(message_id, fields):
                            continue

                        await self._redis.xack(
                            config.ORCHESTRATOR.ORCH_COMMANDS_STREAM,
                            config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
                            message_id,
                        )
                await self._record_backlog_state(delivered=delivered)

            except asyncio.CancelledError:
                raise
            except ResponseError as exc:
                if "NOGROUP" in str(exc):
                    logger.warning(
                        "Orchestrator commands consumer group is missing; recreating it",
                        stream=config.ORCHESTRATOR.ORCH_COMMANDS_STREAM,
                        group=config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
                    )
                    self._group_ready = False
                    await self._ensure_ready()
                    continue
                logger.exception("Failed to read orchestrator commands stream")
                await self._disconnect()
                await self._wait_before_retry()
            except (RedisConnectionError, RedisTimeoutError, OSError):
                logger.warning(
                    "Lost valkey connection for orchestrator commands stream; reconnecting",
                    stream=config.ORCHESTRATOR.ORCH_COMMANDS_STREAM,
                    group=config.ORCHESTRATOR.ORCH_COMMANDS_GROUP,
                )
                await self._disconnect()
                await self._wait_before_retry()
            except Exception:
                logger.exception("Failed to read orchestrator commands stream")
                await self._disconnect()
                await self._wait_before_retry()
