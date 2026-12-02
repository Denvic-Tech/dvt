from __future__ import annotations

import time
from unittest.mock import AsyncMock

import orjson
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

import services.orchestrator.listeners.commands as commands_module
import services.orchestrator.listeners.events as events_module
import services.orchestrator.listeners.heartbeat as heartbeat_module

from src.modules.task_execution.infra.transport import TaskStopCommand


class _FakeEventsRedis:
    def __init__(self, *, xread_behaviors: list[object]) -> None:
        self._xread_behaviors = list(xread_behaviors)
        self.xgroup_create_calls: list[dict[str, object]] = []
        self.xack_calls: list[tuple[object, ...]] = []
        self._dedupe_keys: set[str] = set()
        self.closed = False

    async def xgroup_create(self, **kwargs) -> None:
        self.xgroup_create_calls.append(kwargs)

    async def xreadgroup(self, **_kwargs):
        behavior = self._xread_behaviors.pop(0)
        if callable(behavior):
            behavior = behavior()
        if isinstance(behavior, Exception):
            raise behavior
        return behavior

    async def xautoclaim(self, **_kwargs):
        return "0-0", [], []

    async def xack(self, *args) -> None:
        self.xack_calls.append(args)

    async def set(self, key, _value, *, nx=False, ex=None):
        del ex
        if nx and key in self._dedupe_keys:
            return False
        self._dedupe_keys.add(key)
        return True

    async def close(self) -> None:
        self.closed = True


class _FakeClock:
    """Drives both time.time() and time.monotonic() inside the heartbeat listener."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


class _FakePubSub:
    def __init__(
        self,
        *,
        clock: _FakeClock,
        frames: list[object] | None = None,
        answer_pings: bool = False,
        on_idle=None,
    ) -> None:
        self._clock = clock
        self._frames = list(frames or ())
        self._answer_pings = answer_pings
        self._on_idle = on_idle
        self.subscribe_calls: list[str] = []
        self.ping_calls = 0
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribe_calls.append(channel)

    async def close(self) -> None:
        self.closed = True

    async def ping(self) -> None:
        self.ping_calls += 1
        if self._answer_pings:
            self._frames.append({"type": "pong", "pattern": None, "channel": None, "data": ""})

    async def get_message(self, *, ignore_subscribe_messages: bool, timeout: float):
        assert ignore_subscribe_messages is False
        if self._frames:
            frame = self._frames.pop(0)
            if isinstance(frame, Exception):
                raise frame
            return frame
        # Nothing arrived within the timeout.
        self._clock.now += timeout
        if self._on_idle is not None:
            self._on_idle()
        return None


class _FakeHeartbeatRedis:
    def __init__(self, *, pubsub: _FakePubSub) -> None:
        self._pubsub = pubsub
        self.closed = False

    def pubsub(self) -> _FakePubSub:
        return self._pubsub

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_events_notification_reservation_is_idempotent_by_stream_message_id():
    listener = events_module.EventsStreamListener()
    listener._redis = _FakeEventsRedis(xread_behaviors=[])

    assert await listener._reserve_notification_delivery("123-0") is True
    assert await listener._reserve_notification_delivery("123-0") is False
    assert await listener._reserve_notification_delivery("124-0") is True


@pytest.mark.asyncio
async def test_events_listener_recreates_group_after_nogroup(monkeypatch):
    listener = events_module.EventsStreamListener()

    def _stop_listening():
        listener._shutdown_event.set()
        return []

    client = _FakeEventsRedis(
        xread_behaviors=[
            ResponseError("NOGROUP No such key 'orchestrator.events'"),
            _stop_listening,
        ]
    )

    monkeypatch.setattr(events_module.redis, "Redis", lambda **_kwargs: client)
    monkeypatch.setattr(events_module, "handle_worker_event", AsyncMock())

    await listener._listen()

    assert len(client.xgroup_create_calls) == 2


@pytest.mark.asyncio
async def test_events_listener_reconnects_after_connection_error(monkeypatch):
    listener = events_module.EventsStreamListener()

    def _stop_listening():
        listener._shutdown_event.set()
        return []

    first_client = _FakeEventsRedis(
        xread_behaviors=[RedisConnectionError("Connection closed by server")]
    )
    second_client = _FakeEventsRedis(xread_behaviors=[_stop_listening])
    clients = iter([first_client, second_client])

    monkeypatch.setattr(events_module.redis, "Redis", lambda **_kwargs: next(clients))
    monkeypatch.setattr(events_module, "handle_worker_event", AsyncMock())
    monkeypatch.setattr(listener, "_wait_before_retry", AsyncMock())

    await listener._listen()

    assert first_client.closed is True
    assert len(first_client.xgroup_create_calls) == 1
    assert len(second_client.xgroup_create_calls) == 1


_SUBSCRIBED = {"type": "subscribe", "pattern": None, "channel": "workers.heartbeat", "data": 1}


def _patch_heartbeat_clients(monkeypatch, listener, clock, clients):
    created: list[_FakeHeartbeatRedis] = []
    remaining = iter(clients)

    def _create(**_kwargs):
        client = next(remaining, None)
        if client is None:
            # Never loop forever on an unexpected reconnect.
            listener._shutdown_event.set()
            raise RedisConnectionError("no more fake clients")
        created.append(client)
        return client

    monkeypatch.setattr(heartbeat_module, "time", clock)
    monkeypatch.setattr(heartbeat_module.redis, "Redis", _create)
    monkeypatch.setattr(listener, "_wait_before_retry", AsyncMock())
    return created


@pytest.mark.asyncio
async def test_heartbeat_listener_reconnects_and_resubscribes(monkeypatch):
    listener = heartbeat_module.HeartbeatListener()
    clock = _FakeClock()

    first_pubsub = _FakePubSub(
        clock=clock,
        frames=[RedisConnectionError("Connection closed by server")],
    )
    second_pubsub = _FakePubSub(
        clock=clock,
        frames=[
            _SUBSCRIBED,
            {
                "type": "message",
                "data": (
                    '{"worker_id":"worker-1","capabilities":["full"],'
                    '"max_concurrent":2,"timestamp":123.0,"system_info":null}'
                ),
            },
        ],
    )
    first_client = _FakeHeartbeatRedis(pubsub=first_pubsub)
    second_client = _FakeHeartbeatRedis(pubsub=second_pubsub)

    registry = type("Registry", (), {})()
    registry.update_from_heartbeat = AsyncMock(
        side_effect=lambda **_kwargs: listener._shutdown_event.set()
    )

    _patch_heartbeat_clients(monkeypatch, listener, clock, [first_client, second_client])
    monkeypatch.setattr(heartbeat_module, "get_worker_registry", lambda: registry)

    await listener._listen()

    assert first_client.closed is True
    assert first_pubsub.closed is True
    assert second_pubsub.subscribe_calls == [heartbeat_module.config.CELERY.CELERY_HEARTBEAT_CHANNEL]
    registry.update_from_heartbeat.assert_awaited_once()


def test_heartbeat_listener_health_is_unknown_before_subscription():
    listener = heartbeat_module.HeartbeatListener()

    assert listener.health() == heartbeat_module.HeartbeatListenerHealth(
        hearing_since=None,
        last_traffic_at=None,
    )


@pytest.mark.asyncio
async def test_heartbeat_listener_hearing_period_follows_traffic_gaps_and_disconnects():
    listener = heartbeat_module.HeartbeatListener()
    stale_after = (
        heartbeat_module.config.ORCHESTRATOR.ORCHESTRATOR_HEARTBEAT_LISTENER_STALE_AFTER_SEC
    )

    listener._record_traffic(1_000.0)
    listener._record_traffic(1_000.0 + stale_after)
    assert listener.health().hearing_since == 1_000.0
    assert listener.health().last_traffic_at == 1_000.0 + stale_after

    # A gap longer than the stale limit starts a new hearing period.
    gap_end = 1_000.0 + 2 * stale_after + 1.0
    listener._record_traffic(gap_end)
    assert listener.health().hearing_since == gap_end

    # So does a wall clock that jumped backwards.
    listener._record_traffic(gap_end - 1.0)
    assert listener.health().hearing_since == gap_end - 1.0

    # So does a new subscription, even right after the last frame: the client library may
    # have reconnected on its own and missed heartbeats in between.
    listener._record_traffic(gap_end, subscribed=True)
    assert listener.health().hearing_since == gap_end

    await listener._disconnect()
    assert listener.health() == heartbeat_module.HeartbeatListenerHealth(None, None)


@pytest.mark.asyncio
async def test_heartbeat_listener_keeps_hearing_through_probe_replies_without_workers(
    monkeypatch,
):
    listener = heartbeat_module.HeartbeatListener()
    clock = _FakeClock()

    def _stop_after_30_sec():
        if clock.now >= 1_030.0:
            listener._shutdown_event.set()

    pubsub = _FakePubSub(
        clock=clock,
        frames=[_SUBSCRIBED],
        answer_pings=True,
        on_idle=_stop_after_30_sec,
    )
    created = _patch_heartbeat_clients(
        monkeypatch, listener, clock, [_FakeHeartbeatRedis(pubsub=pubsub)]
    )
    registry = type("Registry", (), {})()
    registry.update_from_heartbeat = AsyncMock()
    monkeypatch.setattr(heartbeat_module, "get_worker_registry", lambda: registry)

    await listener._listen()

    assert len(created) == 1
    assert pubsub.closed is False
    assert pubsub.ping_calls >= 10
    assert listener.health().hearing_since == 1_000.0
    assert listener.health().last_traffic_at >= 1_028.0
    registry.update_from_heartbeat.assert_not_awaited()


@pytest.mark.asyncio
async def test_heartbeat_listener_drops_silent_connection_and_resubscribes(monkeypatch):
    listener = heartbeat_module.HeartbeatListener()
    clock = _FakeClock()
    stale_after = (
        heartbeat_module.config.ORCHESTRATOR.ORCHESTRATOR_HEARTBEAT_LISTENER_STALE_AFTER_SEC
    )

    silent_pubsub = _FakePubSub(clock=clock, frames=[_SUBSCRIBED], answer_pings=False)
    next_pubsub = _FakePubSub(
        clock=clock,
        frames=[_SUBSCRIBED],
        on_idle=listener._shutdown_event.set,
    )
    created = _patch_heartbeat_clients(
        monkeypatch,
        listener,
        clock,
        [_FakeHeartbeatRedis(pubsub=silent_pubsub), _FakeHeartbeatRedis(pubsub=next_pubsub)],
    )
    monkeypatch.setattr(heartbeat_module, "get_worker_registry", AsyncMock)

    await listener._listen()

    assert len(created) == 2
    assert silent_pubsub.ping_calls >= 1
    assert silent_pubsub.closed is True
    assert next_pubsub.subscribe_calls == [heartbeat_module.config.CELERY.CELERY_HEARTBEAT_CHANNEL]
    # The new connection started a new hearing period after the silence.
    assert listener.health().hearing_since > 1_000.0 + stale_after


@pytest.mark.asyncio
async def test_commands_listener_dispatches_stop_command_from_its_wire_form(monkeypatch):
    handled: list[object] = []

    async def _fake_handle_task_stop(command) -> None:
        handled.append(command)

    monkeypatch.setattr(commands_module, "handle_task_stop", _fake_handle_task_stop)
    # The same serialization the worker uses when it publishes to the command stream.
    wire = orjson.dumps(TaskStopCommand(task_id="child-task-1").model_dump(mode="json"))

    command = commands_module._COMMAND_ADAPTER.validate_python(orjson.loads(wire))
    await commands_module.CommandsStreamListener()._handle_command(command)

    assert [item.task_id for item in handled] == ["child-task-1"]



class _FakeCommandsRedis:
    def __init__(self, *, entries: list[tuple[str, dict]], pending: int = 0, on_read=None) -> None:
        self._entries = list(entries)
        self._on_read = on_read
        self.pending = pending
        self.xack_ids: list[str] = []

    async def xgroup_create(self, **_kwargs) -> None:
        return None

    async def xautoclaim(self, **_kwargs):
        return "0-0", [], []

    async def xreadgroup(self, **_kwargs):
        if self._on_read is not None:
            self._on_read()
        entries, self._entries = self._entries, []
        return [("orchestrator.commands", entries)] if entries else []

    async def xack(self, _stream, _group, message_id) -> None:
        self.xack_ids.append(message_id)

    async def xpending(self, _stream, _group) -> dict:
        return {"pending": self.pending, "min": None, "max": None, "consumers": []}

    async def close(self) -> None:
        return None


def _stream_id(age_sec: float) -> str:
    return f"{int((time.time() - age_sec) * 1000)}-0"


def _stop_command_fields() -> dict:
    wire = orjson.dumps(TaskStopCommand(task_id="child-task-1").model_dump(mode="json"))
    return {"payload": wire.decode()}


async def _run_commands_listener_once(monkeypatch, client) -> commands_module.CommandsStreamListener:
    listener = commands_module.CommandsStreamListener()
    reads = 0

    def _stop_after_second_read() -> None:
        nonlocal reads
        reads += 1
        if reads >= 2:
            listener._shutdown_event.set()

    client._on_read = _stop_after_second_read
    monkeypatch.setattr(commands_module.redis, "Redis", lambda **_kwargs: client)
    await listener._listen()
    return listener


@pytest.mark.asyncio
async def test_commands_listener_drops_an_entry_that_cannot_be_read(monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(commands_module, "handle_task_stop", handler)
    client = _FakeCommandsRedis(
        entries=[
            (_stream_id(0), {"payload": "not json"}),
            (_stream_id(0), {"payload": '{"type": "FROM_A_NEWER_BUILD"}'}),
            (_stream_id(0), {}),
        ]
    )

    await _run_commands_listener_once(monkeypatch, client)

    assert len(client.xack_ids) == 3
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_commands_listener_gives_up_a_failing_command_only_after_retrying_long_enough(
    monkeypatch,
):
    monkeypatch.setattr(
        commands_module,
        "handle_task_stop",
        AsyncMock(side_effect=RuntimeError("database is down")),
    )
    # Sent long ago, e.g. before a long Orchestrator stop, but never tried by this listener.
    entry_id = _stream_id(commands_module.COMMAND_RETRY_MAX_AGE_SEC * 3)
    listener = commands_module.CommandsStreamListener()

    assert await listener._process_entry(entry_id, _stop_command_fields()) is False

    # Still failing after the whole retry period: acknowledged, i.e. given up.
    listener._first_failure_mono[entry_id] -= commands_module.COMMAND_RETRY_MAX_AGE_SEC + 1
    assert await listener._process_entry(entry_id, _stop_command_fields()) is True
    assert entry_id not in listener._first_failure_mono


@pytest.mark.asyncio
async def test_commands_listener_keeps_an_old_postponed_command_for_redelivery(monkeypatch):
    handler = AsyncMock(side_effect=commands_module.CommandPostponed("liveness unknown"))
    monkeypatch.setattr(commands_module, "handle_task_stop", handler)
    entry_id = _stream_id(commands_module.COMMAND_RETRY_MAX_AGE_SEC * 3)
    client = _FakeCommandsRedis(entries=[(entry_id, _stop_command_fields())], pending=1)

    listener = await _run_commands_listener_once(monkeypatch, client)

    assert client.xack_ids == []
    assert listener.backlog_is_clear() is False

    # Once the handler can decide, the retry bookkeeping is dropped.
    handler.side_effect = None
    assert await listener._process_entry(entry_id, _stop_command_fields()) is True
    assert listener._first_failure_mono == {}


@pytest.mark.asyncio
async def test_commands_listener_backlog_is_not_clear_while_a_delivered_entry_is_handled(
    monkeypatch,
):
    listener = commands_module.CommandsStreamListener()
    seen_during_handling: list[bool] = []

    async def _slow_handler(_command) -> None:
        seen_during_handling.append(listener.backlog_is_clear())
        listener._shutdown_event.set()

    monkeypatch.setattr(commands_module, "handle_task_stop", _slow_handler)
    client = _FakeCommandsRedis(entries=[(_stream_id(0), _stop_command_fields())])
    monkeypatch.setattr(commands_module.redis, "Redis", lambda **_kwargs: client)
    # The previous poll was empty.
    listener._backlog_clear = True
    listener._backlog_checked_mono = time.monotonic()

    await listener._listen()

    assert seen_during_handling == [False]


@pytest.mark.asyncio
async def test_commands_listener_reports_a_clear_backlog_only_after_an_empty_poll(monkeypatch):
    monkeypatch.setattr(commands_module, "handle_task_stop", AsyncMock())

    assert commands_module.CommandsStreamListener().backlog_is_clear() is False

    # Second poll is empty and nothing waits for redelivery.
    client = _FakeCommandsRedis(entries=[(_stream_id(0), _stop_command_fields())])
    listener = await _run_commands_listener_once(monkeypatch, client)
    assert listener.backlog_is_clear() is True

    # The state expires when the listener stops polling.
    listener._backlog_checked_mono -= commands_module.BACKLOG_STATE_MAX_AGE_SEC + 1
    assert listener.backlog_is_clear() is False

    # An empty poll is not enough while an entry waits for redelivery.
    client = _FakeCommandsRedis(entries=[], pending=1)
    listener = await _run_commands_listener_once(monkeypatch, client)
    assert listener.backlog_is_clear() is False
