"""Peak memory per request, sampled in the MainProcess and shared with the execution process.

A sampler thread in the prefork MainProcess reads the worker container's working memory every
100 ms and keeps the peak per request (request id and pid of its execution process). It
publishes the running request's peak in a small block of anonymous shared memory created before
the pool forks; the execution process only reads it.

Fork safety: the MainProcess forks after every task. The sampler thread therefore takes no
lock and does not log through loguru: it reads cgroup files, replaces one immutable tuple and
writes the shared block. The block has no lock either; a killed reader leaves nothing held.
"""
from __future__ import annotations

import contextlib
import mmap
import os
import struct
import threading
import time
from collections.abc import Callable

# Block layout, little-endian signed 64-bit words at fixed offsets:
#   0: sequence (odd while the sampler writes), 8: pid, 16: peak bytes.
_WORD = struct.Struct("<q")
_SEQUENCE, _PID, _PEAK = 0, 8, 16
_READ_ATTEMPTS = 3


def _write_stderr(message: str) -> None:
    with contextlib.suppress(OSError):
        os.write(2, f"task-worker-memory-sampler pid={os.getpid()}: {message}\n".encode(
            "utf-8", "replace"
        ))


class PeakBlock:
    """One page of anonymous shared memory holding the running request's peak.

    Written only by the sampler thread, as a sequence lock: the sequence turns odd, pid and
    peak are written, the sequence turns even. A reader takes the values only when it saw the
    same even sequence before and after reading them and the pid is its own. A torn or foreign
    block therefore reads as None, never as another request's peak.
    """

    def __init__(self, buffer: mmap.mmap) -> None:
        self._buffer = buffer

    @classmethod
    def create(cls) -> PeakBlock:
        # Anonymous mappings are shared with forked children (MAP_SHARED on Unix).
        return cls(mmap.mmap(-1, mmap.PAGESIZE))

    def publish(self, *, pid: int, peak_bytes: int) -> None:
        sequence = self._load(_SEQUENCE)
        self._store(_SEQUENCE, sequence + 1)
        self._store(_PID, pid)
        self._store(_PEAK, peak_bytes)
        self._store(_SEQUENCE, sequence + 2)

    def read(self, pid: int) -> int | None:
        for _ in range(_READ_ATTEMPTS):
            before = self._load(_SEQUENCE)
            if before % 2:
                continue
            owner, peak = self._load(_PID), self._load(_PEAK)
            if self._load(_SEQUENCE) != before:
                continue
            return peak if owner == pid and peak >= 0 else None
        return None

    def _load(self, offset: int) -> int:
        return _WORD.unpack_from(self._buffer, offset)[0]

    def _store(self, offset: int, value: int) -> None:
        _WORD.pack_into(self._buffer, offset, value)


RequestKey = tuple[str, int | None]


class MemorySampler:
    THREAD_NAME = "task-worker-memory-sampler"
    INTERVAL_SEC = 0.1
    RECENT_REQUESTS = 2

    def __init__(
        self,
        *,
        working_memory: Callable[[], int | None],
        current_request: Callable[[], RequestKey | None],
        block: PeakBlock | None,
    ) -> None:
        self._working_memory = working_memory
        self._current_request = current_request
        self._block = block
        # (request key, peak bytes) of the last sampled requests, newest last. Replaced as a
        # whole in one assignment, so the supervisor thread reads it without a lock.
        self._recent: tuple[tuple[RequestKey, int], ...] = ()
        self._reported: set[str] = set()
        self._thread: threading.Thread | None = None
        self._stopping = False

    def peak_of(self, request_id: str, pid: int | None) -> int | None:
        for key, peak in self._recent:
            if key == (request_id, pid):
                return peak
        return None

    def sample_once(self) -> None:
        request = self._current_request()
        if request is None:
            return
        sample = self._working_memory()
        if sample is None:
            self._report_once("unavailable", "working memory cannot be read; no peak recorded")
            return
        recent = self._recent
        if recent and recent[-1][0] == request:
            previous = recent[-1][1]
            if sample <= previous:
                return
            peak = sample
            self._recent = (*recent[:-1], (request, peak))
        else:
            peak = sample
            self._recent = (*recent, (request, peak))[-self.RECENT_REQUESTS:]
        pid = request[1]
        if self._block is not None and pid is not None:
            self._block.publish(pid=pid, peak_bytes=peak)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=self.THREAD_NAME, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stopping = True
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stopping:
            try:
                self.sample_once()
            except Exception as exc:
                self._report_once("failed", f"sampling failed: {exc!r}")
            time.sleep(self.INTERVAL_SEC)

    def _report_once(self, kind: str, message: str) -> None:
        if kind not in self._reported:
            self._reported.add(kind)
            _write_stderr(message)


# --- process-wide wiring -------------------------------------------------------------

_block: PeakBlock | None = None


def open_peak_block() -> PeakBlock:
    """Create the block in the prefork MainProcess before the pool forks."""
    global _block  # noqa: PLW0603 - MainProcess runtime binding inherited by children.
    if _block is None:
        _block = PeakBlock.create()
    return _block


def read_published_peak() -> int | None:
    """Execution process: the peak the MainProcess published for this process, or None."""
    block = _block
    if block is None:
        return None
    try:
        return block.read(os.getpid())
    except Exception:
        return None
