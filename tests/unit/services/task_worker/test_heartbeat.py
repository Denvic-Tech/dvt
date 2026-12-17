import pytest

from services.task_worker import heartbeat as heartbeat_module, supervisor
from services.task_worker.schemas import HeartbeatPayload


@pytest.fixture
def record(monkeypatch) -> supervisor.ExecutionRecord:
    record = supervisor.ExecutionRecord()
    monkeypatch.setattr(supervisor, "_record", record)
    return record


async def _capture_single_heartbeat(monkeypatch, *, is_ready=True):
    sender = heartbeat_module.HeartbeatSender(is_ready=lambda: is_ready)
    payloads: list[HeartbeatPayload] = []

    async def _publish(_channel, payload):
        payloads.append(HeartbeatPayload.model_validate_json(payload))
        sender._shutdown_event.set()

    monkeypatch.setattr(sender, "_publish", _publish)
    monkeypatch.setattr(heartbeat_module, "get_sys_info", lambda: None)
    monkeypatch.setattr(heartbeat_module, "get_worker_id", lambda: "worker-test")
    await sender._run_loop()
    assert len(payloads) == 1
    return payloads[0]


@pytest.mark.asyncio
async def test_idle_heartbeat_reports_one_available_execution_slot(monkeypatch, record):
    payload = await _capture_single_heartbeat(monkeypatch)

    assert payload.active_task_id is None
    assert payload.is_busy is False
    assert payload.available_slots == 1


@pytest.mark.asyncio
async def test_busy_heartbeat_reports_active_task_and_no_available_slots(monkeypatch, record):
    record.accept(request_id="task-running", task_name="task_worker.handle_task", child_pid=7)
    record.claim(task_id="task-running", child_pid=7)

    payload = await _capture_single_heartbeat(monkeypatch)

    assert payload.active_task_id == "task-running"
    assert payload.is_busy is True
    assert payload.available_slots == 0


@pytest.mark.asyncio
async def test_idle_worker_without_ready_consumer_reports_no_capacity(monkeypatch, record):
    payload = await _capture_single_heartbeat(monkeypatch, is_ready=False)
    assert payload.active_task_id is None
    assert payload.is_busy is False
    assert payload.available_slots == 0


@pytest.mark.asyncio
async def test_dependency_install_heartbeat_is_busy_without_an_active_task(monkeypatch, record):
    record.accept(
        request_id="celery-id", task_name="task_worker.install_extension_deps", child_pid=7
    )

    payload = await _capture_single_heartbeat(monkeypatch)

    assert payload.active_task_id is None
    assert payload.is_busy is True
    assert payload.available_slots == 0


@pytest.mark.asyncio
async def test_failed_publish_is_one_bounded_attempt_and_the_next_interval_sends_again(monkeypatch):
    sender = heartbeat_module.HeartbeatSender(is_ready=lambda: True)
    attempts: list[str] = []

    def _publish(_channel, payload):
        attempts.append(payload)
        if len(attempts) == 1:
            raise ConnectionError("valkey is down")

    monkeypatch.setattr(sender._redis, "publish", _publish)

    await sender._publish("workers.heartbeat", "first")
    assert attempts == ["first"]
    assert sender._publish_failing is True

    await sender._publish("workers.heartbeat", "second")
    assert attempts == ["first", "second"]
    assert sender._publish_failing is False


def test_heartbeat_client_never_waits_longer_than_the_socket_timeout():
    sender = heartbeat_module.HeartbeatSender(is_ready=lambda: True)
    connection_kwargs = sender._redis.connection_pool.connection_kwargs

    assert connection_kwargs["socket_timeout"] == heartbeat_module.SOCKET_TIMEOUT_SEC
    assert connection_kwargs["socket_connect_timeout"] == heartbeat_module.SOCKET_TIMEOUT_SEC
    # No client-library retries or back-off between attempts.
    assert connection_kwargs["retry"]._retries == 0
