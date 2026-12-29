# Project calendar and execution time

DVT stores a recurring five-field cron and a concrete IANA zone on each schedule.
An installation or personal preference suggests a zone for a new rule. Changing either
preference leaves saved rules alone. Legacy schedules use UTC, including disabled ones.
The day-of-week field starts at Monday (0). Prefer weekday names for custom expressions.

## Choosing the default

| Setting | Applies to | How to change it |
| --- | --- | --- |
| Installation | Inherited displays and new schedule suggestions | A superadmin can set `runtime.time_zone` under General. Reset stores UTC. |
| Personal | The signed-in account's display and suggestions | In Preferences select the installation, the device or a named region. Master Forms-only users can also reach this control from their catalog. |
| Schedule | The local time of every occurrence of that rule | In Schedule Projects edit the time and the region together, review the forecast and confirm. |

For a new installation, pass `--time-zone Europe/Moscow` to the installer to set the
initial region explicitly. Otherwise the launcher tries the host name from the zoneinfo
link or system settings. If unavailable the Gateway can use a supported server `TZ`
and ultimately UTC. Direct Compose deployments can supply `DVT_INITIAL_TIME_ZONE`
on first bootstrap. The setup administrator can override the suggestion. These inputs
do not override a stored value on restart. An existing installation without a choice
starts at UTC. Existing accounts follow their device and new accounts inherit the installation.

For example, a job scheduled at 06:00 UTC to compensate for Moscow time will keep
that rule after upgrade. With zoned writes enabled, set both 09:00 and Europe/Moscow
to preserve its current instant. Changing just the region would instead schedule 06:00
in Moscow, three hours earlier. Review seasonal examples for regions that observe DST.

## Token expiration

The selected through-date includes the whole calendar day in the chosen display
zone. The stored epoch is the start of the next day, which is excluded. The
30-day, 90-day and one-year presets retain the local clock time in that zone.
When the target time occurs twice the earlier instant wins. When a transition
skips the target time, the preset advances by the size of the gap. A skipped
calendar date requires another selection. The stored expiration stays fixed
when the account changes zones.

## Planning a run

Use the scheduler v2 preview before saving. For stepped weekday ranges use numeric
values, such as `0-4/2`. In older rules APScheduler interpreted `MON-FRI/2` as
every weekday. DVT preserves those saved rules and rejects the ignored suffix on
a new v2 rule. Review the local clock, offset, UTC instant,
skipped dates and repeated-hour policy. A Berlin 09:00 rule fires at 08:00Z in January
and 07:00Z in July. A nonexistent local minute is skipped. A repeated minute runs only
at its first instant. The same policy applies to hourly, weekly and custom cron.

The API returns a preview token for the submitted project, rule, time-zone data version,
optional installation revision and upcoming instants. If those inputs change, refresh
the preview. An explicit installation suggestion should send the selected zone together
with the installation revision as a string. An explicit personal choice can omit the revision.

Read `row_version` from the latest schedule response and send that exact number as
`expected_row_version` for edits, toggles, suspension and deletion. It identifies both
the schedule and its revision. A stale editor, including one opened before the schedule
was deleted and recreated, receives a conflict and must reload the saved rule.

The project scheduler owns the durable UTC cursor. At its wakeup it checks the current
rule ID, revision and due instant before recording a civil slot. An occurrence can admit
one retry chain. Its retries share the original planned time. Worker drain can postpone
the first attempt. Deployment maintenance, an existing chain and lateness beyond the
one-second grace can skip a fire. The scheduler reconstructs missing registrations from
PostgreSQL and skips elapsed outage windows. It does not replay past work automatically.

A trigger time is different from worker start. Compare `latest_occurrence.planned_at`,
`observed_at`, the chain and task queue/start/finish timestamps to locate a delay.
`latest_run_chain.occurrence` stays linked to that chain even when subsequent calendar slots
were skipped. The `project_schedule_occurrences` ledger also retains DST gap labels and
control records. During a frozen maintenance period the scheduler defers writes. Inspect
the first post-resume outage or maintenance record when diagnosing skipped ranges.

## Operating a compatible release

* Leave `runtime.zoned_schedules_enabled` closed until the Gateway and scheduler agree on
  the calendar version, forecasts are verified, and restoration and recovery are exercised.
  With the gate closed, new local schedules and rule conversions are blocked. Existing rules
  still run. A UTC-only client cannot safely replace, enable, disable or delete a local rule.
* Operational suspension by a superadmin preserves existing retry chains and the user's
  enabled flag. Resume with an explicit null reason. Ordinary disable cancels pending retries.
  Correct an unavailable stored region before resuming. An unavailable zone never falls back
  to UTC for execution.
* Keep compatible application versions after the first zoned save. A schema-only downgrade
  to 0078 disables protected rows and retains the expanded columns and ledger. Re-upgrade
  leaves such rows disabled for operator review. Do not use schema downgrade as an operational
  suspension or a substitute for the supported deployment recovery procedure.
* Inspect the ledger and active chains before trimming data. Preserve snapshots needed by
  active retries and rollback evidence. No automatic occurrence cleanup is enabled.

## Upgrade checklist

1. Capture the baseline forecasts and identify the provenance of old event times.
   Take the verified maintenance backup. Upgrade Gateway, scheduler, workers and
   UI together with the pinned migrator through revisions 0077, 0078 and 0079.
2. Check the deployment receipts and service readiness before resuming. Inspect
   [event clocks and held retries](event_clocks.md) and compare forecasts with the
   baseline. Leave uncertain history unconverted. Budget for retained logs and the
   occurrence ledger.
3. Check schedule v2 capabilities and preview with a harmless project. During a
   pilot, allow new zoned writes under Execution only on the verified installation.
   Monitor skipped and duplicate occurrences, lag, missing cursors and held chains.
   Compare planned instants with actual starts over daily and weekly cycles.
4. For a calendar incident, close new zoned writes and suspend affected rules.
   Examine active chains and any external effects before resuming. Follow the
   [managed recovery procedure](../services/installation_manager/recovery.md)
   for restores. Do not replay missed work without owner review.

## Stable times in node expressions

The default expression policy adds two opt-in functions. Existing `now()`, `utcnow()`,
Get Current DateTime and saved constants keep their original meaning.

| Expression | Value |
| --- | --- |
| `planned_time()` | The original scheduled UTC instant, or the root queue instant for a manual, API or MCP run. |
| `business_time('Europe/Moscow')` | That same instant as an offset-bearing clock reading in the chosen IANA region. |

If a project scheduled for 23:59 Moscow starts late or retries after midnight,
`{{ business_time('Europe/Moscow') }}` still refers to the intended business day.
Nested Execute Project calls inherit the root instant. The result carries the offset for
that instant. Resolve a new date using zone rules before deriving another calendar boundary.
An invalid zone or an unknown historical planned time is an error when requested.
DVT never guesses a planned instant from a legacy callback or retry queue time.

Clock-dependent nodes and their downstream paths bypass prior metadata and DataFrame
restoration. Other branches can still reuse their caches. The elapsed clock used for
timeouts and the actual queue timestamp used for task ordering remain independent.

## Forecast comparisons during an upgrade

The read-only command checks every saved rule, including disabled schedules, without
creating jobs or dispatching projects. Run it against an isolated metadata copy from
the target installation with a fixed UTC anchor. Keep the JSON in a restricted location.

```sh
uv run --no-sync python -m services.project_scheduler.forecast_audit --at 2026-01-01T00:00:00Z > before.json
uv run --no-sync python -m services.project_scheduler.forecast_audit --at 2026-01-01T00:00:00Z --baseline before.json > after.json
```

Use the same anchor before and after a calendar rules upgrade. The command reads
pre-0079 rows as UTC and compares UTC rows with direct UTC cron calculation under the
installed APScheduler. It also checks January month-end, July and a February leap-day
boundary. The report includes schedule IDs, disabled state and predicted UTC instants.
Exit status 1 means investigate differences or invalid rules before activating local writes.
A baseline captured under the previous dependency versions is needed to detect changes
in the underlying parser.
