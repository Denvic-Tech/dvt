# Event clocks, retry holds and historical conversion

## What changes at revision 0077

DVT retains the original timestamp columns and adds nullable PostgreSQL `timestamptz`
columns ending in `_utc` to 34 metadata fields. The two fields in the legacy
`db_connections` table stay untouched. Browser, host and user preferences
are never used as evidence about these records. Business row values, ETL connections,
epoch-based expiry values and existing aware fields do not need this conversion.

A clock with a shadow has a known instant. An original reading without a shadow
has unknown provenance. A missing optional reading remains missing. New metadata
connections use UTC and mark the writer through libpq options. Revision 0077 pairs
raw SQL writes from this writer, projects explicitly paired instants to naive UTC
for compatibility and clears stale shadows when a legacy writer changes a raw field.
Application ORM writes also supply the pair before flush. Keep connections to source
and destination databases independent.

Before upgrading, inventory database session zones for every historical writer and
its effective period. Use release records, logs, verified offsets and known event
IDs to establish a common convention. If the evidence is inconclusive, preserve the
original value. The PostgreSQL session used today cannot establish past writer behavior.

## Active schedules

The scheduler checks active chains before its first poll. A retry without a verified
deadline or a missing task without a verified lease origin remains on hold. The chain
continues to prevent overlapping occurrences. Already linked attempts reconcile by
run ID and attempt number. Maintenance and worker reconfiguration keep their existing
admission rules.

In Schedule Projects, administrators can inspect the original reading, verify the
corresponding source zone and offset, and submit the instant and evidence reference.
The comparison uses the historical source zone, independently of the account and
schedule zones. A value during a repeated hour requires the correct occurrence. A
nonexistent local time cannot be converted with only that zone. Leave it on hold
until the source convention can be established. Never disable a schedule to mark a
hold because this also cancels the active chain.

The Gateway endpoints use the existing schedule permission and organization scope.

- `GET /projects/scheduler/clock-holds?limit=100` lists active holds. Use the last
  run ID as `after` for the next page.
- `POST /projects/scheduler/clock-holds/{run_id}/resolve` accepts the list fingerprint,
  an explicit offset-bearing `instant`, the named `source_zone` and `evidence`.
  A successful response is 204. The system records the actor from the session.
  A 409 requires a fresh read. If a call times out, check the chain before retrying.

A corrected overdue retry may start immediately. Review the resulting task and any
external ETL writes. Do not manually enqueue another copy. The chain ID, budget,
original reading and schedule policy remain intact.

## Online indexes and historical batches

Run the following commands inside the matching Gateway image, using its normal
metadata connection. The commands target that installation. The status command
scans each affected table once and can add I/O load.

```sh
python -m services.gateway.event_clocks status
python -m services.gateway.event_clocks indexes
python -m services.gateway.event_clocks status
```

The index builder uses a dedicated PostgreSQL advisory lock and concurrent builds
outside the atomic release migration. An interrupted build can be retried. Inspect
the reported index validity before read cutover. Investigate conflicting index
definitions independently. The status report includes active holds and counts of
absent and unresolved values. Unresolved logs and ERROR logs are exempt from
automatic retention. Budget disk space and track unresolved volume until reviewed.

Use a history batch only if **every** writer for the selected table and field used
the stated convention over the entire half-open interval of original wall-clock
readings. Never run overlapping, mixed-source data as one cohort. The following
example uses synthetic evidence and an example range.

```sh
python -m services.gateway.event_clocks backfill \
  --batch-id example-logs-2026-01 --table logs --field created_at \
  --zone Europe/Moscow --start 2026-01-01T00:00 --end 2026-02-01T00:00 \
  --actor example-operator --evidence example-release-record-45 \
  --verified-cohort --limit 200 --steps 1
```

The range has no offset. Use `UTC` only when independently verified. Keep secrets
out of evidence references. Each page commits the paired values, audit rows,
counters and primary-key checkpoint together. Repeat the command with the same
scope and batch ID until `complete` is true. Each page examines at most `--limit`
rows in primary-key order, including records outside the selected interval. Use
`--steps` and `--pause-ms` to bound the run and throttle it. Monitor locks, WAL,
replication lag, disk usage and request latency. On interruption, repeat the last
command. A changed zone-data version or evidence scope requires a new batch ID.

The operation never overwrites a known instant. It skips active chains and treats
ambiguous and nonexistent local times as unresolved. If a concurrent writer changes
a row, the optimistic recheck skips it. Inspect the `changed_or_active` count and
review those cohorts in a separate pass. The tables `event_clock_batches` and
`event_clock_resolutions` retain the checkpoints and evidence. MCP log readers
receiving `LOG_CURSOR_EXPIRED` must restart the traversal. Legacy cursors keep their
original clock and ID ordering. In the current traversal, known events are ordered by
UTC instant and ID, followed by unverified readings ordered by the original value
and ID. A cursor already in the older ID-only group completes that traversal in
ID order. The raw reading in an unverified event carries no implied offset.

## Recovery boundary

Use the managed deployment's admission freeze, verified backup, receipt and
same-operation resume procedure. The additive schema downgrade retains shadows,
audit tables and invalidation triggers to support isolated compatibility rehearsals.
It cannot make an old scheduler safe for unresolved deadlines or zoned schedules.
Do not reintroduce those executables into production. Use the installation manager
[recovery procedure](../services/installation_manager/recovery.md) for an
unrecoverable migration and reconcile post-backup effects before resuming.
