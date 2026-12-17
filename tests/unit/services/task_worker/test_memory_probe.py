from __future__ import annotations

from pathlib import Path

import pytest

from services.task_worker.memory_probe import CgroupVersion, KillCounters, MemoryProbe

GIB = 1024**3


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def v2(tmp_path) -> Path:
    _write(tmp_path, "memory.current", f"{3 * GIB}\n")
    _write(
        tmp_path,
        "memory.stat",
        f"anon {2 * GIB}\nfile {GIB}\nactive_file {GIB // 4}\ninactive_file {GIB // 2}\n",
    )
    _write(tmp_path, "memory.max", f"{4 * GIB}\n")
    _write(tmp_path, "memory.events", "low 0\nhigh 0\nmax 9\noom 2\noom_kill 1\noom_group_kill 0\n")
    return tmp_path


@pytest.fixture
def v1(tmp_path) -> Path:
    _write(tmp_path, "memory/memory.usage_in_bytes", f"{3 * GIB}\n")
    _write(
        tmp_path,
        "memory/memory.stat",
        f"active_file 1\ninactive_file 1\ntotal_active_file {GIB // 4}\n"
        f"total_inactive_file {GIB // 2}\n",
    )
    _write(tmp_path, "memory/memory.limit_in_bytes", "9223372036854771712\n")
    _write(tmp_path, "memory/memory.oom_control", "oom_kill_disable 0\nunder_oom 0\noom_kill 4\n")
    return tmp_path


def test_cgroup_v2_values(v2):
    probe = MemoryProbe(v2)

    assert probe.version is CgroupVersion.V2
    assert probe.working_memory_bytes() == 3 * GIB - GIB // 4 - GIB // 2
    assert probe.memory_limit_bytes() == 4 * GIB
    assert probe.kill_counters() == KillCounters(oom_kill=1, oom=2)
    assert probe.describe() == f"cgroup v2, memory limit {4 * GIB} bytes"


def test_cgroup_v2_without_limit_and_with_more_cache_than_usage(v2):
    _write(v2, "memory.max", "max\n")
    _write(v2, "memory.stat", f"active_file {4 * GIB}\ninactive_file 0\n")
    probe = MemoryProbe(v2)

    assert probe.memory_limit_bytes() is None
    assert probe.working_memory_bytes() == 0


def test_cgroup_v1_values_use_the_hierarchical_counters(v1):
    probe = MemoryProbe(v1)

    assert probe.version is CgroupVersion.V1
    assert probe.working_memory_bytes() == 3 * GIB - GIB // 4 - GIB // 2
    assert probe.memory_limit_bytes() is None  # the "unlimited" page-rounded maximum
    assert probe.kill_counters() == KillCounters(oom_kill=4, oom=None)


def test_cgroup_v1_falls_back_to_local_file_counters_and_reads_a_limit(v1):
    _write(v1, "memory/memory.stat", "active_file 100\ninactive_file 200\n")
    _write(v1, "memory/memory.limit_in_bytes", f"{GIB}\n")
    _write(v1, "memory/memory.oom_control", "oom_kill_disable 0\nunder_oom 0\n")
    probe = MemoryProbe(v1)

    assert probe.working_memory_bytes() == 3 * GIB - 300
    assert probe.memory_limit_bytes() == GIB
    assert probe.kill_counters() is None  # old kernels have no oom_kill line


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("memory.current", "not a number\n"),
        ("memory.current", ""),
        ("memory.stat", "garbage without values\n"),
    ],
)
def test_junk_reads_as_none(v2, name, text):
    _write(v2, name, text)

    assert MemoryProbe(v2).working_memory_bytes() is None


def test_missing_files_read_as_none(v2):
    for name in ("memory.stat", "memory.max", "memory.events"):
        (v2 / name).unlink()
    probe = MemoryProbe(v2)

    assert probe.version is CgroupVersion.V2
    assert probe.working_memory_bytes() is None
    assert probe.memory_limit_bytes() is None
    assert probe.kill_counters() is None


def test_junk_limit_and_counters_read_as_none(v2):
    _write(v2, "memory.max", "-5\n")
    _write(v2, "memory.events", "oom_kill many\n")
    probe = MemoryProbe(v2)

    assert probe.memory_limit_bytes() is None
    assert probe.kill_counters() is None


def test_no_cgroup_memory_controller(tmp_path):
    probe = MemoryProbe(tmp_path)

    assert probe.version is CgroupVersion.NONE
    assert probe.working_memory_bytes() is None
    assert probe.memory_limit_bytes() is None
    assert probe.kill_counters() is None
    assert probe.describe() == "cgroup none, memory limit none"
