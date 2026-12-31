# Local IQ Gateway investigation and parallel work plan

Investigated 1 January 2027 against the code merged in #1232 (`6b413f0ac`).
Scope was one paired D8.3.6023 gateway using temporary owner access and
Home Assistant state readback. All equipment checks were read-only. The
findings describe this installation and firmware. No faults, outages,
curtailment or control changes were induced. Home Assistant provided the
cloud comparison where available. A direct cloud history export was not used.

## Decisions for all ten candidates

| # | Candidate | Evidence and decision |
| --- | --- | --- |
| 1 | Events, alarms and pending tasks | Build current equipment observations and recovery times. Hold alarm history and task queue inference. |
| 2 | Dynamic battery power | Keep Battery Available Power cloud-backed. Local data verifies ratings and signed flow only. |
| 3 | Solar curtailment | Build reported power export limiting (PEL) activity as a diagnostic. Hold lost watts, attribution and automation signals. |
| 4 | Panel and array lifetime energy | Keep cloud totals. The local lifetime field tracked daily energy on every matched panel. |
| 5 | Advanced battery diagnostics | Keep existing temperature and aggregate health readings. Hold individual health, cycles and cell detail. |
| 6 | Offline Backup History | Build persistence and partial calendar access for observed, completed intervals. |
| 7 | Dry contact switching | Hold. No assigned load was available to validate control. |
| 8 | Local EV charging | Hold. No owner-readable charger status, session or enabled EV meter was found. |
| 9 | Direct reserve writes under AI Optimisation | Retain local readback and cloud submission. No verified owner write contract for effective reserve. |
| 10 | Grid profile and protection | Build local profile name and comparison attributes. Keep version, pending changes and protection settings with Activation. |

## Four parallel assignments

Each worker starts from the same main commit in a separate worktree. Paths
below are relative to `custom_components/enphase_ev`. Each owns its own
`tests/components/enphase_ev/test_<module>.py` and synthetic fixtures.
Only the integrator edits shared runtime wiring, platform registrations,
translations and common fixtures. Use the existing Local gateway access
option, entity IDs, inventory matching and pinned owner connection. Preserve
cloud-only operation, monitoring-only recovery and all write checks.

### A. Offline Backup History (#6)

Own `local_backup.py`, new `local_backup_store.py` and the Backup History
class in `calendar.py`. The existing monitor keeps at most 64 completed
intervals in memory. Calendar availability requires current cloud history
and recent queries fail beyond the last verified cloud boundary.

- Persist completed intervals in a versioned Home Assistant Store scoped
  to entry, site and matched gateway. Keep the current bound. Save on
  transitions, flush on unload and remove on entry removal or identity
  change. Keep this separate from the credential store.
- Restore only validated UTC intervals with a known cause enum. Ignore
  corrupt, duplicate, reversed and future records. Never extend an open
  interval across a restart or observation gap. Never restore control state.
- Serve local observations during cloud failure with an explicit partial
  coverage indication. Preserve cloud precedence on overlap and retain
  historical cloud query behavior. An uncovered range cannot certify
  uninterrupted grid service. Keep unknown cause when evidence is missing.
- Test reload, disabled local access, identity change, failed storage,
  cloud outage and recovery, overlapping records, DST and range boundaries.
  Use simulated relay transitions. No real grid disconnection is needed.

### B. Equipment warnings (#1)

Own new `local_equipment_health.py` and its tests. Consume already fetched
inventory and meter payloads. Return a bounded summary by matched device
and observation time for existing Connectivity and equipment diagnostics.

- `/inventory.json?deleted=1` showed 16 PCUs with `envoy.global.ok`.
  `/ivp/ensemble/inventory` showed two batteries and one controller with
  `envoy.global.ok` and `prop.done`. The two enabled meters in `/ivp/meters`
  reported normal and empty status flags. Disabled meters are excluded.
- Reuse `local_meters.py` status normalization. Preserve the strict power
  and communication gates in `local_inverters.py` and `local_controller.py`.
  Map only known signals. Test unknown flags, missing reports, night-time
  nonproduction, stale data, duplicate devices and removal. A missed poll
  cannot clear a warning. Record first observed and recovered times only
  for corroborated transitions. No positive fault was captured.
- The owner request for `/event.json` returned an authorization page.
  `/home.json` exposed no queue. `/ivp/livedata/status` had a task ID and
  timestamp without action, result or queue membership. Keep Update Status
  tied to existing request tracking. Never expose task IDs or infer failure
  from their age. Cloud task and event sources are listed in
  [the API reference](api_spec.md). No historical alarm import is justified.

### C. Scheduler snapshot and grid profile (#10)

Own new `local_scheduler_status.py` and its tests. Provide one immutable
snapshot shared with D. Agree on this boundary before implementation.

- Input is the decoded `GET /ivp/sc/status` response, matched gateway
  identity and receipt time. Return optional `profile_name`, `pel_active`
  and `disconnect_state` independently. Exclude raw payloads and arbitrary
  reason strings. D owns PEL parsing. C can use a stub in isolated tests.
- `profile.profile_name` matched the base name displayed by Home Assistant.
  Only the cloud display included the version. Compare normalized names
  after removing a recognized trailing cloud version. A base-name match
  says nothing about exact revision or pending completion. Expose the local
  name and comparison on the existing Grid Profile sensor when available.
  Preserve discovery, permissions and `grid_profile_runtime.py` authority.
- `disco.status` was Closed with reason ID zero, consistent with the relay.
  Trigger lists included DRM0 and PROD-LIMIT with zero fired counts. A
  listed trigger is no proof of a trip. Phase rules include thresholds
  without verified units. The multimode on-grid ARF response had a generic
  name and empty parameters. Do not publish protection thresholds.
- Test absent fields, invalid types, version-only differences, mismatches,
  disabled profile controls and stale snapshots. Never confirm an apply
  operation from a name or replace Grid Mode relay evidence.

### D. Export activity (#3)

Own new `local_export_activity.py` and its tests. Supply C with a pure
`parse_pel_active(events) -> bool | None` and provide optional diagnostic
attributes for the existing Export Limit sensor. No independent polling.

- Four scheduler observations had the flat pair `["PEL Active", "0"]`.
  Dynamic settings at `/ivp/ss/dpel` reported disabled on both reads.
  Home Assistant agreed and had no pending request. Grid flow changed
  sign across samples. Neither near-zero flow nor a configured limit
  proves that solar is being curtailed.
- Accept only a unique well-formed pair. Treat missing, malformed,
  conflicting or expired evidence as unknown. Test the positive encoding
  synthetically and require a genuine active capture before presenting
  affirmative solar curtailment or using the flag in Energy Planner.
  Keep the reported flag separate from configured watts and command status.
- Do not infer lost generation, full-battery limiting, grid protection
  or a cause from PV setpoints, rule names or trigger counters. For a
  follow-up, align passive samples with PV, load, battery, grid, state of
  charge and confirmed settings during a natural limiting episode.

### Integration and acceptance

A and B can proceed independently. C and D agree on the parser signature,
then develop in parallel. Merge D's parser before connecting C. One
integrator owns `local_gateway.py`, `live_status.py`, `sensor.py`,
`sensor_gateway.py`, entry lifecycle hooks, diagnostics and documentation.

1. Reuse the existing read loop for B. Schedule one optional shared
   scheduler read for C and D, initially every 30 seconds with a proposed
   40-second freshness window. Do not increase five-second live polling.
   Bound slow reads and back off on unsupported responses. Isolate errors
   from relay, power, credential renewal and control confirmation.
2. Invalidate snapshots on gateway change, option disable or expiry.
   Limit attributes to validated values, suppress recorder churn and
   redact identifiers. Keep monitoring-only mode free of commands.
3. Run focused Docker tests per worker and the repository quality gates
   on the assembled branch with 100% statement and branch coverage.
   Verify one scheduler request per interval, no duplicate inventory reads,
   no write calls and unchanged cloud behavior when local access is off.
4. Compare readings passively on hardware. Simulate cloud failure, restart,
   stale data, and positive fault cases in tests. Record which cases still
   lack live confirmation. No real load or grid switching is part of this work.

## Evidence required before assigning further implementation

- **Battery limits (#2).** `/ivp/ensemble/status` showed two 3,840 W
  ratings. The scheduler ENC nameplate totaled 7,680 W and Home Assistant
  reported 7.68 kW available. Matching once cannot establish dynamic
  availability. The ENC response group reported min/max of -100 and 100
  with a separate setpoint field. No directional watt limits or
  validated restriction reason appeared. `/ivp/ensemble/power` reports
  actual flow and `ENC_agg_avail_energy` is energy. Require time-aligned
  comparisons during a natural derating and recovery before substitution.
- **Lifetime (#4).** Match inverter serials first. Of 24 channel rows in
  `/ivp/pdm/device_data`, 16 matched solar units. In two samples all 16
  had `lifetime.joulesProduced / 3600` within 1 Wh of `wattHours.today`.
  Durations spanned roughly two hours. Their sum rose from 599 to 622 Wh
  while existing array lifetime readings were many MWh. Keep the guard
  in `local_panel_energy.py`. A future delta approach needs cloud anchors,
  site-midnight and gateway restart captures, gap handling, replacement
  detection and reconciliation without double counting or decreasing totals.
- **Battery diagnostics (#5).** Inventory exposed temperature and maximum
  cell temperature. The controller exposed aggregate health. Submodules
  supplied administrative and rating data. No individual health, cycle,
  cell voltage or per-cell temperature series was identified. Home Assistant
  had distinct cycle counts for the two units. Require serial-matched
  individual readings before replacing those cloud sensors.
- **Dry contacts (#7).** All four contact positions were open and all four
  settings had type NONE. `manual_override` in settings does not establish
  switch permission. Require a uniquely assigned noncritical test load,
  supported owner command semantics, interlocks, independent readback and
  an approved restoration test. Preserve existing assigned-only filtering.
- **EV charger (#8).** Home Assistant showed a paired charger. The owner
  session returned 404 for the PDM charger list and matched status and
  summary reads. The PEB schedule read returned an authorization page.
  The EVSE meter was disabled. No session or command contract was verified.
  Require a supported owner data source and plugged, charging and stopped
  samples before any local control work. An enabled meter alone would
  establish power only.
- **Reserve (#9).** Configured and adjusted backup SoC in
  `/ivp/ensemble/secctrl` both matched the Battery Reserve number under
  AI Optimisation. Neither the scheduler nor the inspected site settings
  established an effective reserve write. Keep `local_reserve.py` and
  BatteryConfig. Require an owner-supported operation plus a separately
  approved reversible test spanning an AI schedule change. Verify local
  adjusted SoC and cloud persistence independently.

## Reference boundaries

The [pyenphase endpoint catalogue](https://pyenphase.readthedocs.io/en/stable/endpoint_json.html)
provides background on inventory and metering. The
[community event listing](https://github.com/acropia/enphase/blob/main/README.md)
and [multimode profile description](https://github.com/Matthew1471/Enphase-API/blob/main/Documentation/IQ%20Gateway%20API/IVP/ARF/Profile/Multimode/On_Grid.adoc)
were leads for read checks. Responses above are from the tested gateway.
An authorization page establishes neither endpoint support nor installer access.
