# Battery schedule actions

These Home Assistant actions require administrator access. Select a single site
with a device, `site_id` or `config_entry_id`. The existing `sync_schedules`
action covers EV chargers.

## Check the current schedules

```yaml
- action: enphase_ev.refresh_battery_schedules
  data:
    site_id: "1234567"
  response_variable: inventory
```

The action reads both battery settings and schedules, updates entities and
returns the time of the read in `refreshed_at` (UTC). It fails if either read
fails, a cooldown blocks the read, or the inventory lacks a complete set of
families. A supported empty family can report a zero count. Pending deletions stay out
of the editor but reserve their time windows until they settle. These
reservations survive integration reloads in memory. After a Home Assistant
restart, only pending windows still reported by Enphase can be recovered.

`authoritative: true` means both cloud reads succeeded. Check
`any_schedule_pending` and the schedule's `status` before treating a change as
confirmed by the gateway. A fresh response may still show the previous state.

Under `inventory.families`, each of `cfg` (charge from grid), `dtg` (discharge to
grid) and `rbd` (restrict battery discharge) has `count`, `status`, `enabled` and
`schedules`. Read the family’s `enabled` value for the control in battery
settings. Each schedule’s `enabled` value is the separate entry flag, which can
disagree with the family. Unknown values are null. Only an explicit false value for `any_schedule_pending` allows a missing, previously observed row to be marked removed. Each row also reports
`schedule_id`, `schedule_type`, `start_time`, `end_time`, `days`, `timezone`,
`limit`, `status` and `ownership`.

## Track a new schedule

**Schedules repeat weekly.** The following example enables a recurring Monday
grid charging window. Only run it if you want that change. Neither the request
identifier nor local ownership provides an expiry time.

```yaml
- action: enphase_ev.add_schedule
  data:
    site_id: "1234567"
    schedule_type: cfg
    start_time: "02:00"
    end_time: "05:00"
    days: [1]
    limit: 95
    owner: ha_energy_planner
    external_id: monday-charge-1
  response_variable: created
```

The response includes `schedule_type`, `schedule_id`, `status`, `id_source` and
`ownership_verified`. A direct create result starts as pending. Use the refresh
action to check the actual settings. A row without a status remains unconfirmed even when its family is active.
When a response or ownership is requested, Update Status waits for an active row matching the direct ID and for
both the entry and family flags to confirm the request. An inconsistent or
missing entry flag or an opaque create response can therefore leave confirmation pending.

| `id_source` | Meaning |
| --- | --- |
| `api_response` | Enphase returned a new ID. Only this path can establish ownership. If echoed values conflict, the ID is returned with `ownership_verified: false` and stays unowned. |
| `existing` | A retry matched a completed request and its unchanged schedule. No second write occurred. |
| `inventory` | One new row matched the request. Treat the ID as a candidate only. |
| `unresolved` | The ID is null. Conflicting or previously known IDs cannot be replaced by an inventory candidate. Creation may have succeeded. Check the inventory before taking further action. |

Supply both identifiers or omit both. Each accepts 1–128 ASCII letters,
digits, underscores or hyphens and must start with a letter or digit. Omit
both and the response variable to retain the original write flow.

Home Assistant stores requests locally per entry and site until the entry is
removed. Use a unique external ID per operation and reuse it for retries.
A changed, missing, ambiguous or interrupted request blocks reuse. If creation
succeeds but the separate settings write fails, the action raises an error.
Refresh before deciding what to do. Retrying with a new ID could create a
duplicate.

Untracked schedules have null ownership. Tracked rows report `owner`,
`external_id`, `created_at`, `settings_write_completed`, `ownership_verified`
and `externally_modified`. A change to the window, family, weekdays, limit,
time zone or entry flag observed during a complete routine or manual refresh
invalidates verification even if later reversed. If storage fails, unsaved
invalidations survive integration reloads in memory. A Home Assistant restart
before storage recovers can lose those changes.

Each live row must have a unique schedule ID, valid start and end times, and
at least one valid weekday. Missing or invalid required fields fail the entire
refresh. If the limit, entry enable flag or time zone is missing, refresh can
still succeed. The time zone can come from the row, its family or the report.
When any of these values remains unknown, ownership verification pauses until
a complete matching read. This comparison cannot identify who edited a schedule.
Ownership is local attribution and grants no additional permissions.

The response advertises `supports_schedule_refresh`,
`supports_schedule_create_response` and `supports_schedule_ownership`.
Both `supports_individual_schedule_toggle` and `supports_native_schedule_expiry`
are false.
