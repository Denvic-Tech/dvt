from datetime import UTC, datetime

import pytest
import tzdata

from core.time_zones import (
    time_zone_catalog,
    time_zone_rules_version,
    validate_time_zone,
    zone_info,
)


def test_all_offline_zone_names_resolve_and_links_canonicalize():
    catalog = time_zone_catalog()
    assert catalog[0] == "UTC"
    assert {"Europe/Moscow", "Europe/Berlin", "Asia/Kathmandu"} <= set(catalog)
    assert all(zone_info(key).key == key for key in catalog)
    assert validate_time_zone("US/Eastern") == "America/New_York"
    assert validate_time_zone("Etc/UTC") == "UTC"
    assert time_zone_rules_version() == tzdata.IANA_VERSION
    assert datetime(2026, 7, 1, tzinfo=UTC).astimezone(zone_info("Asia/Kathmandu")).minute == 45


@pytest.mark.parametrize("value", ["", "+03:00", "GMT", "PST", "CET", "Etc/GMT-3", "UTC+3",
                                   "Europe/Unknown", "/etc/localtime", "../Europe/London", 3, None])
def test_invalid_zone_is_never_used_as_a_path(value):
    with pytest.raises(ValueError):
        validate_time_zone(value)
