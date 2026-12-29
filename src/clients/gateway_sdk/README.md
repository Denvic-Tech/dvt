# Gateway SDK

Async-first Python SDK for `services/gateway`, with a mirrored sync client.

## Install Context

This package lives inside the DVT repository at `src/clients/gateway_sdk`.

## Quick Start

```python
from src.clients.gateway_sdk import DVTClient


async def main() -> None:
    client = DVTClient(
        base_url="http://127.0.0.1:8200/api",
        username="admin@example.com",
        password="Secret123",
        timeout=30.0,
    )

    try:
        created = await client.db_connections.create(
            data={
                "name": "sdk-postgres",
                "kind": "sql",
                "type": "postgres",
                "driver": "psycopg",
                "properties": {
                    "host": "127.0.0.1",
                    "port": 5432,
                    "username": "postgres",
                    "database": "postgres",
                },
                "secrets": {
                    "password": "postgres",
                },
            }
        )

        same_connection = await client.db_connections.retrieve(id=created.id)
        health = await client.db_connections.check_by_id(connection_id=created.id, data={})
        print(same_connection.name, health.connected)
    finally:
        await client.aclose()
```

## Public API Token Flow

```python
from src.clients.gateway_sdk import DVTClient


async def main() -> None:
    client = DVTClient(
        base_url="http://127.0.0.1:8200/api",
        api_token="public-token",
    )

    try:
        organizations = await client.public.organizations.list()
        db_connections = await client.public.db_connections.list(type="postgres")
        print(len(organizations), len(db_connections))
    finally:
        await client.aclose()
```

`api_token` is intended for `/public/*` routes. Private routes should use `username/password` or `access_token`.

## Sync Client

```python
from src.clients.gateway_sdk import DVTSyncClient


with DVTSyncClient(
    base_url="http://127.0.0.1:8200/api",
    access_token="access-token",
) as client:
    config = client.system.runtime_config()
    print(config)
```

## Notable Behaviors

- `client.auth.*` is implemented manually because the mounted auth app returns envelopes that are not fully described by OpenAPI.
- `client.store.set(...)` sends raw UTF-8 body content.
- `client.storage.download.file(...)` and `client.projects.dataframe.download(...)` return `BinaryPayload`.
- Generated resource methods now follow Gateway path structure more closely, for example:
  - `client.storage.upload.file(...)`
  - `client.storage.download.file(...)`
  - `client.projects.tasks.new(...)`
  - `client.projects.cache.clear.execute(...)`
  - `client.app_settings.fields.required.list()`
- Endpoints whose literal path collides with another route may keep a disambiguating name, for example `client.db_connections.check_by_id(...)`.

## Calendar schedules and personal time zones

Use a private account with schedule permission. The synchronous client exposes the same methods without `await`.
The calls below assume the caller has already reviewed the proposed dates and wants a new schedule.

```python
from src.clients.gateway_sdk.generated.models import (
    ProjectScheduleV2Request,
    SchedulePreviewRequest,
    UserTimeZoneUpdate,
)

zones = await client.user.time_zones()
profile = await client.user.update_time_zone(
    data=UserTimeZoneUpdate(mode="named", time_zone="Europe/Berlin"),
)
calendar = client.projects.scheduler.v2
caps = await calendar.capabilities()
if not caps.zoned_schedules_enabled:
    raise RuntimeError("This installation has not enabled local schedules")
request = SchedulePreviewRequest(
    project_id=project_id, cron="0 9 * * MON", time_zone=profile.time_zone,
)
preview = await calendar.preview(data=request)
for occurrence in preview.next_runs:
    print(occurrence.local_time, occurrence.planned_at)
saved = await calendar.schedule.create(
    data=ProjectScheduleV2Request(**request.model_dump(), preview_token=preview.preview_token)
)
```

Use `calendar.scheduled()` to refresh a row. Pass its `row_version` as `expected_row_version` to
`calendar.schedule.update(id=..., data=...)` and `calendar.schedule.delete(id=..., expected_row_version=...)`.
Treat the value as opaque. Deleting and recreating a schedule invalidates earlier versions.
Changing cron or zone and enabling a rule require a current preview token. A 409 means the client should
read current state and review again. Never resubmit a zoned rule through legacy UTC methods.
Closing activation leaves accepted rules running.

Superadmins can call `calendar.suspend(id=..., data={"expected_row_version": version, "reason": reason})`
to temporarily stop future occurrences. A null reason resumes without replaying missed times. Normal
disable cancels pending retries. For historical holds, use `client.projects.scheduler.clock_holds.list()`
and, only with independent evidence, `.resolve(run_id=..., data=ClockCorrection(...))`.
Corrections require an offset-aware instant, original source zone, evidence reference and unchanged fingerprint.

See [calendar behavior and run expressions](../../../docs/schedule-time.md) for execution semantics.
