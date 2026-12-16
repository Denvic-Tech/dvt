"""Persist the selected IDs and progress even when a CI job is interrupted."""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
from scripts.docker.test_runner import verify_suite_counts
from testcontainers.core.labels import SESSION_ID

ROOT = Path(os.environ["DVT_TEST_ARTIFACTS"])
GROUP = os.environ["DVT_TEST_GROUP"]
warnings = Counter()


def pytest_sessionstart():
    (ROOT / "session-id").write_text(SESSION_ID, encoding="utf-8")
    (ROOT / "results.jsonl").write_text("", encoding="utf-8")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    if GROUP != "all":
        selected, deselected = [], []
        for item in items:
            oracle = "oracle" in item.nodeid.lower() and item.nodeid.startswith(
                "tests/integration/"
            )
            (selected if oracle == (GROUP == "oracle") else deselected).append(item)
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


def pytest_collection_finish(session):
    ids = [item.nodeid for item in session.items]
    (ROOT / "selected.json").write_text(json.dumps(ids, indent=2), encoding="utf-8")
    if len(ids) != len(set(ids)):
        raise pytest.UsageError("Duplicate integration test IDs")
    if GROUP != "oracle":
        try:
            counts = verify_suite_counts(ids, session.config.args)
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        if counts:
            print(f"Extension suite case counts: {counts}")
    print(f"Integration group {GROUP}: {len(ids)} cases")


def pytest_runtest_logreport(report):
    if report.when == "call" or not report.passed:
        record = {"id": report.nodeid, "phase": report.when, "outcome": report.outcome}
        with (ROOT / "results.jsonl").open("a", encoding="utf-8") as output:
            print(json.dumps(record), file=output)


def pytest_warning_recorded(warning_message):
    key = f"{warning_message.filename}:{warning_message.lineno} {warning_message.category.__name__}"
    warnings[key] += 1


def pytest_sessionfinish():
    (ROOT / "warnings.json").write_text(
        json.dumps(warnings, indent=2, sort_keys=True), encoding="utf-8"
    )
