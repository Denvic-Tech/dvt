from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.orchestrator.listeners.heartbeat import HeartbeatListener


@lru_cache(maxsize=1)
def get_heartbeat_listener() -> HeartbeatListener:
    """Get the global HeartbeatListener instance."""
    # Imported here: the listeners package imports the command handlers that use this getter.
    from services.orchestrator.listeners.heartbeat import HeartbeatListener

    return HeartbeatListener()
