import asyncio
import pickle
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.task import _run_instant
from src.modules.project.infra.db_models import ScheduleOccurrenceRecord
from src.modules.task_execution.domain.types import TaskSource
from src.node_dsl.input_expressions.evaluator import evaluate_input_expression
from src.node_dsl.input_expressions.run_clock import business_time, planned_time
from src.pipeline.processor import PipelineProcessor
from src.schemas.internal import NodeData, ProjectSettings, ProjectVariables, TaskInternal

DAY = datetime(2026, 1, 5, 20, 59, tzinfo=UTC)


def _task(source: TaskSource, planned: datetime | None, queued: datetime) -> TaskInternal:
    from src.node_dsl.registry import definitions, hooks, nodes
    from src.nodes.testing.simple_input import SimpleInputNode

    if SimpleInputNode.__name__ not in nodes.get_all():
        nodes.add(SimpleInputNode)
    if SimpleInputNode.__name__ not in definitions.NODE_DEFINITIONS:
        definitions.build(SimpleInputNode)
    hooks.build(SimpleInputNode)
    task = TaskInternal(
        project_id="project", task_id="task", user_id="actor", source=source,
        planned_at_utc=planned, queued_at=queued,
        pipeline={"node": NodeData(name="SimpleInputNode", inputs={"value_in": {
            "__dvt_type": "expr", "expression_kind": "template", "value": "UTC {{ planned_time() }}",
        }})},
        target_nodes=["node"],
        project_settings=ProjectSettings(store_enabled=True, ttl_time=600, workers_count=1),
        project_variables=ProjectVariables(variables={}),
    )
    return TaskInternal.model_validate_json(task.model_dump_json())


def _expression(expression: str):
    return evaluate_input_expression(expression=expression, expression_kind="single", variables={})


@pytest.mark.asyncio
async def test_stable_clock_across_midnight_retry_nested_and_manual(async_test_db_engine):
    async with AsyncSession(async_test_db_engine) as session:
        session.add(ScheduleOccurrenceRecord(
            schedule_id="s", rule_revision=1, cron="59 23 * * *", time_zone="Europe/Moscow",
            local_slot="2026-01-05T23:59", planned_at=DAY, observed_at=DAY, run_id="run", disposition="admitted",
        ))
        await session.commit()
        for delay in (timedelta(seconds=1), timedelta(minutes=5)):
            slot = await _run_instant(session, TaskSource.SCHEDULER, "run")
            task = _task(TaskSource.SCHEDULER, slot, DAY + delay)

            async def observe(**_kwargs):
                assert _expression("planned_time()") == DAY
                local = _expression("business_time('Europe/Moscow')")
                assert local.isoformat() == "2026-01-05T23:59:00+03:00"
                assert pickle.loads(pickle.dumps(local)) == DAY
                inherited = await _run_instant(session, TaskSource.NODE, None)
                child = _task(TaskSource.NODE, inherited, DAY + timedelta(days=1))
                assert child.planned_at_utc == DAY

            processor = PipelineProcessor(task=task, on_task_started=observe)
            assert (await processor.process()).success
            assert processor.nodes_outputs["node"]["value_out"].value == f"Processed: UTC {DAY}"
            with pytest.raises(ValueError, match="No known planned time"):
                planned_time()
        assert await _run_instant(session, TaskSource.SCHEDULER, "legacy") is None


@pytest.mark.asyncio
async def test_manual_queue_clock_concurrency_and_scope():
    async def sample(queued):
        task = _task(TaskSource.API, None, queued)

        async def observe(**_kwargs):
            await asyncio.sleep(0)
            assert await asyncio.to_thread(planned_time) == queued
            assert _expression("now()").utcoffset() is None
            assert _expression("utcnow()").utcoffset() == timedelta()
            with pytest.raises(ValueError):
                business_time("XYZ")

        processor = PipelineProcessor(task=task, on_task_started=observe)
        assert (await processor.process()).success
        assert processor.nodes_outputs["node"]["value_out"].value == f"Processed: UTC {queued}"

    await asyncio.gather(sample(DAY), sample(DAY + timedelta(hours=2)))
    with pytest.raises(ValueError):
        _expression("planned_time()")


def test_cache_bypass_includes_clock_expression_descendants_only():
    task = _task(TaskSource.API, None, DAY)
    task.pipeline = {
        "source": NodeData(name="clock", inputs={"at": {
            "__dvt_type": "expr", "expression_kind": "single", "value": "business_time('Asia/Tokyo')",
        }}),
        "child": NodeData(name="child", inputs={"input": {
            "__dvt_type": "link", "node_id": "source", "output_name": "output",
        }}),
        "sibling": NodeData(name="legacy", inputs={"at": {
            "__dvt_type": "expr", "expression_kind": "single", "value": "utcnow()",
        }}),
    }
    processor = PipelineProcessor(task=task)
    assert processor._clock_dependent == {"source", "child"}
    assert processor._metadata_cache_allowed_for_node("sibling")
    assert not processor._metadata_cache_allowed_for_node("child")
