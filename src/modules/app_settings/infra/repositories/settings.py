from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.app_settings.domain.entities import SettingChange, SettingValue
from src.modules.app_settings.domain.registry import SettingsRegistry
from src.modules.app_settings.domain.repositories import AppSettingsRepository
from src.modules.app_settings.infra.db_models import AppSettingChangeRecord, AppSettingValueRecord
from src.modules.app_settings.infra.encryption import FernetSettingValueCipher
from src.modules.app_settings.infra.mappers import (
    SettingValueCodec,
    change_row_to_domain,
    value_row_to_domain,
)


class SQLAppSettingsRepository(AppSettingsRepository):
    def __init__(
        self,
        session: AsyncSession,
        *,
        registry: type[SettingsRegistry],
        cipher: FernetSettingValueCipher,
        codec: SettingValueCodec | None = None,
    ) -> None:
        self.session = session
        self.registry = registry
        self.cipher = cipher
        self.codec = codec or SettingValueCodec()

    async def get_values(self, keys: Iterable[str]) -> dict[str, SettingValue]:
        key_list = list(keys)
        if not key_list:
            return {}
        statement = sa.select(AppSettingValueRecord).where(AppSettingValueRecord.key.in_(key_list))
        rows = (await self.session.execute(statement)).scalars().all()
        return {
            row.key: value_row_to_domain(
                row,
                definition=self.registry.get_definition(row.key),
                registry=self.registry,
                codec=self.codec,
                decrypt_value=self.cipher.decrypt,
            )
            for row in rows
            if self.registry.contains(row.key)
        }

    async def save(
        self,
        value: SettingValue,
        *,
        changed_by: str | None = None,
        change_reason: str | None = None,
    ) -> SettingValue:
        definition = self.registry.get_definition(value.key)
        now = datetime.now(UTC)
        row = (
            await self.session.execute(
                sa.select(AppSettingValueRecord)
                .where(AppSettingValueRecord.key == value.key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().first()

        old_payload = row.value if row is not None else None
        new_payload = self.cipher.encrypt(self.codec.dumps(value.value), definition=definition)
        version = 1 if row is None else row.version + 1

        if row is None:
            row = AppSettingValueRecord(
                key=value.key,
                value=new_payload,
                version=version,
                updated_at=now,
                updated_by=changed_by,
            )
        else:
            row.value = new_payload
            row.version = version
            row.updated_at = now
            row.updated_by = changed_by

        self.session.add(row)
        self.session.add(
            AppSettingChangeRecord(
                key=value.key,
                old_value=old_payload,
                new_value=new_payload,
                changed_at=now,
                changed_by=changed_by,
                change_reason=change_reason,
            )
        )
        await self.session.flush()
        return SettingValue(
            key=value.key,
            value=value.value,
            version=version,
            updated_at=now,
            updated_by=changed_by,
        )

    async def delete(
        self,
        key: str,
        *,
        changed_by: str | None = None,
        change_reason: str | None = None,
    ) -> SettingChange | None:
        self.registry.get_definition(key)
        row = (
            await self.session.execute(sa.select(AppSettingValueRecord).where(AppSettingValueRecord.key == key))
        ).scalars().first()
        if row is None:
            return None

        now = datetime.now(UTC)
        change_row = AppSettingChangeRecord(
            key=key,
            old_value=row.value,
            new_value=None,
            changed_at=now,
            changed_by=changed_by,
            change_reason=change_reason,
        )
        self.session.add(change_row)
        await self.session.delete(row)
        await self.session.flush()
        return change_row_to_domain(
            change_row,
            definition=self.registry.get_definition(key),
            registry=self.registry,
            codec=self.codec,
            decrypt_value=self.cipher.decrypt,
        )

    async def get_history(self, key: str | None) -> list[SettingChange]:
        definitions = {item.key: item for item in self.registry.all_definitions()}
        statement = sa.select(AppSettingChangeRecord).order_by(
            AppSettingChangeRecord.changed_at.desc(), AppSettingChangeRecord.id.desc(),
        )
        if key is None:
            statement = statement.where(AppSettingChangeRecord.key.in_(definitions.keys())).limit(200)
        else:
            statement = statement.where(AppSettingChangeRecord.key == key)
        rows = (await self.session.execute(statement)).scalars()
        return [
            change_row_to_domain(
                row, definition=definitions[row.key], registry=self.registry,
                codec=self.codec, decrypt_value=self.cipher.decrypt,
            )
            for row in rows
        ]


async def insert_initial_time_zone(
    session: AsyncSession, *, name: str, source: str
) -> bool:
    """Record the winning installation choice and its history atomically."""
    if session.get_bind().dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert

    key = "runtime.time_zone"
    actor = f"setup:{source}"
    now = datetime.now(UTC)
    value = SettingValueCodec().dumps(name)
    saved = await session.scalar(
        insert(AppSettingValueRecord)
        .values(key=key, version=1, value=value, updated_at=now, updated_by=actor)
        .on_conflict_do_nothing(index_elements=["key"])
        .returning(AppSettingValueRecord.id)
    )
    if saved is None:
        return False
    session.add(
        AppSettingChangeRecord(
            key=key, new_value=value, changed_at=now, changed_by=actor,
            change_reason=f"Initial DVT time zone ({source})",
        )
    )
    return True
