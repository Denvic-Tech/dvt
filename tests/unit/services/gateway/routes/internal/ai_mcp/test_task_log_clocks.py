from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from services.gateway.routes.internal.ai_mcp import tasks
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError

from src.models import ClockBatchRecord, LogRecord


@pytest.mark.asyncio
async def test_cursor_traverses_instants_then_unknowns_and_detects_clock_changes(
    async_test_db_engine, monkeypatch
):
    monkeypatch.setattr(tasks, "_get_task", AsyncMock())
    dt = datetime(2026, 1, 5, 0, 30)
    async with AsyncSession(async_test_db_engine) as session:
        for pk, offset, known in [
            ("a", 0, False), ("b", 3, True), ("c", 3, True), ("d", 6, False),
            ("z", -1, False), ("e", 6, False),
        ]:
            session.add(
                LogRecord(
                    id=pk,
                    task_id="t",
                    level="INFO",
                    service_name="example",
                    message="event",
                    created_at=dt + timedelta(hours=offset),
                    created_at_utc=dt.replace(tzinfo=UTC) if known else None,
                )
            )
        await session.commit()
        session.expire_all()

        async def read(cursor=None):
            return await tasks.get_task_logs(
                session=session, principal=None, project_id="p", task_id="t", cursor=cursor, limit=1
            )

        cursor = None
        items = []
        for _ in range(6):
            page = await read(cursor)
            cursor = page["next_cursor"]
            items.extend(page["items"])
        assert cursor is None
        assert [i["id"] for i in items] == ["b", "c", "z", "a", "d", "e"]
        assert items[0]["created_at"].endswith("+00:00")
        assert items[2]["unresolved_times"]["created_at"]["instant"] is None
        # A client on the old v2 unknown tail has already consumed "a".
        old = tasks._encode_log_cursor(None, "a", 0)
        for expected in ("d", "e", "z"):
            page = await read(old)
            assert page["items"][0]["id"] == expected
            old = page["next_cursor"]
        assert old is None
        legacy = tasks._encode_log_cursor(dt, "a")
        before = (await read())["next_cursor"]
        # Advancing a migration batch must invalidate changing canonical order only.
        await session.execute(
            sa.insert(ClockBatchRecord).values(
                id="batch", scope={"table": "logs"}, counts={"resolved": 1}, complete=True
            )
        )
        await session.commit()
        with pytest.raises(AIMCPHTTPError) as stale:
            await read(before)
        assert stale.value.detail["code"] == "LOG_CURSOR_EXPIRED"
        page = await read(legacy)
        assert page["items"][0]["id"] == "b"
        assert tasks._decode_log_cursor(page["next_cursor"])[2] is None
        assert (await read(page["next_cursor"]))["items"][0]["id"] == "c"
