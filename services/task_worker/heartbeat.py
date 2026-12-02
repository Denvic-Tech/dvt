import asyncio
import time
from collections.abc import Callable

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from services.task_worker.deps.system_info_manager import get_sys_info
from services.task_worker.execution_slot import get_execution_slot_snapshot
from services.task_worker.helpers import get_worker_id

from src.logger import logger
from src.modules.task_execution.infra.transport.worker_heartbeat import HeartbeatPayload
from src.pipeline.execution_mode import PipelineExecutionMode

import config

# One attempt must end well inside the Orchestrator's heartbeat timeout, so that the worker
# is heard again within one or two intervals after Valkey returns.
SOCKET_TIMEOUT_SEC = 2.0


class HeartbeatSender:
    def __init__(self, *, is_ready: Callable[[], bool]) -> None:
        self._is_ready = is_ready
        self._shutdown_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._redis = redis.Redis(
            host=config.VALKEY.VALKEY_HOST,
            port=config.VALKEY.VALKEY_PORT,
            password=config.VALKEY.VALKEY_PASSWORD,
            decode_responses=True,
            socket_connect_timeout=SOCKET_TIMEOUT_SEC,
            socket_timeout=SOCKET_TIMEOUT_SEC,
            # The send loop is the retry: the next interval publishes a fresh heartbeat.
            retry=Retry(NoBackoff(), 0),
        )
        self._publish_failing = False

    async def _publish(self, channel: str, payload: str) -> None:
        try:
            await asyncio.to_thread(self._redis.publish, channel, payload)
        except Exception as exc:
            if not self._publish_failing:
                self._publish_failing = True
                logger.warning(f"Worker heartbeat cannot be published; will keep trying: {exc}")
            return
        if self._publish_failing:
            self._publish_failing = False
            logger.info("Worker heartbeat is published again")

    async def start(self):
        if self._task:
            return
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self):
        self._shutdown_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_loop(self):
        while not self._shutdown_event.is_set():
            try:
                try:
                    system_info = get_sys_info()

                except Exception:
                    logger.exception("Failed to get system info for heartbeat")
                    system_info = None

                execution_slot = get_execution_slot_snapshot(is_ready=self._is_ready())
                payload = HeartbeatPayload(
                    worker_id=get_worker_id(),
                    capabilities=[
                        PipelineExecutionMode.FULL,
                        PipelineExecutionMode.METADATA_ONLY,
                    ],
                    max_concurrent=int(config.TASK_WORKER.TASK_WORKER_MAX_CONCURRENT),
                    timestamp=int(time.time()),
                    active_task_id=execution_slot.active_task_id,
                    is_busy=execution_slot.is_busy,
                    available_slots=execution_slot.available_slots,
                    system_info=system_info,
                )
                payload_json = payload.model_dump_json()
                await self._publish(config.CELERY.CELERY_HEARTBEAT_CHANNEL, payload_json)
            except Exception:
                logger.exception("Failed to send heartbeat")

            await asyncio.sleep(config.TASK_WORKER.TASK_WORKER_HEARTBEAT_INTERVAL)
