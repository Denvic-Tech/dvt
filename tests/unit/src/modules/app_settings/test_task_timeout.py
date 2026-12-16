import pytest

from src.modules.app_settings.domain.exceptions import SettingValidationError
from src.modules.app_settings.public.constants import APP_SETTINGS_REGISTRY


def test_task_duration_is_optional_positive_seconds_and_recycling_stays_outside_settings():
    key = "runtime.max_task_duration_sec"
    values = APP_SETTINGS_REGISTRY.validate_values({})
    assert values[key] is None
    assert not any("max_tasks_per_child" in name.lower() for name in values)
    assert APP_SETTINGS_REGISTRY.validate_values({key: 30})[key] == 30
    assert APP_SETTINGS_REGISTRY.validate_values({key: None})[key] is None
    for value in (0, -1, True, 1.5, "never", 2**31):
        with pytest.raises(SettingValidationError):
            APP_SETTINGS_REGISTRY.validate_values({key: value})
