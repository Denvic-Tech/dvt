"""Real fork/signal test of the worker supervisor; memory transport, no external services."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux prefork")


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("lost", "PASS mode=lost: lost execution finalized, then the worker exited"),
        ("terminate", "PASS mode=terminate: clean pid="),
    ],
)
def test_dead_execution_process_closes_the_worker_only_when_unclean(mode, expected):
    probe = Path(__file__).with_name("_supervisor_prefork_probe.py")
    root = Path(__file__).resolve().parents[4]
    result = subprocess.run(
        [sys.executable, str(probe), mode],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(root), str(root / "contracts" / "src"))),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr[-5000:]
    assert expected in result.stdout
