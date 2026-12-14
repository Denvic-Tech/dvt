from __future__ import annotations

import os
import time

import pytest

from services.task_worker import memory_sampler
from services.task_worker.memory_sampler import MemorySampler, PeakBlock

MIB = 1024**2


class _Source:
    """Injected working memory and current request, set by the test."""

    def __init__(self) -> None:
        self.sample: int | None = 0
        self.request: tuple[str, int | None] | None = None

    def sampler(self, block: PeakBlock | None = None) -> MemorySampler:
        return MemorySampler(
            working_memory=lambda: self.sample,
            current_request=lambda: self.request,
            block=block,
        )


@pytest.fixture
def block():
    created = PeakBlock.create()
    yield created
    created._buffer.close()


def test_peak_is_kept_per_request(block):
    source = _Source()
    sampler = source.sampler(block)

    source.request = ("t1", 11)
    for sample in (100 * MIB, 300 * MIB, 200 * MIB):
        source.sample = sample
        sampler.sample_once()

    assert sampler.peak_of("t1", 11) == 300 * MIB
    assert block.read(11) == 300 * MIB

    source.request, source.sample = ("t2", 12), 150 * MIB
    sampler.sample_once()

    assert sampler.peak_of("t2", 12) == 150 * MIB
    assert sampler.peak_of("t1", 11) == 300 * MIB
    assert block.read(12) == 150 * MIB
    assert block.read(11) is None  # the block belongs to the running request only


def test_only_the_last_two_requests_are_kept():
    source = _Source()
    sampler = source.sampler()
    for request in (("t1", 11), ("t2", 12), ("t3", 13)):
        source.request = request
        sampler.sample_once()

    assert sampler.peak_of("t1", 11) is None
    assert sampler.peak_of("t2", 12) is not None
    assert sampler.peak_of("t3", 13) is not None
    assert sampler.peak_of("t3", 99) is None  # another process for the same request id


def test_nothing_is_sampled_between_requests_and_a_failed_read_is_reported_once(capfd):
    source = _Source()
    sampler = source.sampler()
    sampler.sample_once()
    assert sampler.peak_of("t1", 11) is None

    source.request, source.sample = ("t1", 11), None
    sampler.sample_once()
    sampler.sample_once()

    assert sampler.peak_of("t1", 11) is None
    assert capfd.readouterr().err.count("working memory cannot be read") == 1


def test_block_reads_none_for_a_foreign_pid_or_an_inconsistent_block(block):
    assert block.read(os.getpid()) is None  # nothing published yet

    block.publish(pid=21, peak_bytes=5 * MIB)
    assert block.read(21) == 5 * MIB
    assert block.read(22) is None

    block._store(memory_sampler._SEQUENCE, 7)  # a write in progress
    assert block.read(21) is None


def test_block_read_rejects_values_changed_while_it_read(block, monkeypatch):
    block.publish(pid=21, peak_bytes=5 * MIB)
    loads = iter([2, 21, 5 * MIB, 4] * memory_sampler._READ_ATTEMPTS)
    monkeypatch.setattr(block, "_load", lambda _offset: next(loads))

    assert block.read(21) is None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_forked_process_reads_the_peak_published_for_it(monkeypatch, block):
    monkeypatch.setattr(memory_sampler, "_block", block)
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the forked child
        try:
            os.close(read_fd)
            deadline = time.monotonic() + 5
            while (peak := memory_sampler.read_published_peak()) is None:
                if time.monotonic() > deadline:
                    break
            os.write(write_fd, str(peak).encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    block.publish(pid=pid + 1, peak_bytes=1)  # another process's value is never taken
    block.publish(pid=pid, peak_bytes=42 * MIB)
    try:
        assert os.read(read_fd, 32) == str(42 * MIB).encode()
    finally:
        os.waitpid(pid, 0)
        os.close(read_fd)


def test_without_a_block_the_execution_process_reads_none(monkeypatch):
    monkeypatch.setattr(memory_sampler, "_block", None)
    assert memory_sampler.read_published_peak() is None
