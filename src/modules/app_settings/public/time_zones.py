"""Uncached, non-secret snapshot for profile and scheduling decisions."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..infra.db_models import AppSettingValueRecord
from ..infra.mappers import SettingValueCodec

INSTANCE_ZONE_KEY = "runtime.time_zone"
ZONED_WRITES_KEY = "runtime.zoned_schedules_enabled"


@dataclass(frozen=True)
class TimeZoneSettings:
    time_zone: str = "UTC"
    revision: int = 0
    zoned_schedules_enabled: bool = False
    source: str = "default"


async def get_time_zone_settings(session: AsyncSession, *, lock: bool = False) -> TimeZoneSettings:
    setting = AppSettingValueRecord
    query = select(setting.key, setting.value, setting.version, setting.updated_by).where(
        setting.key.in_((INSTANCE_ZONE_KEY, ZONED_WRITES_KEY))
    )
    if lock:
        query = query.order_by(setting.key).with_for_update(read=True)
    rows = {row.key: row for row in (await session.execute(query)).all()}
    instance = rows.get(INSTANCE_ZONE_KEY)
    gate = rows.get(ZONED_WRITES_KEY)
    codec = SettingValueCodec()
    source = (instance.updated_by or "") if instance else ""
    return TimeZoneSettings(
        time_zone=codec.loads(instance.value) if instance else "UTC",
        revision=instance.version if instance else 0,
        zoned_schedules_enabled=gate is not None and codec.loads(gate.value) is True,
        source=source.removeprefix("setup:") if source.startswith("setup:") else (
            "manual" if instance else "default"
        ),
    )


async def initialize_time_zone(
    session: AsyncSession, *, candidate: str, source: str, server_zone: str | None,
    upgrading: bool = False,
) -> bool:
    """Persist a default once. Completed installations never inherit the current host."""
    from core.time_zones import validate_time_zone

    from src.modules.user.infra.db_models import UserRecord

    from ..infra.repositories.settings import insert_initial_time_zone

    if (await get_time_zone_settings(session)).revision:
        return False
    # 0037 creates a default organization even on a completely fresh database.
    if upgrading or await session.scalar(select(UserRecord.id).limit(1)):
        name, origin = "UTC", "upgrade"
    elif source == "explicit" and candidate:
        name, origin = validate_time_zone(candidate), "explicit"
    else:
        name, origin = "UTC", "fallback"
        for value, label in ((candidate, "host"), (server_zone, "server")):
            if value:
                try:
                    name = validate_time_zone(value)
                except ValueError:
                    continue
                origin = label
                break
    return await insert_initial_time_zone(session, name=name, source=origin)
