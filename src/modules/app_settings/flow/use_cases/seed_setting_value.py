from __future__ import annotations

from ..providers import AppSettingsProvider
from .set_setting_value import SetSettingValueUseCase


class SeedSettingValueUseCase:
    """Write a value only when no stored row exists for the key."""

    def __init__(self, provider: AppSettingsProvider) -> None:
        self.provider = provider

    async def execute(
        self,
        key: str,
        value: object,
        *,
        changed_by: str | None = None,
        change_reason: str | None = None,
    ) -> bool:
        self.provider.registry.get_definition(key)
        existing = await self.provider.repository.get_values([key])
        if key in existing:
            return False

        await SetSettingValueUseCase(self.provider).execute(
            key,
            value,
            changed_by=changed_by,
            change_reason=change_reason,
        )
        return True
