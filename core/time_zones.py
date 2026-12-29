"""DVT calendar rules come from the same pinned IANA data on every host."""

from functools import cache
from importlib.resources import files
from zoneinfo import ZoneInfo

import tzdata


def time_zone_rules_version() -> str:
    return tzdata.IANA_VERSION


@cache
def _names() -> dict[str, str]:
    # Use the bundled IANA links instead of guessing aliases from an offset.
    names = {"UTC": "UTC", "Etc/UTC": "UTC", "Etc/GMT": "UTC"}
    links = {}
    for line in files("tzdata.zoneinfo").joinpath("tzdata.zi").read_text().splitlines():
        if line.startswith("Z "):
            key = line.split()[1]
            if "/" in key and not key.startswith("Etc/"):
                names[key] = key
        elif line.startswith("L "):
            _, target, alias = line.split()[:3]
            if "/" in alias and not alias.startswith("Etc/"):
                links[alias] = target
    for alias, target in links.items():
        if target in names:
            names[alias] = names[target]
    return names


@cache
def time_zone_catalog() -> tuple[str, ...]:
    return ("UTC", *sorted(set(_names().values()) - {"UTC"}))


def validate_time_zone(value: str) -> str:
    if not isinstance(value, str) or value not in _names():
        raise ValueError("Choose UTC or a supported IANA time zone, e.g. Europe/Moscow")
    return _names()[value]


@cache
def _load(name: str) -> ZoneInfo:
    with files("tzdata.zoneinfo").joinpath(*name.split("/")).open("rb") as data:
        return ZoneInfo.from_file(data, key=name)


def zone_info(key: str) -> ZoneInfo:
    return _load(validate_time_zone(key))
