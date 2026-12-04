"""Read the memory counters of the cgroup the worker runs in.

Inside a container ``/sys/fs/cgroup`` is the container's own cgroup. cgroup v2 is fully
supported; cgroup v1 is read for observation (no limit-hit counter); anything else is "none".
Every read returns None instead of raising, and uses plain ``os.open``/``os.read``: the
sampler calls it every 100 ms from a thread of a process that forks, so it takes no lock.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

DEFAULT_CGROUP_ROOT = "/sys/fs/cgroup"
# cgroup v1 reports "no limit" as a page-rounded maximum near 2**63.
_V1_UNLIMITED_BYTES = 2**60
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class CgroupVersion(StrEnum):
    V2 = "v2"
    V1 = "v1"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class KillCounters:
    """Cumulative kernel OOM counters of the cgroup; None where the cgroup has none.

    ``oom_kill``: processes killed by the OOM killer in this cgroup. ``oom``: times this
    cgroup's own limit was hit (cgroup v2 only).
    """

    oom_kill: int | None
    oom: int | None


class MemoryProbe:
    def __init__(self, root: str | os.PathLike[str] = DEFAULT_CGROUP_ROOT) -> None:
        root = Path(root)
        if (root / "memory.current").is_file():
            self.version = CgroupVersion.V2
            self._usage = root / "memory.current"
            self._stat = root / "memory.stat"
            self._limit = root / "memory.max"
            self._events = root / "memory.events"
        elif (root / "memory" / "memory.usage_in_bytes").is_file():
            self.version = CgroupVersion.V1
            self._usage = root / "memory" / "memory.usage_in_bytes"
            self._stat = root / "memory" / "memory.stat"
            self._limit = root / "memory" / "memory.limit_in_bytes"
            self._events = root / "memory" / "memory.oom_control"
        else:
            self.version = CgroupVersion.NONE

    def working_memory_bytes(self) -> int | None:
        """Usage minus the file cache (active and inactive file pages); never negative."""
        if self.version is CgroupVersion.NONE:
            return None
        usage = _parse_int(_read(self._usage))
        stat = _parse_keyed(_read(self._stat))
        if usage is None or stat is None:
            return None
        if self.version is CgroupVersion.V2:
            active, inactive = stat.get("active_file"), stat.get("inactive_file")
        else:
            active = stat.get("total_active_file", stat.get("active_file"))
            inactive = stat.get("total_inactive_file", stat.get("inactive_file"))
        if active is None or inactive is None:
            return None
        return max(usage - active - inactive, 0)

    def memory_limit_bytes(self) -> int | None:
        """The cgroup's memory limit; None when unlimited or unreadable."""
        if self.version is CgroupVersion.NONE:
            return None
        text = _read(self._limit)
        if self.version is CgroupVersion.V2 and text is not None and text.strip() == b"max":
            return None
        limit = _parse_int(text)
        if limit is None or (self.version is CgroupVersion.V1 and limit >= _V1_UNLIMITED_BYTES):
            return None
        return limit

    def kill_counters(self) -> KillCounters | None:
        """None when the cgroup offers no counters or they cannot be read."""
        if self.version is CgroupVersion.NONE:
            return None
        values = _parse_keyed(_read(self._events))
        if values is None or "oom_kill" not in values:
            return None
        if self.version is CgroupVersion.V2:
            return KillCounters(oom_kill=values["oom_kill"], oom=values.get("oom"))
        return KillCounters(oom_kill=values["oom_kill"], oom=None)

    def describe(self) -> str:
        """For the start-up log line, e.g. "cgroup v2, memory limit 943718400 bytes"."""
        limit = self.memory_limit_bytes()
        limit_text = "none" if limit is None else f"{limit} bytes"
        return f"cgroup {self.version.value}, memory limit {limit_text}"


def _read(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | _O_CLOEXEC)
    except OSError:
        return None
    try:
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _parse_int(text: bytes | None) -> int | None:
    if text is None:
        return None
    try:
        value = int(text.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _parse_keyed(text: bytes | None) -> dict[str, int] | None:
    """``key value`` lines, as in ``memory.stat`` and ``memory.events``; junk lines skipped."""
    if text is None:
        return None
    values: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            values[parts[0].decode("ascii")] = int(parts[1])
        except (UnicodeDecodeError, ValueError):
            continue
    return values
