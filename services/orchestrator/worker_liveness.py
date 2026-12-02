from __future__ import annotations

from typing import TYPE_CHECKING

from src.modules.task_execution.domain.policies import heartbeat_absence_proves_worker_loss

import config

if TYPE_CHECKING:
    from services.orchestrator.listeners.heartbeat import HeartbeatListenerHealth


def worker_loss_is_provable(health: HeartbeatListenerHealth, now_ts: float) -> bool:
    """Whether a worker missing from the alive set is really gone, not merely unheard."""
    return heartbeat_absence_proves_worker_loss(
        now_ts=now_ts,
        hearing_since_ts=health.hearing_since,
        last_traffic_ts=health.last_traffic_at,
        heartbeat_timeout_sec=config.ORCHESTRATOR.ORCHESTRATOR_HEARTBEAT_TIMEOUT_SEC,
        listener_stale_after_sec=config.ORCHESTRATOR.ORCHESTRATOR_HEARTBEAT_LISTENER_STALE_AFTER_SEC,
    )
