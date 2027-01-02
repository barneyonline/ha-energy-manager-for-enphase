# Architecture

This document is a contributor map for the Energy Manager for Enphase integration. It explains where behavior lives and how the main pieces interact. For domain terms, see the [glossary](glossary.md).

## Runtime Shape

The device dashboard can omit microinverters. The separate inverter refresh
owns their inventory and can remove them when it confirms an empty list.
Regular polls renew authentication settings and scheduler charge mode when
the next poll could miss the five-minute cache deadline. The renewal window
allows one slow interval plus 15 seconds for latency, including when
charging stops during a fast poll. Readings younger than 15 seconds are
reused during refresh bursts. For slow intervals of at least
285 seconds, targeted authentication and Charge Mode reads run 270 seconds
after each successful acquisition. Changing the interval recalculates their
deadlines from the original observations, even when switching to a shorter
interval. These reads share in-flight lookups with regular polls and leave the site update
interval unchanged. Control checks still require a successful readback
within five minutes. A slow or failed renewal can still cause a gap.

Each charger tracks Charge Mode preference failures separately from Green
Charging settings and schedule reads. A transient failure blocks selection
and automatic resume until the preference endpoint confirms a mode. The
Charge Mode sensor exposes `preference_readback_stale` and
`last_confirmed_mode` during recovery. The latter can be null and never
authorizes a write. The first retry is eligible after
60 seconds. A targeted read runs if the slow interval is longer than the
retry delay. Repeated failures wait for two slow intervals (at least 120
seconds) and a regular poll. Longer provider Retry-After deadlines take
precedence. A preference failure degrades scheduler health while other
scheduler endpoints remain independent. Diagnostics count affected chargers
in `scheduler.chargers_awaiting_preference` and report the remaining wait in
`evse.charger_runtime_sources[].sources.preference_retry_in_seconds`. Reload preserves the retry deadline and reschedules a pending retry if it would otherwise fall before the next slow poll.
Removing the charger clears it.

Charger Status and Electrical Phase allow up to 15 seconds for the next
Summary response, capped at ten minutes from receipt. Regular polls renew Summary early when
the next poll would miss that deadline. Amp bounds and outage fallback keep their
existing deadlines.

Charger Authentication tracks failed reads per charger. During a transient
failure its sensor can display the last settings with `readback_stale` for
up to ten minutes from acquisition. The App and RFID Authentication switches each require
a known setting from the last five minutes. The integration checks it again
before dispatch and blocks changes until a failed read recovers. Pending app
settings cannot confirm a write or renew a cached reading. Pending RFID
settings remain unknown until applied, without blocking confirmed app feedback.
Both switches share the authentication polling endpoint, but track writes and
confirmation independently. A read predating either write is discarded. A non-null
`reqValue` counts as applied only when it matches `value` and `status` is 1.
Authentication is enabled if any supported method is enabled. It is disabled only when all
supported methods are confirmed off and unknown when evidence is incomplete.

EVSE feature discovery reads the Enphase site country from site settings,
including on standalone chargers. If the country is unavailable, discovery
can proceed without it. A change in country invalidates cached flags and
retry deadlines so the next refresh can discover country-specific controls.

Home Assistant 2026.12.0 and Python 3.14 are the minimum supported versions.
Service routing expands Home Assistant targets and exclusions before resolving
devices, sites, or tariff entities. A site or config-entry ID supplied alongside
exclusions narrows the surviving sites. Device lookups use the entry-scoped
registry API directly. Migrated composite device IDs resolve through their
current split devices.

Core 2027.1 and later use `ISSUE_KEYS_TO_REDACT` to hide site identifiers,
site names, entry IDs, site metrics and error text in exported repair data
and translation placeholders. This does not redact issue IDs or change
the repair shown in Home Assistant.

Entry-specific Repairs carry `config_entry_id`. Diagnostic issue
IDs are entry-scoped. Migrating a legacy diagnostic preserves its dismissal only
when its saved site matches the entry. System-event reconciliation uses
`async_refresh_issues` around the checked alarm set, preserving checkpointed
issues, incomplete snapshots and the missing-alarm grace period. It runs after
a successful fetch. Entry removal cleans up scoped legacy issues and unscoped
diagnostics with matching site context.
Unload preserves battery-profile disagreements
and unconfirmed export requests; fresh agreement, confirmed readback or disabling
the feature clears them. An authoritative empty battery inventory also clears a
battery disagreement. An active Storm Alert clears a visible battery-profile
warning and preserves any existing dismissal. Missing observations after reload
cannot resolve a battery-profile repair, and old recovery-flow identities cannot
authorize writes.
Opening or continuing a retained repair with unavailable observations aborts the
flow without clearing the issue or its ignore state. Completion requires a checked
condition to have cleared the notice.

Site sensors opt into the entity-ID rename hook, including derived classes with
their own add/remove hooks. Freshness, tariff and retry timers, restored power
history and source listeners stay attached to the same object. Callbacks use its
current entity ID. Actual removal still cancels timers and subscriptions. Other
entity families retain Core's compatibility lifecycle where they have not opted
in. See the upstream [Repairs contract](https://contributors.home-assistant.io/blog/2026/10/28/issue-registry-refresh/)
and [entity lifecycle contract](https://contributors.home-assistant.io/blog/2026/10/12/new-entity-lifecycle-hooks/).

Each Home Assistant config entry owns one `EnphaseCoordinator`. The coordinator is the integration boundary for entities: platforms read normalized state from the coordinator and call coordinator/service helpers for writes. Entities should not call the cloud client directly unless a local helper already establishes that pattern.

```mermaid
flowchart TD
    A["Config flow"] --> B["Config entry data/options"]
    B --> C["async_setup_entry"]
    C --> D["EnphaseCoordinator"]
    D --> E["EnphaseEVClient"]
    D --> F["Runtime managers"]
    D --> G["InventoryView"]
    D --> H["Entity platforms"]
    H --> W["Weather child coordinator"]
    W --> E
    E --> I["Enphase cloud endpoints"]
    F --> D
    G --> H
    H --> J["Home Assistant entities"]
    D --> K["Diagnostics and repairs"]
```

## Setup And Authentication

`config_flow.py` handles user login, MFA, site selection, device-category selection, reconfigure, and reauth entry updates. `options_flow.py` owns options forms; `config_flow_support.py` and `config_selection.py` share discovery and selection policy. It stores the tokens and cookies needed for refreshes in the config entry. The password is stored only when the user opts into remembered credentials so the integration can attempt automatic token refresh.

`__init__.py` handles config entry setup and unload. It creates the coordinator
and invokes its public bootstrap API. Coordinator-owned `_async_setup` restores
compact discovery state and starts an independent power-acquisition task before
the authoritative status refresh. Config-entry setup blocks on that refresh before
forwarding platforms, with degraded setup permitted for charger-status HTTP 5xx
failures as described under [charger-status recovery](#charger-status-recovery).
Translation and integration-version priming run concurrently with that work.
After platform forwarding, charger summary and timeseries can run alongside
power acquisition and battery discovery. Current power and site energy run
concurrently within the same startup deadline and publish as their reads finish.
Startup charger Summary, charger timeseries, and battery settings and status can
use the request slot reserved from optional reads. The overall cloud request
limit still applies.
Device inventory reconciles in dependency order. Battery charge, Charger Status,
Electrical Phase, and Storm Guard publish when their respective reads arrive.
Charger settings publish after each feature read for each charger, and heat-pump
state publishes when its warmup changes the integration state.
Startup history follows entity-facing warmup, and poll history runs after the
poll's topology batch publishes. After a degraded cold start, the first
authoritative charger status publishes before optional poll work. Accepted
Summary readings for retained chargers stay available while enrichment resumes.
Battery status and completed discovery can publish during an overlapping poll.
Warmup republishes charger history only when its entity-facing state changes.

Config-entry update handling distinguishes live-applicable options from topology
changes. Polling, timeout, history, voltage, scheduler, pricing, and notification
options are applied to the existing coordinator and published without unloading
entities. Topology changes and manual reload can transfer detached discovery
metadata and charger data after a clean unload of the same site and credentials.
Only the Core task that held the setup lock during unload can consume the
handoff. Setup rechecks the site and credentials after startup imports, then
applies new options and selections to a fresh coordinator and private sessions.
If applying the handoff fails, setup releases that coordinator and runs the
normal first refresh with a fresh runtime. Firmware checks run in the background
when cached entities are forwarded.
Cached charger telemetry, including Last Reported timestamps, keeps the expiry
of its own source. Charger Status can remain available from Summary while core
status attributes expire. Charger timeseries and secondary settings can resume
when a delayed core refresh first confirms chargers. Later reads reacquire
connectivity details and session history. Charger controls wait for live
status for the target charger and any required feature readback. While charger
amp support is unknown, a start request can use the charger's own current limit.
Requests for a specific amperage wait for live amp capability. The first
authoritative core refresh runs in the background after Home Assistant marks the
new entry loaded. Cold setup requires
the first refresh except for isolated charger-status server failures.
Topology comparison tracks discoverable battery identities, roster confirmation,
and inverter inventory readiness. A cached reload can recreate known battery
entities while waiting for live status.
A partial battery status response can publish site-reported charge and add
sensors for batteries it observes. Omitted batteries retain identity metadata.
Storage entities can be pruned after the
included and excluded counts confirm a complete roster, or when inventory,
site settings, or the entry selection rules out the battery device type.
Site-only startup reads lifetime energy in the background when directional power
is enabled. The four directional Battery Power sensors register as soon as IQ
Battery support and the local checkpoint are ready. They can show Unknown while
the first cloud reading is pending.

When the configured charger selection is unchanged, reload handoff preserves the
previous discovered serial list (including an empty list) and drops telemetry for
retired chargers. Historical config-entry serials cannot recreate devices while
fresh inventory is pending; explicit selection changes still apply immediately.
The default-off VPP Events device feature is one of those topology options. Its
reload clears the VPP cache before optional warmup so disabling the feature cannot
publish preserved event state or make requests to the VPP service.
Export Limit controls are a default-off topology option. Toggling them reloads
the entry to reconcile the dedicated PEL runtime and its entities. Local gateway
access also keeps the runtime active for read-only comparison.
The runtime persists pending intent, never form tokens, and resumes readback
after reload. It polls at the configured fast interval for ten minutes after a
write, then at the standard interval; an unconfirmed-request repair survives
reload and is cleared on matching readback, disabling the feature or entry removal.
Cloud polling, write preparation and cloud confirmation use Activation v5
`system_config` with a separate OAuth token. The integration reads the
export target from `pel_settings_config.data` and requires one gateway
serial in `site_pel_settings_config` matching current dashboard inventory.
If the dashboard inventory returns HTTP 5xx without a retry deadline, the
Activation v4 status GET can verify identity. It requires a single normal
gateway with a positive numeric ID and matching serial in the gateway list
and provisioning record. Denials, throttling and ambiguous inventory do
not trigger this fallback. The final check before submission compares both
the ID and serial with the preflight lookup, even if the inventory provider
changes. Temporary network and server errors during Activation authentication
retain retry information and allow the same bounded stale display as other
temporary read failures.

A zero cloud slew rate can support display but cannot independently verify
a positive pending rate. Cloud writes then require an explicit positive rate
or a saved default. Local writes can preserve a verified positive gateway rate. With a saved
default, `slew_rate` exposes the effective rate for control clients while
`reported_slew_rate` retains the API zero for active limits. The compact
disabled response contains only `enable: false`, so the reported rate
is null when using the override while disabled. The attributes identify the
saved source and mark the rate unverified. A target-only request using
that default can settle on fresh, matching gateway identity and target
feedback while the default is unchanged. Retries retain that distinction.
Explicit rate changes and requests originating on the legacy path still
require a matching reported rate. For cloud writes, preparation and submission
check the actual editable Enlighten form. The integration submits the native form
once by POST with `_method=put`, using the form token and session cookies.
It neither follows redirects nor replays the write. Only a matching
configuration read can confirm the request. Enphase decides permission on submission
when the form and gateway checks pass. A definitive submission denial blocks
further writes with the same credentials across config-entry reloads in the running
Home Assistant instance. A successful form read can clear a form-only denial.
The portal PEL summary runs in the background as a diagnostic. Failed background settings reads use
bounded backoff and honor longer provider Retry-After deadlines. A dispatched
write with a provider retry deadline saves the deadline with the unconfirmed
intent when delivery is uncertain. A rejected initial write saves the deadline after
clearing the intent. Both defer readback until that deadline, including after reload. The
pending observation deadline still updates the repair during backoff. A provider
retry deadline from an explicit check or post-write readback also delays the
next background request. The runtime stores the read deadline even when
no command is pending and the display has expired. It also saves the
deadline with any unresolved request to protect against early retries. A manual
refresh can still confirm the request during a read cooldown.
A throttled first Grid Profile probe can retry after
cooldown.
Export Limit settings and intent changes notify the associated entities.
A transient background failure or deferred readback can retain a verified
reading for up to ten minutes from acquisition. The sensor sets
`readback_stale` and clears `gateway_identity_verified` during that interval.
A separate private, entry-scoped display cache stores the verified settings,
site, verification time and a digest of the active gateway serial. Reloading
restores only the remaining grace period. If the inventory request fails,
the site configuration must match the cached serial digest. A mismatch clears the
display. The dropdown is unavailable while stale. A retained reading cannot
confirm a request or replace write preflight. Background reads retry after
roughly one, two, four and then five minutes, honoring longer Retry-After
deadlines. IQ Gateway Update Status reports the failed stage and HTTP
status, exception type or identity mismatch reason in
`updates.export_limit.read_error` and the UTC
retry deadline in `next_retry_at` when scheduled. A provider cooldown
restored after a restart reports `retry_after` until a fresh check can run.
Update Status also reports the failing stage and retry time when Enphase
throttles the form request or submission.
Authentication failures and ambiguous gateway identity invalidate the reading.
A background HTTP 404 from the settings service uses the same ten-minute
expiry. A 404 during gateway identification or an explicit refresh clears
the reading immediately. The optional `coordinator.export_limit.read_error`
diagnostic records only the stage and HTTP status. It clears on recovery.

With controls enabled, `coordinator.export_limit.read_health` in the diagnostics
download and the `export_limit` attribute on Service Status describe the current
runtime. Each settings readback counts once, including verification before or
after a write. A fallback within that readback adds no attempt. Polls skipped
during cooldown, separate form and submission requests and the final
gateway-only write guard are excluded. Only a verified readback records success.
An active failure adds `export_limit` to the degraded services, endpoint details
and applicable retry schedule without contributing to a site-wide outage.
Recovery clears the active error and streak. The last failure and its UTC time
survive recovery in memory until entry reload or restart. The stage distinguishes
`settings`, `activation auth`, `oauth`, `site_config` and `gateway identity`.
Failure details contain only a status code, exception class or fixed reason.
No request or response content is retained in these fields.
The Export Limit sensor, dropdown and IQ Gateway Update Status publish each
successful readback timestamp, even when the limit stays the same. Recorder
excludes the top-level timestamp on the sensor and dropdown. The status
sensor includes it under `updates.export_limit`.
The Export Limit select shows the requested option during preparation and while
the request is pending. It returns to gateway readback after rejection or when the
request becomes unconfirmed. A durable unresolved request still blocks ordinary writes.

The admin actions `set_export_limit` and `disable_export_limit` accept an optional
`retry_pending_at` matching the sensor’s exact UTC `pending_requested_at`. Under
the entry lock the runtime checks the ten-minute observation window, cooldown,
action and watts. It reads fresh settings and the active gateway. A late match
confirms the original without another submission. A retry requires the same
gateway and write path. Local retries reuse the original requested rate and
require a matching active rate on device readback. For cloud retries, the
effective slew must match the pending request. For a cloud target-only request
with a zero site configuration rate, the unchanged saved default can satisfy
this check. Only retries that continue to use the saved default for a target-only
request can confirm without a reported rate.
Cloud retries still require form and submission checks. The runtime saves `retry_of`
with the new pending timestamp before sending. Each reservation invalidates
the previous timestamp and starts
a new ten-minute observation window. Retry reservations block further writes for
30 minutes while unresolved across reloads and restarts. Repeating the same
unresolved target after a local clear starts the same cooldown without
reusing retry consent. Reads continue. A longer provider
cooldown takes precedence. A failed or rejected retry keeps the request open
because an earlier attempt could still apply. The original repair and its
dismissal survive until confirmation or manual clearing. The sensor's `retry_used` flag indicates
a retry was reserved. Further retries require the latest timestamp.

An exact Enlighten acknowledgement redirect records `submission_acknowledged_at`
on the reserved intent. A reload within the observation window restores an
acknowledged request as pending. The acknowledgement never confirms the
watts or triggers a replay. Confirmation preserves the acknowledgement and
any late match timestamps separately from the pending record.
The admin action `clear_unconfirmed_export_limit` requires explicit confirmation
and the exact pending timestamp. Under the entry lock it checks age and backoff,
then reads the active gateway. A match confirms normally. Otherwise it moves
the intent to a non-pending record only after verifying the same supported
gateway. New reservations bind both the device ID and a digest of the serial.
Older reservations retain their device ID check. The remaining retry cooldown follows that record. Checks continue
to detect a late match until the next reservation. A late match after clearing
is an observation only and does not renew the request or establish causality.

A fresh, locally confirmed receipt awaiting cloud sync permits a new dropdown
selection from a user or automation. A definitive rejection preserves the
verified preflight reading while access remains valid. If restoring the earlier
receipt fails, refresh or entry reload retries storage before allowing writes.
A new local confirmation also stays pending until its receipt is saved or
cloud agreement settles the request. Enable selections recheck the saved
slew rate before dispatch, including direct user retries.

For an unresolved change, the Export Limit dropdown captures the current pending timestamp for a direct
Home Assistant user selection (a user ID and no parent context). This also applies
to a direct user call to `select.select_option`. The runtime checks that timestamp
and the dropdown defaults against the pending request under the entry lock before
showing the requested option. A busy entry rejects a pending retry. The same
gateway, cooldown and late-confirmation checks apply as for the admin actions.
Polls, selections without a direct user context and Planner calls without a
timestamp never initiate a retry.

The guided Export Limit menu uses one Enable Export Limit action for both zero
and nonzero limits: 0 W requests no grid export, and a positive value sets the
maximum permitted export power. Both proceed through the same confirmation step.
The menu shows the pending request’s wattage or Disabled while a request remains,
and None when it has been cleared, regardless of the last request status.
Cloud Export Limit writes automatically reconcile an installer form's zero slew-rate
default when every other form setting matches fresh gateway readback and the
requested rate preserves the gateway's positive slew rate. Before submitting,
the shared runtime resolves the current gateway identity, verifies the snapshot
is unchanged, and fetches and validates a fresh form token. This applies when
enabling, changing, or disabling a limit through the selector, guided flow, or
service. The guided flow still requires confirmation of the requested change;
no separate restore checkbox is needed. The displayed requested slew rate is
frozen for that confirmation, even if saved defaults change while the dialog is
open. A changed gateway snapshot resets that rate for the next review. Dynamic
mode, nonpositive gateway rates, nonzero form disagreements, and changed or
ambiguous gateway identity remain
blocked. Actual readback changes request reconfirmation; installer-form conflicts
report that Enphase's form disagrees with the gateway settings.
Options forms that navigate to another input or confirmation step set
`last_step=False` to show Home Assistant’s translated Next button. Forms that
save options or apply gateway changes retain Submit.
The options menu separates device category selection (Devices) from feature
configuration (Features). Features contains Device Features and Advanced Features;
the latter groups installer Grid Profile controls, Export Limit controls, and
Microinverter Power.
Authentication shows Forget Password when credentials or the remember-password
preference are stored. Grid Mode shows the one-time code field once the change
is confirmed. Envoy History Migration shows the archived-entity option once
the user confirms the reassignment.
Export Limit Defaults hides the manual Slew Rate while Restore Slew Rate is
checked. Restoration ignores any manual value, reads fresh gateway
settings, and clears the saved override; saving defaults never writes the gateway.
Installer Grid Profile controls are also a default-off topology option. Disabled
entries skip both the startup Activation probe and steady metadata refreshes;
config-entry migration enables the option only when an existing Current Grid
Profile entity demonstrates prior use.
When enabled, the Grid Profile Control menu remains visible during discovery
failures. The current reference and catalog APIs supply region and discovery data.
The Activation record comes from `activation_backend_ms`. Its site-level profile
defaults can differ from the gateway's current profile even on a single-gateway
site. The client excludes those defaults before parsing the record.
For normal display, Grid Profile shares the Export Limit OAuth exchange and
gateway validation. It checks the single provisioned gateway against the
runtime's primary identity. Only the serial, profile ID and optional name reach
the display path. A portal display alone does not establish installer access
or disable the Settings fallback. Export Limit retains its identity-only response.
The sensor source `activation_status` identifies this path. Its `last_read_utc`
is the cloud read time, with no guarantee of a fresh gateway observation.
Portal reads expire cached device-list evidence. Old claims can still block
conflicting topology or suppress a disputed part number until replaced.
They cannot establish a write target. Before applying a change,
the runtime checks the device list for independent topology evidence and
conflicts. This pre-write inventory check has its own cooldown so local
failures leave OAuth display, metadata and pending confirmation available.
OAuth transport errors, server outages and invalid gateway responses
have an independent cooldown.
Provider-requested waits remain shared. Existing outage rules still require a verified target.
When the Settings token is absent, multiple gateways are present or a verified
row has no profile ID, the existing device list remains available. A pending
change goes directly to the device list without an OAuth status request.
During an Activation device-status server failure or an initial Activation
metadata server failure, the Current Grid Profile sensor can display a fresh
classic Settings label matched to its gateway. The label remains visible during
a Settings refresh only while the gateway and authentication context still match.
A failed refresh clears the fallback. Activation
device-list readback alone can confirm pending changes. This
fallback preserves the Activation failure and retry deadline. The entry's
discovery snapshot stores the HTTP status, consecutive failure count and UTC
deadline separately for Activation Grid Profile status, record and catalogue
429 and 5xx responses. A record outage leaves device status available. Startup restores
the remaining wait using the monotonic clock. A 5xx allows a fresh Settings
lookup for display. A 429 skips that lookup too. The next eligible metadata
poll retries Activation, and success clears the saved failure. For a confirmed
change, the existing write endpoint decides access when legacy installer status
is inconclusive. Apply requires a verified active gateway and explicit ensemble
metadata. If the Activation record is unavailable, expired dashboard inventory and
phase-map preferences cannot establish the write target. The newer OAuth status
route lacks a verified per-gateway pending marker.
Grid Profile PUTs never follow redirects or replay. After a successful PUT, the
request stays pending until a fresh Activation device-status record contains the
same gateway serial and exact selected profile ID, with an explicit null
requested profile ID. Ambiguous rows and conflicting inventory cannot settle a
request. A dispatched PUT with a missing or unrecognized response or an HTTP 5xx
stays pending for exact readback. Config-entry reloads carry the pending intent within the running
Home Assistant instance. After fast polling expires, routine refreshes prioritize
device status while the request remains pending. Cancellation after HTTP 403
headers retains the provider retry deadline and clears the rejected intent. A local
cooldown for a failing Activation record leaves a healthy device-status read
available. Metadata and status reads wait while a write is in flight and during a
positive provider retry deadline, including during a manual refresh. An
acknowledgement carrying this deadline keeps the change pending and defers the
first readback.
Catalog and reference availability failures and throttling confined to Settings leave
device-status refresh and pending readback available. Legacy reads can use stored
credentials during a Settings outage.
An acknowledged HTTP response can establish pending state even when its JSON
body cannot be read. A recognized login page still requires reauthentication.
Rejected
Settings-page sessions first use shared, bounded authentication recovery.
Exhausted recovery produces `session_expired` and starts Home Assistant reauth
without failing unrelated endpoint families; permission denial does not start reauth.
Expected HTML pages require actual login controls for login-wall detection, rather
than branding or consent scripts shared by valid pages. Installer bootstrap and
array panel-rating reads use the private cookie-header session so shared-session
cookies cannot override the current saved credentials.

`registry_migrations.py` owns versioned migrations and `registry_sync.py` owns
ongoing reconciliation. Startup migrations run once per migration version.
Metadata listeners compare compact charger and cached type-device signatures
independently of topology so firmware and model changes update device records.
Charger entity `device_info` falls back to `IQ EV Charger` when both name and
model are missing. Registry sync uses `Charger {serial}` for unnamed chargers
so multiple devices remain distinguishable.
Managed charger entities and their empty devices can retire as soon as the
charger roster is authoritative after reload. Other families wait for their own
inventory confirmation. A failed charger cleanup retries on a subsequent
coordinator publication with renewed ownership and membership checks.

### Local IQ Battery control

Under **Configure → Features → Advanced Features**, enable **Local gateway
access** and **Local battery control (experimental)**. Both default to off.
The battery option uses the [paired gateway](#local-gateway-export-control)
and owner token. Leave Export Limit Controls off unless you also want to
change export limits. Initial pairing and token renewal require cloud access.

**Review existing automations before enabling this option.** The entity IDs
stay the same. With local control enabled, **Charge Battery From Grid** changes
from a cloud permission switch to an immediate scheduler override.

**AI Optimisation can stay enabled.** Local overrides temporarily take
precedence over the saved profile. Enlighten remains the source for the
configured profile, reserve, shutdown level, grid charging permission and
all saved schedules. The gateway tariff can report Self-Consumption while
Enlighten runs AI Optimisation, and its derived schedule can contain a
different reserve. Neither value replaces the saved settings.

Manual overrides use the scheduler modes advertised by the paired gateway.
They can work without an IQ System Controller. Timed overrides still require
an on-grid controller reading.

A locked AI control in Enlighten prevents editing the saved setting. You can
still request a local charge if the site allows import, Enlighten already
permits grid charging and the gateway confirms permission immediately before
the command. Local discharge to grid requires export permission. Some sites
omit `batteryGridMode` or return null. If no grid mode has ever been verified
in the current session, local charging requires a recent settings response
that explicitly enables `chargeFromGrid`, an eligible control and permission
from the scheduler. This exception applies only to import. A denied, unknown
or stale reported mode still blocks the request. Storm alerts and system
tasks block new overrides. You can still release an override.

| Existing control | Behaviour with local battery control enabled |
| --- | --- |
| Charge Battery From Grid on | Requests local grid charging. First allow grid charging in Enphase and check the site's import permissions. |
| Charge Battery From Grid off | Releases a grid charging override only. Other overrides are left alone. |
| System Profile | Adds supported local modes for zero net, grid charging, grid discharge, no discharge and discharge to load. While overridden, choose **Local · Release override** to return to the saved Enphase profile. |
| Schedule switches and editors | Continue to manage the Enphase schedules. |

**Release can resume scheduled charging.** Check the saved schedule before
using local control. An all-day charging window could start charging again
after release or a gateway restart. The switch reports the override, not power
flow. The gateway chooses charging power. Check a current grid meter reading
when timing or import limits matter.

The undocumented scheduler endpoint uses a pinned connection. A fresh read
checks the gateway's mode labels before a single write. The integration
checks the acknowledgement and reads back the override. It never retries a
local command through the cloud. The two controls share a 30-second poll.
Their attributes show the override (`acb_debug_mode`, released at `-1`),
the executing mode (`acb_current_mode`), the saved profile
(`cloud_system_profile`) and the gateway and cloud charging permissions
(`gateway_charge_from_grid_allowed` and `cloud_charge_from_grid_enabled`). If an active override
disappears or changes unexpectedly, the next successful read updates both
entities and logs the change without reapplying the old mode. Scheduler
readback alone cannot distinguish a restart from another controller's action.

**Release overrides before disabling local control or shutting down Home
Assistant.** The integration logs a warning if an override may still be active
during an orderly shutdown. A crash or connection failure can leave the
gateway running the last mode. Avoid multiple controllers on the same site.

#### Timed battery overrides and charge targets

The administrator action `enphase_ev.start_battery_override` uses the existing
**Local gateway access** and **Local battery control (experimental)** options.
Choose the Enphase config entry in Developer Tools → Actions. A verified
single IQ Gateway, an on-grid IQ System Controller reading and a released
scheduler are required. Grid charging also needs the permissions above.

For example, charge from the grid until the battery reaches 80% or 30 minutes
pass, whichever comes first.

```yaml
action: enphase_ev.start_battery_override
data:
  config_entry_id: "YOUR_ENPHASE_ENTRY_ID"
  mode: charge_from_grid
  duration_minutes: 30
  target_soc: 80
```

| Mode | Stop condition in addition to the time limit |
| --- | --- |
| `charge_from_grid` | Charge reaches or exceeds the target, or 100% if omitted. |
| `discharge_to_load` | Charge reaches or falls below the target or the gateway reserve. Targets below reserve are rejected. |
| `no_discharge` | Prevent discharge for the requested time. Omit the target. Solar charging can continue. |

Use a whole number of minutes from 1 to 1440. An optional target is an
absolute battery percentage from 1 to 100. The target must be above the
current charge for charging or below it for discharging. The action checks
the scheduler's aggregate charge and derives reserve from backup energy and
total capacity. It leaves the saved profile, schedules, reserve and export
settings alone. Releasing the override returns control to Enphase, which
may continue charging or discharging.

When available, **System Profile** and **Charge Battery From Grid** show
`override_mode`,
`override_expires_at` (UTC), `override_target_soc` and
`override_release_pending` while managed. These attributes can disappear
during a connection failure. The charging switch is unavailable for other
override modes. Choose **Local · Release override**
to stop early, or turn off **Charge Battery From Grid** for a charging
override. Release before changing modes. Direct manual overrides remain untimed.

Home Assistant schedules the next check 30 seconds after the previous one
finishes or at the deadline if it comes first. Each check samples the latest grid indication,
permissions and required battery readings. A missing on-grid indication,
lost permission or missing required charge or reserve reading at a check
triggers release once the scheduler can be read. The target can be crossed
and brief grid or permission changes can go undetected between checks.
Home Assistant saves the deadline and intended mode before dispatch. After a restart it
checks the paired gateway and resumes monitoring without restarting the
override. If the first read after a dispatched timed start fails or shows
a released scheduler, Home Assistant checks again after one second.
A failed read leaves monitoring active. A released scheduler on recheck
ends tracking with an unconfirmed start. Check the gateway if the mode changes later.
A different observed override is left alone. The gateway cannot
distinguish another controller requesting the same mode.

**The timer runs in Home Assistant.** An outage, a disabled integration or
loss of connectivity can delay release beyond the deadline. After a failed
release, the integration checks the mode again before retrying. Check the
gateway directly if control is unavailable. A target is unsuitable as a
hard battery or grid limit.

After a temporary storage failure, Home Assistant retries on the next check.
If Core moves a corrupt file aside, check Repairs. A missing file or a null
record looks like an empty timer to the integration. In that case monitoring
cannot resume and new commands are not blocked by the timer. Check the
gateway for an active override before sending another command.

If the log reports “Cannot restore local battery timer”, the integration
received an invalid record and blocks new overrides. Check the original gateway and release any
active override through **System Profile** before proceeding. Confirm the
scheduler reports no override (`acb_debug_mode: -1`). Back up Home Assistant
and stop Core. Move only the affected entry's
`.storage/enphase_ev.<entry_id>.battery_window` file outside `.storage` for
inspection, then start Core. If you cannot verify the gateway or identify
the affected entry, keep the record and seek support.

### Local Grid Mode

With **Local gateway access** enabled and a confirmed IQ System Controller,
the relay reader starts after a successful authenticated local settings read
on a single verified gateway. It uses `GET /ivp/ensemble/relay` over the
paired connection. Export write permission is unnecessary.
It follows the local power interval even when power metering is unavailable.
Only the operational contact (`mains_oper_state`) supplies Grid Mode.
The sensor maps `closed` to `on_grid` and `open` to `off_grid`, preserves the
existing relay attribute format and reports `source: local_gateway`.
Failures, unknown values, gateway changes or two missed intervals withdraw the
reading and restore the existing MQTT and cloud selection. A relay access
denial has its own cooldown. Grid commands and confirmation retain their
existing sources. With local access enabled, the Grid Mode display ignores
an unsupported off-grid inference from the cloud reconnect button alone.

The entry's backup monitor uses existing relay and power polls. It needs
at least two open samples with an explicit battery or solar multimode off-grid
indication on the second or a later sample. Missing mode fields preserve
continuous open observations. A conflicting on-grid mode discards them.
Two consecutive closed samples complete the interval at the first closure.
Starting Live Power during an interval allows two live polls for the next
relay read, capped by the original deadline. Expiry or a failed relay poll
discards the incomplete interval. This avoids bridging observation gaps
during gateway restarts. Observed timestamps are bounded by polling cadence
and may miss short events or the beginning of an ongoing event.

Only an outage context checked during the observed interval can classify a
utility outage. An accepted Home Assistant off-grid command within the two
minutes before opening also needs an open administrative contact and a
negative in-interval outage check to attribute user intent. A positive
outage report takes precedence. Grid commands and the reconnect UI alone
cannot confirm a transition. The calendar merges up to 64 completed local
intervals for the current verified gateway with existing cloud history.
Completed observations use a private versioned Home Assistant store per
entry, with site and gateway checks on restore. Writes are coalesced and
flushed at unload. A missing identity leaves saved observations dormant.
A different gateway clears them. Open intervals, power samples and command
intent are never restored. Entry removal deletes the store.

While islanded, meter timestamps must be at or after the opening, grid
exchange within 50 W of zero and battery reports current. The estimate uses
the reported stored Wh divided by mean discharge over up to 120 seconds.
It requires at least 30 seconds of observations and both current and average
discharge of at least 50 W. A power gap or meter epoch change resets smoothing.
These diagnostics never authorize controls or confirm a requested change.

### Local gateway health

After a successful pinned comparison, enabled gateway diagnostics share a
30-second reader independent of power, relay and control requests. It reads
`/home.json` (24-second budget) and `/ivp/livedata/status` (four seconds)
with independent permission cooldowns. The reader requires a single verified
gateway and expires samples after 60 seconds. It uses the installed firmware
from the existing serial check in `/info.xml` for up to five minutes between
verifications. No extra catalogue, owner token or cloud refresh is requested.

Connectivity keeps the cloud device counts. A negative `network.web_comm`
degrades an otherwise online site. If that online observation expires or
there is no known cloud state, the local web link supplies the status. If that link is missing too,
current MQTT attributes remain visible with an unknown connection state.
`local_reachable` indicates a successful local diagnostic read. Failed
reads withdraw the corresponding fields. The gateway upload time can
advance Last Reported, but local polling alone cannot. Report age is
measured at sample time. The primary carrier is matched by interface
name. Only numeric signal readings and recognized connection states are
copied. Network addresses, Wi-Fi names and task IDs from these documents
are discarded. MQTT counters and task IDs cannot confirm control requests.
Connectivity also displays a bounded `local_equipment` summary from existing
power, controller and inverter polls. Concurrent power and controller reads
share a single inventory request. Each reader checks authorization and keeps
its own timeout. Only the other reader may reuse a response less than five
seconds old with the same owner session and battery roster. The existing
parsed controller cache retains its own freshness rules. Equipment groups require matched
inventory. The gateway device diagnostics include the same anonymous summary.
A missed connectivity poll cannot erase a fresh warning. Connectivity
reschedules its own expiry on equipment changes. Meter status follows the
discovery receipt, with 330 seconds for normal status and 60 seconds for
faults. Other observations expire after two poll periods, with separate device
report limits of 90 seconds for the controller, ten minutes for batteries
and 16 minutes for daylight inverter reports. Explicit fresh normal reports
can establish recovery. Missing data cannot. This summary leaves cloud
alarms, task status and power validation unchanged.

Grid Profile and Export Limit subscribers share a single optional
`GET /ivp/sc/status` before the slower home read on each health cycle.
It has a two-second budget, 40-second expiry and five-minute retry delay
for missing or malformed data. Scheduler authorization failures and
Retry-After responses defer only the scheduler check. A longer server delay
takes precedence. The shared credential and device-wide cooldown are unchanged. Extract the profile display name,
open or closed disconnect state and a single explicit PEL event flag.
Only the cloud display's trailing numeric version is ignored for comparison.
No profile revision, curtailment cause, lost energy or command confirmation
can be inferred from this diagnostic snapshot.

### Local System Controller and Dry Contacts

The relay reader checks enabled controller diagnostics every 30 seconds,
including during Live Power. It reuses recent `ENPOWER` data from battery
inventory or reads `/ivp/ensemble/inventory` with a one-second budget.
One controller must match the Enlighten serial. Reports 90 seconds old
or older, more than five seconds ahead or older than the cloud report are ignored.
The local overlay expires after 60 seconds at most and clears with the relay.
The three DER codes are raw indicators. They do not identify phase wiring.

When Dry Contacts is enabled and the controller is communicating, the reader
also gets `/ivp/ensemble/dry_contacts` and `/ivp/ss/dry_contact_settings`
within a shared two-second budget. Only assigned terminals with a unique
NC1, NC2, NO1 or NO2 match can supplement a cloud load. A terminal's open
or closed position can replace a position label. Health labels remain
separate. The two override flags are presented independently. No contact
reading or setting participates in grid commands or battery control.

### Local instantaneous power

Local gateway access uses the same single-gateway identity, pinned certificate
and owner credential as the export comparison below. A successful
authenticated local settings read starts an independent read-only sampling task.
A version `00.00.01` response containing only the `site_settings` filename,
version and date also permits monitoring. It leaves the local limit unknown
and cannot authorize or confirm a local export write. Monitoring requires
no export write permission. Sites that fail authentication continue using
their existing sources. Power sampling never submits settings, requests
an owner token or wakes a cloud poll.

- Match enabled, healthy production and net-consumption meters by EID from
  `/ivp/meters`. Refresh discovery every five minutes and after invalid data
  or authorization failures. A connection loss or timeout withdraws the
  frame and breaks energy continuity. It keeps the original discovery and
  charge cache deadlines so retries still sample power at the normal cadence.
  Use aggregate `activePower` from `/ivp/meters/readings` with a common advancing
  timestamp. Accept readings up to 60 seconds behind or 5 seconds ahead.
  For a lead over 5 and up to 30 seconds, wait for two advancing readings
  from the same meter epoch within 60 seconds. Their timestamps must advance
  within 5 seconds of elapsed monotonic time. A repeated reading cannot
  qualify just because the host clock catches up.
  If a three-phase meter omits aggregate power, sum only three validated
  channels with unique IDs and the same timestamp. An invalid aggregate or
  incomplete phase set fails the sample.
- On battery sites require a complete, unique match to the known battery roster in
  `/ivp/ensemble/power`. Sum signed milliwatts and convert to watts. Read
  `agg_soc` from `/ivp/ensemble/secctrl` on the first sample after its 30-second
  cache expires or the battery roster changes. If the endpoint returns 404
  or omits aggregate charge, try `agg_soc` from a read-only scheduler request.
  The reader shares this request with the battery flag check and respects its
  access cooldown. The fallback supplies charge percentage only. When provided,
  the reported battery count must match the current roster. The battery power response can use
  either `devices:` or `devices` for its complete roster. Household watts equal
  solar plus signed grid (import positive) and battery (discharge positive).
  On sites with a known generator or legacy AC Battery, skip local sampling
  when household power is required because the balance omits those devices.
  Clamp small negative residuals to zero and reject residuals below −50 W.
- Target 30 seconds between sample starts, or 5 seconds during Live Power.
  Session changes reschedule the next read from the last sample start. Each
  acquisition has a four-second budget. Repeated meter timestamps do not
  refresh the display. Local frames expire two intervals after receipt
  (60 seconds normally, 10 seconds during Live Power). A failed read releases
  the local frame immediately. Ordinary retries follow the same cadence.
  A denied power read (HTTP 403) pauses power sampling
  for at least five minutes, honoring longer Retry-After delays.
- The existing sensors and card use one receipt timestamp per frame. Explicit
  diagnostic display trials retain their own measurements. Live MQTT, scheduled
  MQTT and polling remain available for fallback. Charger readings, relay modes,
  profile confirmation and automation inputs internal to the
  integration keep their own data sources. External automations that use these
  sensors see the new values and cadence.

#### Local meter diagnostics

The optional Production Meter and Consumption Meter entities retain their
cloud discovery and identity. They subscribe to the same local power cycle
and expiry timer. No extra HTTP requests are needed. Discovery matches
enabled production and net-consumption meters by unique EID. The five-minute
configuration cache supplies `phase_mode`, `phase_count`, `metering_status`
and `status_flags`. A current meter reading supplies `connected` and
`last_reported_utc`. An explicit meter fault invalidates site power and
can still report its flags after the session guard succeeds. Cloud equipment
errors take precedence. A cloud warning remains visible unless the gateway
reports an error. The `status_source` attribute identifies the selected status
independently of local measurements. Failed or expired reads restore cloud diagnostics.

`phase_measurements` lists the original one-based channel position,
`voltage_v`, `current_a`, `frequency_hz`, `active_power_w`, `apparent_power_va`,
`reactive_power_var` and `power_factor`. The gateway may report three slots
with only one configured phase. Require the configured number of distinct
channels at the meter timestamp. The 80–400 V and 40–70 Hz filters exclude
unwired inputs and implausible readings.
Power factor stays unknown for zero apparent power, a sign mismatch, an
out-of-range value or a difference over 0.05 from channel watts divided by VA.
Measurements can differ from aggregate readings during load changes.
Only when a three-phase meter omits aggregate active power can three
validated channels supply site watts and contribute to the household
consumption estimate. Solar production, grid import and grid export energy
still use the meter counters. Channel attributes stay out of recorder history.

#### Local IQ Battery telemetry

On battery sites, the power reader also requests `/ivp/ensemble/inventory`
every 30 seconds and when the battery roster changes. This optional read
uses the pinned gateway and the same owner credential. Power reads run
first. Inventory gets up to one second within the four-second acquisition
budget. Both 30-second caches use the poll start time. An inventory timeout
or HTTP 403 leaves ordinary power readings intact. HTTP 403 has a separate
inventory cooldown. HTTP 401 invalidates the shared owner token and other
responses with Retry-After can pause all gateway reads.

- Match the communicating ENCHARGE inventory and power rows by serial.
  Missing, duplicate or unexpected members prevent a local battery snapshot.
- Use `ENC_agg_avail_energy` from the existing 30-second `secctrl` cache,
  validate against `Max_energy` and convert Wh to kWh. This is stored energy
  including the reserve. Rated power does not establish available power.
- Read per-battery `soc` and signed `real_power_mw` on each power poll.
  Local status requires a recognized inventory LED code. A missing or
  unknown code falls back to Enlighten. With a recognized code, negative
  power means charging and positive means discharging. At zero use the
  inventory LED state. Inventory LED code `7` (battery error) or a current
  Enlighten fault takes precedence over power direction, even if Enlighten
  omits the LED code.
- Use `last_rpt_date` for battery freshness. A per-device reading uses its
  own clock. Site energy and Battery Last Reported require fresh reports
  from every included member and show the latest device report in the
  diagnostic. A newer cloud report takes precedence for the affected sensor.
  A failed or expired power frame withdraws the local measurements.
- Battery Status adds optional temperatures, DC switch state and recognized
  grid and administrative states from that report. Read `/ivp/ensemble/status`
  and `/ivp/sc/sched` with the 30-second inventory refresh. Require the same
  serial set for type 13 battery rows and a complete set of positive ratings
  before summing watts. Scheduler flags require a matching battery count and
  explicit booleans. Battery Overall Status keeps its cloud state and adds
  these site diagnostics alongside `ENC_agg_soh` from the controller.
- Battery Overall Charge checks `meters["IQPM status"]` in
  `/ivp/livedata/status` on each successful local battery power sample.
  Require a supported report less than two polling intervals old with
  consistent running and total counts. A fresh MQTT frame can supply
  missing PowerMatch information while local charge stays selected.
  Each additional GET has a 750 ms ceiling within the existing power
  deadline. Permission cooldowns are scoped by resource, sharing the
  live data cooldown with gateway connectivity.
- These readings only update the existing sensors. Controls, individual
  health, cycle counts and available power keep their existing inputs.

#### Local lifetime energy

The same validated frames feed the existing lifetime sensors independently
of the MQTT display. The production meter supplies delivered Wh. The net
consumption meter supplies delivered Wh for import and received Wh for
export. An absent or invalid counter affects only that direction.
Household energy integrates the household power balance. Battery charge
and discharge integrate the negative and positive parts of battery power,
splitting a linear change at zero. All three estimates use the actual time
between meter reports.

Each sensor keeps its fractional local total separately from the guarded
Enlighten baseline and daily checkpoint. The first sample anchors the meter
to the existing total, so a gateway with a shorter history cannot replace
site history. The last measured counter and a digest of gateway and meter identity
allow direct readings to bridge interruptions of up to 30 minutes.
A replacement meter, regression or implausible jump breaks that comparison.
Power estimates never span restarts, failed reads or gaps longer than two
polling intervals.

The displayed total survives restart and source loss. Accepted cloud reports
replace intervals they cover. Only complete intervals starting at or after
the report time contribute on top of the cloud total. A lower estimate holds
the display steady until subsequent energy absorbs the difference. Each
sensor keeps up to 360 pending increments, combining older ones during long
outages. Confirmed lifetime resets clear this history.
The gateway never receives a write for energy monitoring.

#### Local power diagnostics

In the downloaded integration diagnostics, check
`coordinator.export_limit.local_health`. This section is available with
local access even when export writes are disabled.

- `grid_charge_block_reason` shows why local charging is blocked. For example,
  `settings_unavailable` means missing, failed or stale cloud settings and
  `gateway_permission_unverified` means the gateway did not confirm permission.
  `timed_override_pending` means an existing timer or pending cleanup blocks
  new overrides. An active manual mode can also disable the switch until
  released through **System Profile**.
- `power_status` and `power_last_success` (Unix seconds) show reading health.
  `power_failure_stage` identifies the last failed step, such as meter
  discovery, battery power, scheduler charge, meter timestamp or power balance.
  An `inventory` failure can occur before the first request if the gateway
  is ambiguous or the available meters cannot cover the site's equipment.
  A successful new sample clears the failure stage.
- `live_power` reports session status, display source and complete and rejected
  MQTT frame counts while the local display is attached. A silent MQTT stream
  can reach the 25-second startup timeout while local samples are arriving.
  Fresh power from the selected gateway keeps the session active without
  extending expired MQTT data or the provider's session limit.

Disabling local access stops sampling and
forgets the pairing without sending any change to the gateway.

### Local battery reserve

Enable **Local gateway access** to use the existing **Battery Reserve** number
with a paired IQ Gateway. This works independently of the optional local
battery overrides. Writes still use Enphase BatteryConfig, including the
existing profile, permission, AI Optimisation and reserve limit checks.
The integration never edits the local tariff or changes operating mode to
apply a reserve.

The number displays the controller's adjusted backup percentage from
`/ivp/ensemble/secctrl`. It reads every 30 seconds and checks every five
seconds during the ten-minute confirmation window for a pending request.
After a timeout, 30-second reads can still detect a late match while cloud
status remains unconfirmed. An invalid or unavailable reading
falls back to the cloud value. A sample expires after 40 seconds.

- `reserve_source` identifies `local_gateway` or `battery_config`.
- With a local reading, `configured_reserve_percentage` shows the gateway
  setting and `cloud_reserve_percentage` shows the integration's last
  confirmed BatteryConfig value. These can differ from the adjusted reserve.
- A fresh read started after submission must match the requested percentage
  in both controller fields for `locally_confirmed` to become true.
  During cloud reconciliation the number reports
  `control_update_status: locally_confirmed`. The existing `pending` flag,
  write lock and update status sensor continue tracking Enphase confirmation.
  A local match never triggers a second write or dismisses a cloud timeout.

### Local gateway export control

Enable **Configure → Features → Advanced Features → Local gateway access**
and save. This switch is off by default. Home Assistant must resolve
`envoy.local` on a trusted network with one active IQ Gateway for the site.

| Local gateway access | Export Limit Controls | Behaviour |
| --- | --- | --- |
| Off | Off | Export monitoring and controls are off |
| Off | On | Existing cloud reads and writes |
| On | Off | Compare local and cloud export settings without changing export limits |
| On | On | Send export changes directly to the paired gateway and check Enlighten for synchronisation |

After a verified cloud read, the integration automatically checks the
certificate validity dates and compares the serial in the certificate
and local device information with the Enlighten inventory. It saves the
first matching certificate fingerprint before requesting an owner token.
There is no pairing prompt. This is trust on first use. A device on an
untrusted network could impersonate the gateway by copying its serial.
If discovery fails, the integration retries on a later eligible read.

Inspect **Export Limit** in Developer Tools → States. A successful
observation shows `matched` or `different` for the enabled state and
absolute wattage, the gateway's own `slew_rate`, a separate
`slew_rate_matches` flag and a Unix timestamp in `sampled_at`. A disabled
gateway returns null watts and rate. A zero rate reported by the cloud
can differ from the local rate even when both report zero export.
`metadata_only` means the pinned gateway accepted the owner credential but
provided no export settings. Authentication clears a previous certificate
warning without confirming a pending export change. The selector stays
unavailable until settings return.
`checking` means the integration is verifying gateway access or comparing
export settings. For `unavailable`, check
name resolution, network connectivity, account access and gateway
support. For `certificate_mismatch`, verify the device before pairing again.

A changed certificate blocks local reads and raises a Home Assistant
Repairs warning. Turning off **Local gateway access** and saving forgets
the certificate without changing the export limit. Verify any replacement
independently before turning the option back on.

Background comparisons run outside the cloud request lock at most once
per minute for the same credentials and gateway. Writes use the existing
selector, services and confirmation flow. They require a fresh cloud
inventory and a matching local target. A cloud slew rate of zero is a
placeholder. The gateway's positive rate can be preserved when no rate
is supplied. Unknown settings formats and conflicting targets block writes.

The runtime reserves the request before sending one pinned
`POST /ivp/ss/dpel`. It rechecks device identity, credentials and the
local baseline before dispatch. A fresh GET must match the requested
enable state, watts and active slew rate. If the first read still has
the old settings, the integration reads again after one second.
A lost response never triggers another POST.

The Export Limit sensor shows the verified gateway value immediately,
with `request_status: local_confirmed`, `readback_source: local_gateway`
and `cloud_sync_status: pending`. A fresh, identity-verified gateway match
sets `pending: false` and supplies the gateway read time to control clients
such as Energy Planner. A disabled limit has no active slew rate. When a
default is configured, clients receive that default with
`slew_rate_verified: false` and `reported_slew_rate: null`.

While Enlighten catches up, a new service request can use the last verified
local settings as its baseline. Both preflight and the final read before
dispatch must match those settings on the same gateway. An unchanged target
does not send another command. Missing, stale or contradictory local evidence
blocks this path. A stored receipt alone cannot authorize a new write.

The existing poller checks Enlighten in the background. When the cloud
target matches, the reservation clears and the status becomes
`confirmed`. A cloud rate of zero cannot verify the rate independently.
If the cloud falls behind, synchronisation becomes `unconfirmed` and
the integration continues checking. It never sends a second command
through Enlighten. Configuration readback alone cannot establish
whether surplus production was curtailed.

The reader pins HTTPS for both `GET /info.xml` and `GET /ivp/ss/dpel`.
It matches the local serial against the verified cloud inventory before
asking Enlighten for an owner token using `GET /entrez-auth-token` with
`serial_num`. Only the fixed cloud origin receives the session cookie.
The local gateway receives only the serial-bound bearer credential on
pinned settings, telemetry and control requests. Redirects and
environment proxies are disabled.
The reader checks the ES256 token format, owner role, serial and expiry.
The gateway authenticates the signature. The token is renewed on the next eligible read within
one hour of expiry. Settings access denial invalidates the token. An HTTP
401 on an optional read also invalidates it, except on the scheduler status
endpoint (`/ivp/sc/status`), which has its own access cooldown.
An HTTP 403 pauses only the affected optional reader for at least five minutes,
respecting longer retry delays. Issuance attempts are
separated by at least five minutes and respect longer provider delays.
A changed credential revision stops the current readers. A reload can
restore monitoring only through the checks below.

#### Read-only monitoring without an Activation UI token

If the integration cannot extract a usable Activation UI token and referer
from the Enlighten settings page, local monitoring can start from a single
verified gateway in the site inventory. The integration checks the certificate
and serial, pins the gateway and requests its owner token without reading
local export settings. Missing or ambiguous inventory, an expired session
or an explicit access denial cannot start this path. Export Limit remains
unavailable and retries independently.
In diagnostics, `local_health.status` reports `monitoring` after the gateway
identity and owner credential checks succeed without an export comparison.
Check `power_status` for actual meter availability. Local export and battery
commands remain blocked until cloud verification resumes.

#### Read-only monitoring during cloud outages

A transient settings or inventory failure detaches verified readers from
export control. The ten-minute display deadline still withdraws the cloud
settings. It no longer cancels healthy local readers. The usual sample
age limits, optional endpoint cooldowns and cloud retry schedule remain in
effect. The `local_monitoring_only` attribute on Service Status and on
Connectivity with local health indicates this mode. Local export writes
and battery scheduler commands, including release, are blocked until cloud
verification resumes. The monitor cannot settle a pending export request.

Following a successful comparison, the integration caches the owner token
in an entry-specific private store for a single supported gateway. Fernet
protects it with a key derived from the existing session cookie, account,
entry, site, pin, serial and battery topology. This protects the cache file
alone. Anyone with the full Home Assistant configuration could recover
the credential. Disabling local access or removing the entry deletes it.

Cold setup can continue after a transient first refresh failure if the
restored discovery inventory identifies the same unique gateway and fresh
pinned identity and authenticated settings GETs succeed. No cloud success
or export confirmation is inferred from a local read. Site-only setups can
complete the core refresh even if optional cloud requests fail. Check
individual endpoint health for cloud availability. Readers discover meter configuration
again and use the existing energy checkpoints and equipment rosters.
Sleeping panels do not erase the roster. Expired tokens, identity conflicts,
denials and TLS errors do not qualify for fallback. Normal cloud polling
resumes without replaying a write.

#### Local recovery and diagnostics

A transient renewal failure leaves a previously verified owner credential
usable for the same gateway until its last 60 seconds. Missing, malformed,
expired or rejected credentials cannot authorise a new request. If a gateway
rejects cached access, the reader can renew once and repeat the settings
GET when issuance is allowed. A rejection of newly issued access stops
that attempt. The integration never replays a POST to recover access.

Failed background comparisons wait at least 60, 120, 240 and then 300
seconds between attempts. The next eligible cloud poll starts the read.
Longer provider delays take precedence. A successful observation resets
the failure count. A pending local write can be recovered after a lost
response or restart by observing the same gateway, requested target and
active slew rate. The local confirmation time remains separate from a
submission acknowledgement. The existing cloud poller settles the request.

Download integration diagnostics and inspect
`coordinator.export_limit.local_health` for the last failure stage,
consecutive failures, next eligible check, renewal status and cooldown,
remaining owner access, most recent write outcome and cloud sync status.
Times are Unix seconds and durations are in seconds. A `confirmed_late`
outcome means a later read matched the request. It cannot establish which
client changed the device. Health data excludes raw exception messages,
gateway identifiers, certificate fingerprints, cookies and tokens.

## Endpoint retry persistence

Local gateway access uses a separate per-entry store for the observation
failure count, next comparison, owner issuance cooldown, device deadline and
separate access cooldowns for optional reads, including gateway health and MQTT.
These delays survive reloads, including after denied access. No credentials,
device identifiers, raw errors or HTTP response bodies are saved there.

For cloud discovery endpoint families with backoff, the entry discovery snapshot
stores the UTC retry deadline, failure count, support state and HTTP status
(429 or 5xx) or a transport marker for timeouts and client connection errors.
Setup converts unexpired deadlines to monotonic waits and keeps the failure
count so another failure advances the schedule. Manual refresh can bypass
the endpoint wait for ordinary polling. Grid Profile catalogue and write
readback requests retain their separate admission rules, including provider
retry deadlines. A successful read clears the saved retry. Authentication failures,
permission denials and successful response cache lifetimes are excluded.
For shared Grid Profile reads the snapshot also records the explicit provider
deadline separately, so a forced refresh after restart can skip only local
backoff. Older Grid Profile retry snapshots remain readable.

IQ Gateway Connectivity uses the optional `site_today` family for the site-wide
Data Update Pending attribute. Forcing device inventory refreshes the roster
but keeps this separate ten-minute cache. Heat pump daily energy reads can
refresh the flag sooner. During cold discovery, inventory waits for HEMS to
identify a heat pump before requesting the same data. Dashboard diagnostics
can explicitly refresh the flag and transport details. All three paths honor
the shared failure cooldown, including after a reload. Only dashboard reads
replace the gateway transport flags.

## Coordinator And Refresh Flow

The EV charger's persistent Default Charge Level comes from charger configuration
readback. Summary `chargeLevelDetails.defaultChargeLevel` is only a fallback when
that field is absent; its older values and `disabled` label cannot overwrite
configuration readback, including an explicit unset value. Startup summary
enrichment follows the same precedence. While a default-current write awaits
numeric readback, the number retains its last confirmed value and reports the
pending command separately. Non-finite current values are treated as unset and
cannot block a new current write. An acknowledgement alone does not confirm the write.
Failed or cancelled commands accept subsequent unset readback. Fresh startup
summary values can replace older summary fallbacks when config readback is absent.
The Current Amps sensor shows Unknown in Green and Smart modes because Enphase
manages the current. In Manual and Scheduled modes it shows the session setpoint,
which can differ from the persistent default. If the setpoint is missing, the
sensor uses the saved setting or the coordinator’s start-current fallback.
An active safe limit during charging takes precedence in those modes. The
sensor does not measure the current drawn by the vehicle.

Config-entry diagnostics include `coordinator.evse.charger_config`. Each
charger's `settings` records the most recent read of `DefaultChargeLevel`,
`sessionAuthentication` and `rfidSessionAuthentication` in memory. Each
observation includes its age in seconds and whether the response returned
the setting. An absent field differs from an explicit `null`. The integration
keeps only recognized values for `value`, `reqValue` and `status` and redacts
unexpected content. A requested value does not confirm an applied change.
Downloading diagnostics makes no additional charger requests.

For chargers with configuration-confirmed Default Charge Level support and an
explicit false `evse_charge_level_gen1` flag, Manual mode uses the native
persistent current setting. Charging Amps retains its entity ID and writes
Default Charge Level without restarting the charging session. Once native
support is confirmed, new chargers expose only Charging Amps. Home Assistant
keeps any existing Default Charge Level entity hidden and callable under its
original ID, including custom IDs. If the user hid or disabled Charging Amps,
an existing visible Default Charge Level stays visible. This preserves access
to the control. Automations can still write the persistent default in any
mode by targeting the original entity ID directly. Home Assistant excludes
hidden entities from device, area, floor and label targets. Charging Amps
keeps its existing mode-specific behaviour for those targets.
If Gen1 is confirmed later, the integration
removes its own visibility restriction and respects user-hidden entities.

Some chargers retain `reqValue` after applying a Default Charge Level change.
A fresh configuration read after acknowledgement can confirm that echo only
when integer `status` is 1 and both `value` and `reqValue` match the accepted
whole-amp limit. For example, both fields can contain `"17.0"` for 17 A.
Duplicate rows, fractional currents and malformed statuses cannot confirm a
write, including late feedback after timeout. Older chargers can still
return just the whole-amp value.
An accepted write response alone cannot confirm the setting.

A Manual start normally omits `chargingLevel`. When a default current write is
pending for that charger, Start waits for submission to finish and sends the
accepted current as a strict session limit where supported, without waiting
for config readback. Chargers without session current control require
confirmed readback before their connector-only start. A pending `reqValue`
takes precedence over the previous `value`. With no pending target, the PUT
response's `value` is the accepted limit, even when lower than requested.
A higher response cannot raise the Manual start limit above the selection.
An explicit start service argument takes precedence. Automatic recovery
follows the latest default for a slider-based start, even when the original
Start included a temporary limit. The runtime keeps an
accepted connector and explicit limit together, separate from the transport
cache, and reuses both when automatically resuming the same intent. A
superseded Start invalidates recovery before the next command acquires the
lock, even if that command subsequently fails. A successful Stop, observed disconnect,
charger removal or runtime unload clears it. A new accepted connector-only
Manual start records the absence of an override explicitly. Native automatic
recovery is skipped when the original start intent is unknown, including after
reload, rather than potentially increasing an explicit limit. A disconnect
requires fresh, explicit plug-state evidence after a known connection; missing
telemetry or a synthetic disconnected flag from normalization cannot clear it.
Timestamped plug reports must be newer than both the accepted Start and the
last accepted sample. Chargers without timestamps can still report explicit
disconnects until timestamped evidence is available.
An invalid explicit limit is not silently dropped or increased on resume.
The Current Amps sensor prefers the active session current, then the explicit
session limit, then a temporary limit from an accepted Start while its own
default write is pending, then the confirmed default. Native Manual power estimation uses
the new refresh row and applies the default ceiling only for a known implicit
start. After a reload or external start, a missing session current leaves the
hardware limit as the ceiling. A cumulative energy window retains its highest observed
native current ceiling until the meter baseline advances, so decreasing the
current does not truncate energy measured before the change. Missing
configuration falls back to hardware throughput
limits instead of a stale transport cache. Neither path treats the synthetic
last-set value as the native default. Active safe limits still take
precedence for the Current Amps sensor. Scheduled, Green and Smart modes and chargers without the required
capability evidence keep the existing behavior. If native support was discovered
in this runtime and configuration becomes unavailable, the Manual control must
not silently fall back to a restart. An unknown charge mode also blocks
implicit starts and legacy current writes or queued restarts on known native
chargers. An explicitly true Gen1 flag invalidates cached native detection.
Each Stop request in a legacy current restart rechecks eligibility at dispatch,
including retries after waiting for the charger lock. If eligibility changes,
the entire restart is cancelled. This guard does not apply to an explicit Stop.
Once Stop succeeds, the restart uses the current captured when the adjustment
was queued. Each Start attempt rechecks mode and current limits, including
after the refresh and restart delay. A newly discovered native Manual charger
can resume at the requested current, but cannot substitute its saved default.
The slider rechecks Manual mode and support at dispatch. If a refresh
changes a temporary adjustment into a native or unknown-mode operation,
the adjustment fails and the user can retry. Direct Default Charge Level
writes remain independent of the slider's Manual mode requirement.
Automations that relied on a temporary
start-current override should use the explicit start service argument instead.


`coordinator.py` owns polling cadence, auth refresh coordination, endpoint health, backoff state, runtime managers, and normalized integration state. `refresh_plan.py` defines which endpoint families are refreshed in each phase. `refresh_runner.py` executes those plans and isolates optional endpoint failures so one unhealthy Enphase service does not fail the whole coordinator refresh.

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant Coord as EnphaseCoordinator
    participant Runner as RefreshRunner
    participant Client as EnphaseEVClient
    participant Runtime as Runtime managers

    HA->>Coord: async_refresh
    Coord->>Runner: run refresh plan
    Runner->>Client: fetch endpoint families
    Client-->>Runner: raw payloads or typed errors
    Runner->>Runtime: update family state
    Runtime-->>Coord: normalized snapshots
    Coord-->>HA: coordinator data update
```

The coordinator distinguishes core failures from optional endpoint failures:

- Auth failures can trigger Home Assistant reauth or an auth-block repair issue.
- Rate limits and cloud outages enter bounded backoff and expose diagnostic sensors.
  The main refresh samples a delay up to five minutes for HTTP, network and
  invalid payload failures. At saturation the default range is 270–300 seconds.
  A longer slow polling interval or provider Retry-After takes precedence.
  Charger status 5xx responses retain their separate recovery policy.
  The active backoff guard requests at least one second before a coordinator retry
  to avoid immediate rescheduling from Home Assistant clock rounding. The separate
  expiry timer still clears backoff state and requests recovery at the deadline.
- If charger status has no reusable cache, transport failures before response
  headers use Home Assistant's info-level `UpdateFailedUnreachable`.
  TLS validation failures, local queue timeouts, and failures after headers arrive
  retain their existing error handling.
- Optional endpoint failures mark that family stale, preserve recent useful data where safe, and report repairs when needed.

EVSE schedule reads use a separate in-memory cooldown per charger. After a
failure, automatic reads resume on the first poll after 5, 10, 20, then 30
minutes. A successful read resets the delay. Explicit refreshes and write
verification can bypass the local delay but respect provider Retry-After and
the shared scheduler outage guard. A provider deadline applies to the charger
that received it. A shared outage also pauses other chargers until the shared
guard expires. Active deadlines survive entry reloads.
Schedule sync diagnostics use local `[schedule_charger_N]` aliases and include failure
counts and remaining seconds under `read_cooldowns`. A blocked post-write read waits
for both provider and shared scheduler deadlines. A replacement that requires a
preparation read stops if that read is blocked or fails.

`endpoint_policies.py` defines immutable cache and cooldown policies separately
from the coordinator. Each config entry receives its own policy mapping and
health state. Feature runtimes can use the public `endpoint_family_should_run`,
`note_endpoint_family_success`, and `note_endpoint_family_failure` services;
`CurrentPowerHost` is the narrow typed contract used by the current-power runtime.
Private coordinator entry points with current callers remain available; unused
forwarding methods have been removed.

`cloud_incident.py` tracks each entry independently. Three concurrently failing
service groups trigger an outage. Related endpoints such as battery settings
and battery status count once. Recovery starts when fewer than three groups
are failing and ends on a subsequent poll once all affected groups recover.
The incident clock starts on observation and resets on reload. Individual
endpoint cooldowns still survive reloads.

During an incident the normal follow-up plan admits two repeatedly failing families
per poll, oldest first. Healthy reads and explicit refreshes retain their
normal paths. For new transport failures, HTTP 429 and HTTP 5xx errors the shared
endpoint policy caps the local delay at 15 minutes before applying provider
deadlines. The event read budget is eight seconds per refresh task.

Service Status uses a 30-minute measurement age threshold by default. Idle
chargers can report hourly, so each charger with `actual_charging` set to
false gets 75 minutes. Active chargers and chargers with unknown activity
retain the 30-minute threshold. Diagnostics show the oldest stale charger
report across the site.

Service Status also allows 75 minutes for site energy on a confirmed
charger-only site. Every charger must have a current, observed idle status
and a report less than 75 minutes old. Fresh positive MQTT charging power
on any charger (total or per phase) overrides an idle poll. The charging
power sensor and Service Status use the same sample expiry and idle report
ordering. Grid power and estimates do not count as charging evidence.
The display uses the existing bounded
gateway inventory renewal window. Charging (including a new session), unknown
activity, conflicting inventory or missing storage evidence restores the
30-minute threshold immediately. Endpoint failures, energy values, statistics
and request scheduling are unchanged.

The inventory runtime
caches device reports for 10 minutes. The shared inventory topology policy
enforces failure cooldowns and leaves successful read caching to the runtime.
A successful read with an unchanged gateway report still ages from the original
report time. The gateway phase map retains its separate six-hour cache.

Solar checks start after 30 minutes above the horizon. On sites with only
inventory timestamps, a microinverter report that was fresh when fetched gets
one inventory cache interval plus the normal 30-minute window, measured from
the provider timestamp. If dashboard reads delay the cache start, the allowance
lasts at least until that cache expires. An old report on a new inventory read or an
established timestamped power feed uses the normal threshold. This exception
changes only Service Status and does not extend power availability.
A working MQTT power feed makes the idle
cloud power fallback irrelevant to that check. Only verified cumulative energy
is retained on expired reports. Inverter power expires at the earlier of the
provider sample and local receipt deadlines. A failed settings read blocks
battery writes that depend on it. Schedule failures independently block
schedule edits. Recovery requires a successful read of the affected data.

`runtime_health.py` defines narrow typed endpoint-health and HEMS authentication
contracts used by battery, inventory, and heat-pump runtimes. The shared adapters
contain legacy private-method fallback; feature code uses public host services.
`battery_grid_helpers.py` owns pure grid-relay payload traversal and normalization,
with compatibility methods retained on the battery runtime.

Clearing the shared HEMS authentication pause also releases inventory and
heat-pump runtime delays inherited from that pause. This applies to the manual
Clear HEMS Auth Backoff action, natural expiry, successful HEMS reads, and
credential replacement. Runtimes retain cached payloads and unrelated endpoint
cooldowns; entities recover only after successful readback. Clearing backoff
does not obtain missing credentials. Use the integration options' Authentication
menu to start reauthentication when the stored credentials are incomplete.

HEMS inventory, heat-pump state and energy split reads prefer the entry's
manager bearer when it has a future expiry. If its expiry is unknown or past, these reads can
use a distinct stored access token with matching account claims and a future
expiry. A HEMS HTTP 401, including when the expired manager bearer was
omitted, permits one such retry unless
Enphase supplied `Retry-After` or the credentials changed. The retry never
uses the shared cookie jar to select a bearer or initiates a password login.
When the access token is absent, expired or identical to the rejected token,
the read can request a replacement through
the same isolated session renewal used by VPP, even if VPP is disabled. Both
share the entry lock, persisted cooldown and suspension. The retry must use a
different token, including when the manager cookie rotates. An automatic cookie-only refresh
retains an unexpired, account-matched access token only when the cookie and
session ID are unchanged. Otherwise the client clears the old access header
along with the stored token. Explicit reauthentication replaces credentials.
When HEMS failures are outstanding, a cookie-only stored login reports
`token_unavailable` and preserves the HEMS circuit. HEMS failures alone do
not schedule password retries or make access tokens mandatory after HEMS recovers.
Clearing the pause with failures outstanding prevents Try Reauth Now from
reusing an earlier login. Config entry and heat-pump diagnostics include
`heatpump_runtime.session_renewal` even with VPP disabled. Its attempt time,
HTTP status and outcome describe the current runtime. The separate
`last_hems_success_utc` records an accepted HEMS read, independent of login.
If the retry also fails with 401, the coordinator counts one failure.
A positive Retry-After on inventory, heat-pump state or daily energy HTTP
failures blocks only that endpoint beyond the shared pause, even after a manual
clear. Endpoint deadlines persist across reloads. Setup and reconfiguration also
respect inventory deadlines and carry new waits into the entry. For a verified site,
reconfiguration shares provider waits before submission without changing credentials. If the token
endpoint rate limits login, the entry also preserves its deadline for subsequent
HEMS and VPP session renewal across reloads. An independent automatic login
can still establish a cookie session during a provider wait, but skips the optional
token request until the wait expires. The local renewal floor does not block login.
Enlighten event history and absent energy split responses cannot establish
HEMS recovery. The `hems_credential_selection` diagnostic describes the last
selection using source, account match, expiry categories and retry status.

An entry's public `runtime_active` boundary prevents retired coordinators from
publishing updates, refreshing, or retaining new background tasks. Entry unload
waits for platform shutdown and runtime teardown even if its caller is cancelled,
so Home Assistant can finish the config entry state transition. Tariff follow-up
stages check retirement around external awaits. An acknowledged cloud write
keeps its result without starting additional work on the retired entry.
Refresh plans check retirement before invoking each scheduled callback and skip
its late error handling. Device inventory also guards both the gateway phase-map
and the inventory request at the transport and result boundaries. Retired inventory batches discard pending topology notifications
as they unwind.

Authentication refresh uses its own lock and one shared, cancellation-shielded
login task, so a 401 during a poll cannot reacquire the poll lock. JSON and HTML login-wall
responses use the same shared refresh, including reuse of a recent success, and
retry once before surfacing an authentication failure. Both paths preserve
endpoint policies that disable stored-credential refresh. Failed login-wall
refreshes retain the typed login-wall error so BatteryConfig can try alternate
credentials and the refresh runner can apply rejected-login cooldowns. Each retry
builds authentication headers from current credentials. Entry retirement cancels
the shared login and discards its late result before any auth state or Repairs
update. A waiting manual reauthentication call returns failure without setting
a retry cooldown when retirement cancels its login. Startup enrichment
merges its changes into current charger data after awaits, preserving intervening
commands, polls, and removals. Warmup compares each stage result with the last
snapshot delivered to entity listeners before notifying them. Its working charger copies share
nested values and replace fields. Unchanged charger snapshots reuse their
immutable history, even when another field changes. Readiness and entity-visible
freshness transitions still publish when charger values stay the same.

Cloud request metrics are scoped to logical operations. Core refresh, startup
warmup, inverter polling, session-history enrichment and schedule sync use separate scopes, so
the coordinator's rolling performance history reports only work performed for
that refresh. Failed and cancelled refresh attempts are retained in the same
bounded history. Request-layer queue, network, and parsing totals are included
when the HTTP boundary supplies them.

Startup diagnostics expose setup import, platform forwarding, activity setup, and
cached-reload teardown times alongside the core, power, and warmup milestones.
Deferred charger warmup reports its own stage and cloud request timings.
Entity readiness tracks first state writes, usable states, and accepted live
publication for site consumption power, battery charge, and charger status and
power. Diagnostics count representatives that wrote a state during observation
and report milestone counts and elapsed-time ranges by family. The observer is
bounded and removes each state
subscription after that entity's first usable live write. Once warmup finishes
and the watched entities are ready, the observer releases its registry
subscription. Cached values can make an entity usable before the first live
measurement.

### EV charger gateway connectivity diagnostic

`SummaryStore.gateway_connectivity` projects the currently cached summary into an
identifier-free observation via `evse_gateway_connectivity.py`. It never fetches
or falls back to persisted coordinator metadata. Missing/duplicate charger rows,
failed/stale summary responses and conflicting flags cannot report connectivity.
`binary_sensor_gateway.py` exposes a connectivity diagnostic with unknown state
when evidence is unavailable. The sensor uses the existing summary polling and
exposes the cloud receipt, charger report, and connection event as attributes.

## Cloud Client

`api.py` is the stable public compatibility facade for the HTTP boundary. It
retains `EnphaseEVClient` and the existing authentication/error imports used by
the integration. Cohesive implementations live under `api_client/`:

- `transport.py` owns injected-`ClientSession` authentication requests and response handling.
- `auth.py` owns login, MFA, cookie, and XSRF request shaping.
- `site_surface.py` owns site telemetry and VPP behavior.
- `header_surface.py` and `request_surface.py` own per-attempt headers, authenticated retries, timeouts, and response decoding.
- `battery_surface.py` owns BatteryConfig settings and schedules.
- `evse_surface.py` owns charger controls, livestream, and EVSE scheduler requests.
- `dashboard_surface.py` owns dashboard, tariff, inventory, and history requests.
- `activation_surface.py` owns installer grid-profile requests.
- `mqtt.py`, `errors.py`, and `common.py` hold MQTT parsing, sanitized error metadata, and shared guards.

The facade remains intentionally thin for migrated slices. New cloud behavior
should be added to a cohesive internal surface rather than growing `api.py`.
Transport modules accept the injected `ClientSession`; surface functions use the
client facade through typed boundaries and do not create or own sessions. This keeps the boundary suitable for eventual
extraction into an independent async client library without adding a runtime
dependency today.

Several Enphase surfaces behave like browser-backed applications rather than stable public APIs:

- Enlighten pages and XHR endpoints need browser-like headers and cookies.
- BatteryConfig has multiple auth/header/XSRF shapes depending on site, region, and firmware.
- Scheduler and EVSE control endpoints can accept writes before read endpoints reflect the new state.
- Some optional endpoints return HTML, login pages, or non-JSON success responses.

Keep new endpoint handling inside `api_client/` or narrow parser modules so
coordinator and entity code remain normalized. Preserve compatibility exports
from `api.py` when moving existing behavior.

The shared Enlighten read budget includes the session history and Grid Profile
catalog POST requests, the Export Limit form GET and the cross-origin Activation
reference request. Optional enrichment and background Export Limit reads reserve
core read capacity. Endpoint-family cooldowns use `cloud_retry.py` to interpret
numeric and HTTP-date Retry-After headers.

### Weather child coordinator

Weather is the deliberate exception to the one-main-coordinator polling model.
It is optional, discovered independently, and uses a 15-minute cadence that
should not affect core integration availability. The weather platform therefore
owns an `EnphaseWeatherCoordinator` child. The config entry's typed runtime data
tracks both the child and its discovery task, unload explicitly cancels/releases
them, and config-entry diagnostics report discovery and update health. Entities
must not create additional independent coordinators without documenting the
lifecycle and diagnostics ownership here.

Weather discovery and ordinary polling share the same monotonic provider retry
deadline. A stopped child cannot fetch or publish a response completing after
retirement.

## Runtime Managers

Runtime managers keep endpoint-family behavior out of the main coordinator:

- `export_limit_runtime.py` exposes guarded apply for Energy Planner recovery.
  It compares the prepared gateway snapshot under the write lock. Every Export
  Limit write checks that the entry is active after connection acquisition and
  before header serialization. Guarded callers also recheck their authority at
  that boundary. The runtime saves intent before connecting and clears it only
  after storage acknowledges confirmation or rejection.
  The intent store acknowledges atomic writes, including during Core shutdown.
  A failed cleanup keeps the pending record blocked until a later refresh can
  clear it durably. Reload drains active Export Limit transactions before
  another runtime opens the same intent file.
  Overlapping runtimes share a per-entry lock and retry failed rejection cleanup.
  Definitive rejection statuses and login redirects are handled from response
  headers, so a stalled body cannot hide the rejection.
  The feedback sensor and installer snapshot expose the same opaque
  `gateway_identity`. Automatic controllers can pass it as `expected_gateway`
  to the set and disable services. Every read of installer settings checks
  the active gateway inventory, including polls, installer preparation and
  single-row responses. The runtime exposes `verifies_export_limit_gateway`.
  Its sensor reports `gateway_identity_verified` when settings match the
  active gateway. Other responses leave the last successful readback and
  pending intent unchanged. Identity-bound writes recheck active inventory
  after form retrieval and intent persistence. The provider's write targets the
  site, so a gateway replacement after the final client check can still race
  the write.
  Planner's operator Resume can call `async_retire_replaced_intent` on the
  loaded runtime. Under the same lock, Enphase re-reads settings and inventory,
  checks the expected replacement and the original intent's gateway when
  supplied, and clears only an expired intent belonging to a different gateway.
  A verified serial change can also establish replacement when the numeric
  device ID is reused and the reservation contains the previous serial digest.
  It publishes the outcome as unconfirmed and issues no write. The identity-bound
  set and disable services report `export_limit_pending`, `export_limit_mismatch`
  and `export_limit_changed` only before sending a write.

- `battery_runtime.py` handles BatteryConfig controls, profile state, schedules, pending writes, and battery diagnostics payloads.
  While the read endpoints remain healthy, the locked AI Battery Reserve
  control can retain its last published range across refresh boundaries.
  Profile, Settings and Site Settings each allow one extra profile polling
  interval plus ten seconds for display, measured from the original read.
  Every write still requires fresh data from all three sources.
  Battery Available Energy and Power expose the local battery summary receipt
  time in `sampled_at_utc`. Battery Last Reported tracks the provider timestamp.
  When the observed configured and live modes disagree, the next ordinary poll
  can recheck Profile, Settings and battery status once each reading is at least
  60 seconds old. Endpoint cooldowns still apply. Polling issues no writes.
  Each accepted profile or reserve write invalidates profile, settings, and live
  status reads already in flight. Their responses cannot confirm the new request
  or overwrite newer readback, including after pending intent has cleared. Reads
  started after acceptance retain the normal configured/live profile precedence;
  this does not resolve disagreement between Enphase's backend data sources.
  `battery_profile_mismatch.py` retains actual profile/status observations apart
  from locally confirmed intent. Repeated recent disagreement for ten minutes
  creates an entry-scoped Repair. Pending writes, unknown/conflicting modes,
  stale sources, accepted writes and runtime retirement invalidate the recovery
  context. Checks refresh both sources before deciding whether disagreement
  has resolved; explicit retry freezes the displayed profile, reserve and subtype,
  rechecks sources and alerts, and validates the
  context again after permission I/O and acquiring the profile write lock.
  Every storage record must supply a mode for recovery, and retries cannot
  overlap pending Storm Alert commands. Opt-in rejects an in-flight profile write.
  The monitor adds no polling or automatic writes. Guided recovery pauses
  while BatteryConfig reports a system task. Existing issues retain their
  dismissal until fresh evidence resolves the disagreement.
  An active Storm Alert resets the ten-minute observation window and clears a
  visible mismatch Repair because Storm Guard can temporarily override the
  profile. A previously dismissed Repair retains its dismissal.
  A separate, informational Storm Guard Repair uses the existing polls. It
  requires 30 minutes of fresh reads showing a current opted-out advisory
  with no active alerts, a busy Full Backup profile with empty request records,
  and Self-Consumption on all reported batteries. All three reads and each
  battery's last report must be at most ten minutes old. Empty alerts, expired
  advisories, missing timestamps, unavailable sources and queued work break the
  observation window. A reload restarts the dwell. A previously raised warning
  clears after fresh responses agree on the profile and BatteryConfig explicitly
  reports that the system task has ended. Replayed or conflicting telemetry for
  a known battery cannot confirm recovery.
  **Check again** in Repairs reads the profile and live battery status once
  outside their cache TTLs. It shares endpoint ordering with normal polling and
  respects active cooldowns. Authentication recovery stays with normal polling.
  Inconclusive or failed checks keep the warning,
  including when a Battery Settings read is still in flight. The check applies
  a reported idle task state and refreshes the Profile write context together
  after the paired reads agree and the Profile response is still current.
  A System Profile mode change on an MQTT-capable site opens the BatteryConfig
  response stream briefly before submitting the ordinary Profile write. The
  ticket read respects auth and cooldown guards, and a failed subscription
  setup backs off. A matching message from after dispatch can trigger one
  guarded Profile read after the first post-write Profile response still reports
  the previous mode. A matching Profile read confirms the request even if the
  stream is unavailable or cached live status still shows the old mode. Fresh
  live status can still confirm an unambiguous mode when it covers a fleet
  verified by consistent site counts. Device report timestamps identify older
  reports that cannot confirm the request or replace its result.
  For ordinary changes to Self-Consumption or Full Backup, `gateway_profile.py`
  observes one verified gateway during the same setup window. It shares an
  active Live Power or scheduled site session, or starts a bounded capture
  that yields to normal sampling and Live Power. The last
  pre-dispatch mode must differ from the target. A post-write Profile read
  must report the matching `requestedConfigMqtt.profile`. Pending flags,
  site status and reserve must agree when supplied. Three consecutive target
  frames after that read can settle the request. Receipt timestamps are local.
  They must increase, with no gap over five seconds. They cannot distinguish
  repeated deliveries of an identical payload. The verified gateway at
  confirmation must match the one at setup. A retry ends observation.
  The displayed mode bridges older readings until fresh battery evidence,
  a changed configuration or the end of the confirmation window.
  BatteryConfig and battery telemetry keep their own values and the backend
  pending flag remains intact.
  The shared Savings and AI gateway code cannot confirm either target.
  System Profile, Battery Reserve and Savings settings use the confirmed
  configured mode while live status repeats the previous mode or is ambiguous.
  When a status poll omits the live mode, the System Profile sensor uses a
  retained live mode first, then the confirmed configuration. Neither fallback
  confirms a pending write.
  A later Profile read can update the confirmed configuration. AI-managed
  controls retain their live context.
- `evse_runtime.py` handles charger commands, fast polling, streaming, charge-mode cache, auth settings, and EVSE control side effects.
  The first normal refresh after five minutes requests the default charge level
  when the config key has previously been returned and `phase_switch_config`
  on supported three-phase chargers. Due keys share one config request per
  charger. Missing default config keys retain their hourly negative cache.
  A default level's polling deadline does not shorten its one-hour cache
  validity, so a failed refresh does not immediately discard the last value.
  The last applied phase reading remains usable for up to one hour between
  polls or during transport failures. Missing and unsettled responses clear
  the reading immediately and start another five-minute interval. Pending local
  commands bypass the cache for their own key while respecting charger backoff.
  [Charge Mode publication](charging-modes.md) separates command intent,
  preference and operation per serial. The coordinator builds `charge_mode_pref`
  from scheduler enrichment (including reusable cache), then Green schedule
  type, fresh cache and finally a recent single-device battery profile.
  A Smart window alone cannot synthesize Smart. Explicit status preferences
  can feed the control readback directly even when the snapshot preference
  is absent. The sensor publishes the snapshot attributes independently of
  its readback-first state. The selector also checks solar choice evidence
  and can have an unknown selection for an inferred mode.
  Status owns `charge_mode` and the first window summary. Normal Summary enrichment
  can supply current limits. The outage fallback supplies read-only observations.
  Neither confirms a strategy.
  Neither a different operating value nor a window transition is a command.
  Scheduler preference reads retain each charger's visible Smart/Green choices
  separately from its enabled mode. Charge Mode selects use those choices during
  Manual/Scheduled intervals, preserving the distinct scheduler write values.
  The EVSE runtime owns each charger's Smart Charging goal observation.
  The client fills it from the existing preference response. Each successful
  preference GET replaces both fields, including omissions. Failed reads leave
  the previous observation usable for the rest of the five-minute preference
  lifetime. Status and writes cannot renew it. Serial pruning and unload detach
  the observation even when a GET is in flight. The Charge Mode sensor and
  redacted device diagnostics read the same immutable pair from the published
  charger snapshot. Acquisition times stay out of equality. Refresh timing and
  mode confirmation do not depend on goals.
  An explicit mode field in status can substitute for a preference read. Schedule
  window status and type alone leave the normal scheduler refresh eligible.
  Missing/malformed solar metadata retains prior choices. A newer explicit
  charger solar preference invalidates contradictory cached visible choices and
  takes precedence over the weaker single-charger battery-profile fallback.
  Synthesized preferences keep their source tags; only genuine charger evidence
  can invalidate advertised choices. Numeric effective solar status does not
  establish whether the scheduler uses Smart or Green. Profile/cache hints seed
  unknown context but cannot replace an already learned charger choice.
  Profile-only seeds retain their weaker provenance so newer profile hints can
  update them. Reused stale status cannot invalidate newer scheduler choices;
  malformed entries in an otherwise valid response retain their prior choices.
  Scheduler choices retain their acquisition time: an older normalized snapshot
  published during command confirmation cannot invalidate a newer response.
  Coordinator equality compares the effective choices with the same authority
  rule used by Charge Mode, so newer evidence can publish a choice change.
  Choice values participate in semantic snapshot equality, so a scheduler-only
  visibility change updates the registered select even if its mode is unchanged.
  If choice metadata is unavailable, the select retains the solar mode observed
  for that charger during its lifetime; a site-wide battery profile alone cannot
  establish another charger's Smart support.
  Charge Mode selections retain the confirmed cache and publish requested intent
  independently. Pending requests bypass lookup caches, including when status
  embeds a mode. Only matching fresh scheduler feedback confirms a change;
  scheduler backoff still applies. Failed or cancelled submissions do not replace
  confirmed device values. Internal Start/Stop mode enforcement uses the same
  guarded confirmation path and cannot overwrite another pending mode request.
  The next write can use a newer explicit preference from charger status
  after a scheduler read. The effective charging mode and schedule activity
  do not replace that preference. Charger preferences use the device's sample
  time when available, so a repeated sample cannot undo a new confirmation.
  Conflicting status without newer evidence is verified through the scheduler
  after its existing lookup cache expires. Automatic resume bypasses the cache
  and requires a fresh Manual Charging readback before dispatch. A newer
  charger-status response invalidates an automatic start that is still pending.
  The System Profile and Charge Mode selects normally display the requested option while
  their own control updates are pending. Their read-only sensors continue to
  show confirmed values. A failed, cancelled, or unconfirmed update returns
  the select to the confirmed value.
- Writable Enphase switches display their own pending boolean request. Shared
  Storm Guard EV charging and site battery-to-EV settings use site ownership
  across chargers. Legacy Green Charging settings remain per charger. The
  switch display never supplies readback evidence for telemetry or companion
  settings. Failed, cancelled and timed-out requests release the display
  override. Local schedule drafts, Live Power and AI-managed values bypass it.
- Outside AI Optimisation, Charge from Grid queues Off behind an in-flight
  On write and lets it replace an On awaiting confirmation. Other pending
  battery settings still block writes. The dispatch callback distinguishes a
  lost response from a preflight failure. Settings reads must recover before
  a new write.
  If On times out, the switch shows Unknown because the previous Off reading
  may be stale. It also stays Unknown while a replacement Off awaits confirmation.
  Readback confirms the setting, independently of measured battery power.
- `control_updates.py` tracks command progress separately from entity state and
  availability. `control_values.py` defines readback contracts. Runtime command
  decorators cover entity actions and services at the same boundary; related
  battery profile, settings, storm, and schedule payloads share conflict groups.
  Inherited command context is restricted to the executing task so concurrent
  calls cannot bypass these guards. Runtime retirement clears progress and its
  timers before awaited cleanup; inactive-runtime calls preserve the underlying
  command's lifecycle behavior without starting new tracking.
  Fresh reads capture request identities before
  I/O so an older read cannot confirm a newer request. Charging acknowledgements
  invalidate earlier reads, including reads collected while a command waits for
  its lock. Accepted battery settings writes also invalidate earlier observations
  so an old schedule acknowledgement cannot confirm a new family toggle.
  Battery feedback includes only fields returned by that endpoint;
  telemetry cannot confirm reserve/subtype values and settings cannot confirm
  schedule limits. Schedule CRUD confirmation requires explicit family inventory
  and gateway acknowledgement; enable intent uses fresh family settings because
  entry enable flags can differ from the active family control. Grid eligibility
  checks do not confirm relay state. Batch schedule deletion services guard the
  complete delete-and-commit operation and require acknowledgement from every
  affected family. Schedule update services also track the family settings
  commit, so commit failures report Failed and release the conflict guard while
  edits to inactive entries preserve the selected family's settings.
  Companion values remain protected after the
  primary control confirms, until their own fresh fields arrive.
  Explicit empty schedule inventories can acknowledge disabled families. Grid
  Profile confirmation requires a profile ID returned for the requested gateway;
  missing fields and other gateways cannot confirm cached profile state.
  Schedule comparison normalizes equivalent time, weekday, ID, and scalar
  representations without inventing missing readback fields. Follow-up profile
  edits use the confirmed profile and companion values shown by the controls.
  Battery reserve writes equal to the confirmed cloud value are no-ops
  when no local reading exists or the controller configuration also agrees.
  On configured AI Optimisation, an explicit boolean reserve capability can
  permit reserve edits while Profile reports that restricted discharge is locked.
  That exception requires recent Site Settings, Profile, Settings, and explicit
  idle-task evidence. It sends only the reserve on the existing Battery Settings
  endpoint. Dispatch checks the configured mode, subtype, lock, task state,
  access, and bounds again after authentication, including compatibility attempts.
  Confirmation of the locked AI Optimisation edit requires the same Profile
  response to identify the configured profile and subtype and report the
  requested reserve.
  The polling path requires the requested reserve in a Profile response started
  after the write. The profile and subtype sent in the accepted request
  take precedence over the configuration observed at dispatch. If a Savings
  subtype is unknown, a matching Profile response must supply it. Eligible
  Settings subtype feedback can retire an expired Profile subtype observation.
  Confirmation uses the current Profile limits, then known valid limits from
  the same Profile, then eligible Settings limits for that profile or the site.
  Settings supplies the limits for new writes. The locked AI Optimisation
  exception also applies the configured Profile limits when available.
  Missing, invalid, or unrelated values keep the last numeric reading visible
  and leave the ten-minute Repair eligible to open.
  For an MQTT-capable site with an unlocked reserve, the runtime opens Enphase's
  BatteryConfig response stream and submits a lean Profile PUT. A response must
  match the subscription topic, configured profile, requested reserve, and write
  time. A success response resolves the request status while the displayed
  reserve continues to follow polling. A matching MQTT failure opens the recovery
  Repair immediately and keeps the request available for an explicit check or cancel.
  The Repair remains until an exact Profile read confirms the reserve or the
  request is canceled. The reserve number reports “Enphase reported success”
  after a matching acknowledgement. A submitted write releases the battery
  write locks while awaiting feedback. The existing readback lifecycle takes
  over if the stream drops or the shorter of its advertised duration and the
  local ten-minute recovery window expires. A fresh, matching Profile read
  already received during that interval can complete the fallback before a
  Repair opens. Losing the HTTP response does not trigger a second PUT.
  Locked AI Optimisation reserve edits and sites without MQTT keep using the
  guarded Battery Settings write and its existing readback lifecycle.
  Repeating a different pending reserve target reaches the runtime conflict
  guard; after the tracker timeout, retries retain normal write safeguards.
  The reserve number identifies its source as `battery_config` or
  `local_gateway` (see [local battery reserve](#local-battery-reserve)) and exposes
  `pending`, `backend_pending`, `requested_reserve_percentage`, and
  `control_update_status`. The owning profile transaction also supplies status
  when it holds the reserve as a related control. Backend pending state remains
  visible when there is no local transaction, including after a fresh setup.
  Local confirmation preserves the last backend pending flag until a later read
  replaces it; matching configured readback does not erase cloud pending state.
  These values describe cloud configuration and command progress; neither a
  successful fetch nor an idle tracker verifies the gateway's enforced reserve.
  Charger configuration must return the requested setting's value; malformed
  payloads and unrelated keys cannot confirm a cached setting. Alert opt-out
  confirmation requires explicit fresh alert state. Opt-in additionally confirms
  the targeted advisory IDs, skipping expired or unknown-expiry advisories, and
  shares a conflict group with opt-out. Each advisory's expiry is checked again
  before submission; advisories that expire during the batch are removed from
  its confirmation targets.
  Endpoint success counters and EVSE cache generations
  distinguish successful reads from cached responses,
  failures, and write echoes. Diagnostic Update Status sensors report Pending,
  Unconfirmed, Failed, or Idle
  per owning device, with requested and confirmed values in their `updates`
  attributes. Pending includes submission and its fast confirmation window.
  For commands tracked by `ControlUpdates`, a failure expires ten minutes
  after the command fails. The request returns to Idle and retains its
  requested and confirmed values. Expiry never retries or confirms a command.
  Gateway Update Status also stops showing Export Limit rejections after
  ten minutes. The provider result and retry deadline remain unchanged.
  Other requests, including unconfirmed changes, keep their own status.
  An unconfirmed Grid Profile update still needs exact readback before another
  write. Gateway controls include System Profile, Storm Guard, tariffs,
  Grid Mode, installer Grid Profile, and Export Limit; battery
  reserve/settings/schedules belong to the battery system. The inventory model
  groups system controllers with gateways, so they share that device’s sensor.
  Each charger reports its own controls and two shared settings where supported,
  Storm Guard EV charging and the site battery-to-EV preference. Setup removes the
  retired central Control Update Status entity and prunes charger diagnostics
  with the other charger entities. Charger diagnostics retain local progress
  through telemetry refresh failures after a successful read. Tariff progress
  follows the tariff number entities onto the cloud device while selected
  gateway metadata is absent; discovery moves it back to the gateway and removes
  the cloud-only diagnostic.
  For controls that use the generic timeout, extra polling ends after ten minutes
  and a new explicit request can retire older unresolved progress in its conflict
  group. Export Limit contributes its durable pending and repair status. Installer
  Grid Profile retains its accepted intent and blocks another apply until matching
  cloud readback. Writes are never replayed automatically. Local draft entities
  retain immediate draft state.
  Start, Stop, and automatic resume share a per-charger command lock. Explicit
  intent is recorded before waiting, so a newer Stop follows an already-issued
  Start and obsolete retries or state updates cannot override it. A newer command
  cancels any queued amp-change restart; the restart verifies ownership before
  its delayed Start and bypasses stale charging telemetry after its own Stop.
- `cloud_metadata.py` reads optional bootstrap and site-summary metadata during warmup and normal follow-up refreshes. It retains only timezone, site country/currency, and complete boolean access flags in `InventoryState`, so metadata changes participate in snapshot equality. Reads cannot trigger reauthentication, retry after 15 minutes on incomplete responses, and refresh after six hours on success. Account identities are compared only to determine ownership and are not retained.
- Scheduled MQTT relay samples can satisfy routine Grid Mode reads. After a
  dedicated read fails, the coordinator retries it when the endpoint cooldown
  expires. Only a successful dedicated read clears that failure.
- `inventory_runtime.py` handles topology, type buckets, HEMS inventory, and system-dashboard payloads.
  Routine site-only and charger polls launch one entry-owned inverter task
  because a catalogue refresh can discover diagnostics during the poll. It keeps
  power and diagnostics under the same lock and rate limit. Intervening polls
  coalesce into a new read only if it is still due after the batch. Listeners receive
  the completed snapshot with the latest charger data. Discovery and forced
  refreshes still wait for the inverter update. For routine polls, `inverters_s`
  measures task scheduling only. The background task logs its own elapsed time.
  Its inverter refresh uses `array_capacity.py` for optional six-hour nameplate
  metadata reads. Only normalized per-array capacities enter `InventoryState`;
  Settings HTML and credentials are never retained by this helper.
- `heatpump_runtime.py` handles HEMS heat-pump runtime state, daily consumption, and diagnostics snapshots.
- `current_power_runtime.py`, `evse_feature_flags_runtime.py`, and `auth_refresh_runtime.py` handle smaller endpoint families.
- `system_events.py` independently manages active System Dashboard events and the
  bounded, on-demand homeowner event-history cache used by the Cloud calendar.
  Only the active System Events sensor retains a confirmed OK during transport
  failures, HTTP 408, HTTP 429 or server errors. It reports Unknown on the first update
  at least 20 minutes after the last successful read. Routine polling waits
  900–990 seconds, leaving 210–300 seconds for retries before accounting for
  scheduling and request delays. Failures never extend
  this window or clear confirmed problems. The first disconnect or transport timeout
  allows a retry after 30 seconds, subject to polling and provider limits.
  HTTP 408 affects this sensor and its retries only. It does not count toward
  the shared outage threshold. An event needs an ID or a complete fallback
  key to resolve an earlier problem. For skipped rows, short responses or
  capped pagination, retain up to 2,000 previously
  confirmed problems missing from that source until resolution or a complete
  list. If more problems were omitted, keep Problem until that source returns
  a complete list. Missing severity alone cannot downgrade a known critical event.
  Only freshly observed alarms refresh Repair timestamps.
  The attributes `using_cached_data` and `last_success_utc` show freshness.
- `vpp_runtime.py` owns the opt-in VPP/ELRP enrollment state, singular enrolled
  program lookup, normalized event cache, one-hour stale-data policy, and
  identifier-free diagnostics. Enrollment is refreshed every six hours and may
  reuse a confirmed program for seven days; event data is refreshed every five
  minutes. Its immutable snapshot participates in aggregate snapshot equality so
  VPP-only changes notify entity listeners.
  VPP enrollment and event authorization failures, including repeated HTTP 401s,
  never trigger stored-credential login and enter only that endpoint family's
  cooldown. They preserve bounded cached data and do not independently trigger
  config-entry reauthentication; core authentication failures still can.
  VPP alone prefers a live Enlighten manager token when its decoded account
  identity matches the consistent stored credential context. The shared HA jar
  is never treated as account-specific: mismatched, unknown or conflicting
  identities cannot authorize adoption of a jar token. Known-expired JWTs are
  skipped before the stored-manager/access fallback; opaque or unknown-expiry
  stored tokens remain compatible. Requests still use raw Authorization without
  cookies or a Bearer prefix. VPP selection is independent of scheduler, control
  and HEMS reads and neither updates persisted credentials nor logs tokens.
  After an explicit credential change, a different manager token already present
  in the jar cannot override the updated credentials. A later eligible jar token
  can be adopted without another credential update or changing the shared jar.
  `vpp_session.py` additionally permits one session-only `/users/self/token`
  request when an enabled poll is eligible and no usable VPP token remains.
  It seeds a private jar solely from the entry cookie snapshot, never the shared
  HA jar, and follows no redirects. All available stored account claims must
  agree; a returned token must match that account and have a future JWT expiry.
  Decoded identity is only a consistency guard, not signature verification.
  Missing or ambiguous identity/session state fails closed. Token and post-mint
  cookies are persisted together through the internal entry-update path without
  clearing core/HEMS auth blocks. Credential replacement during I/O discards the
  returned credentials. An entry-owned lock and persisted fifteen-minute cooldown
  bound attempts across concurrent polls and reloads; longer Retry-After values apply.
  Retry-After is persisted when headers arrive, including on redirects and auth
  failures, and survives credential replacement or a failed/cancelled body read.
  This extends only the current entry's cooldown without restoring stale auth
  state, shortening a newer deadline, or updating a removed/replaced entry.
  Retired runtimes cannot start renewal or adopt late credentials/suspension
  state, even before an in-flight refresh finishes cancelling. A received
  Retry-After can still extend the registered entry's cooldown across reloads;
  checking HA's current entry registry prevents late writes after removal.
  A missing token or an expired same-account token permits one more session
  request on the next eligible read after the cooldown. The
  `retry_pending` diagnostic reflects that allowance, without scheduling a poll.
  The allowance is consumed before I/O. An unsuccessful second attempt,
  invalid sessions, login walls and identity rejection suspend renewal until
  credential replacement. Older rejections with no recorded cause remain
  suspended and show `legacy_unspecified` in `token_rejection`.
  Failed renewal skips unauthenticated Grid
  Services calls. Grid Services 401s never initiate renewal, password login or MFA.
  This targets the expired-credential stuck state and cannot resolve every VPP
  authorization failure. On a Grid Services HTTP 401, each read can additionally
  retry once using a distinct existing token with a future JWT expiry and an
  unambiguous account identity matching the rejected token and all stored tokens.
  Opaque/unknown-expiry alternatives, conflicting identity claims and retained
  shared-jar tokens cannot authorize this retry. A Retry-After header suppresses
  the retry, even if malformed; a valid delay survives optional-family conversion.
  The retry does not mint tokens, log in, modify credentials or change global
  authentication policy. Non-401 failures and a second rejection are not retried.
  Sanitized HTTP failures retain their status and Retry-After delay. Program
  changes invalidate event data from the previous program while respecting active
  event-family cooldowns. Nonempty event lists with no valid rows are failures;
  valid empty lists clear the event cache.
  `vpp_entity.py` schedules event boundaries and cache expiry for the calendar and
  next-event sensors independently of polling. Timers recheck freshness after
  unchanged successful responses and are cancelled when entities are removed.

These managers should own cache lifetimes, stale data decisions, and endpoint-specific parsing for their family. The coordinator should expose their normalized state through properties and helper methods.

New manager state is published through immutable snapshots rather than projected
private coordinator fields. The aggregate integration snapshot determines update
equality while preserving the historical dictionary-shaped `coordinator.data`
interface. Charger acquisition timestamps do not define equality. Auth, EVSE
controls, endpoint health, battery, heat-pump, inventory, site energy, tariffs,
and system events do participate,
so device-family-only changes still publish. `feature_snapshot.py` freezes these
legacy family states, detaches nested dataclass content, compares values, and reuses unchanged immutable
mappings. Cache deadlines and diagnostic-only payloads are excluded; schedule
inventory remains included because editor entities read it.

Stored-credential login counters publish auth snapshots and notify entities without
marking cloud telemetry successful or resetting the coordinator's polling schedule.

Summary availability, stale-cache use, cache presence and each charger's parsed
gateway-connectivity observation also participate in publication equality. This
publishes source failures, ambiguous duplicate rows and recoveries even when
normalized charger values are identical. A new summary receipt also publishes
its timestamp. Cache hits preserve that timestamp, and retry counts and error
text are excluded from equality.

Auth and EVSE state live with their runtimes. Battery, heat-pump, and inventory
runtimes receive their state explicitly; compatibility coordinator projections
remain for existing consumers. Migrate those consumers incrementally instead of
introducing additional dynamic fields. See [ADR 0001](adr/0001-runtime-state-ownership.md) for dependency,
ownership, and incremental migration rules.

## Inventory And Entity Gating

`inventory_runtime.py` builds type buckets from cloud inventory. `inventory_view.py` is the read-facing layer used by entity platforms to decide whether a type should exist or be available. `device_types.py` normalizes Enphase product labels into canonical type keys.

Entity platforms under `sensor.py`, `binary_sensor.py`, `button.py`, `number.py`, `select.py`, `switch.py`, `time.py`, `calendar.py`, and `update.py` create Home Assistant entities from coordinator state. `sensor.py` remains the sensor platform and discovery entry point; cohesive battery and heat-pump entity models live in `sensor_battery.py` and `sensor_heatpump.py`, with gateway, inverter, site-energy, and tariff models in `sensor_gateway.py`, `sensor_inverter.py`, `sensor_site_energy.py`, and `sensor_tariff.py`. Shared presentation and normalization boundaries live in `sensor_base.py`, `sensor_common.py`, and `sensor_snapshot_helpers.py`. New device families should follow that split instead of adding payload interpretation to the platform entry point. Platform setup usually follows this pattern:

1. Add site-level entities that are supported by selected inventory types and permissions.
2. Add charger or device entities for discovered serials/type members.
3. Wait for authoritative inventory for that device family before pruning managed entity registry entries.
4. Use optimistic coordinator caches only when Enphase writes are known to settle asynchronously.

IQ Energy Router pruning requires an explicit gateway roster from HEMS or the legacy
Dashboard inventory. Authentication backoff and incomplete router records preserve
existing registry entries.

Per-charger Storm Guard switches track discovery independently from charging
switches, so delayed battery capabilities or write access can create them on a
later coordinator update. Existing registry entries are retained while write access
is unknown; availability still requires confirmed access.

### Availability and source timestamps

`availability.py` calculates the earliest deadline from the contributing
observations. The deadline is exclusive. At the deadline the entity becomes
unavailable. The entity timer rechecks the source before publication so a
newer unchanged sample supersedes a pending expiry. An outage must never
synthesize a zero, a disconnected state or a successful command.

Battery status combines the successful endpoint receipt with the device
report time. Per-device entities check their own member. Combined settings
and telemetry have separate clocks. Live frames can still supply overall
charge independently. Health, cycle count and report timestamps are retained
as diagnostic observations. The Last Reported diagnostic publishes report
freshness separately from availability. For batteries its deadline uses the
oldest known included report even though the displayed timestamp is the newest.
Gateway and microinverter diagnostics likewise keep the newest timestamp visible
while checking older connected or reporting members for stale data. A pump's
Online status uses the pump's own reports and the 15-minute HEMS inventory
window, independently of SG Ready gateways. Explicit battery faults use the
status response time so stale charge readings cannot hide a current fault.

Settings and schedule reads expire independently after 30 minutes. The
coordinator schedules publication for controls and the heat pump SG Ready
binary sensor, which shares the runtime sensor's 90-second window.
Charger reads and writes reuse the accepted per-serial status deadline in
normal operation and on cached reload. Stop and independent Summary readings
keep their existing recovery paths. Refresh actions, local editors and
read-only AI-managed displays retain their individual permission checks.
Backup history has two fifteen-minute checks. Its local cache starts at request
dispatch and the endpoint policy starts at successful receipt. Both must
elapse before a normal refresh. Firmware
catalogue and charger details become eligible after twelve hours and one hour
respectively. A poll just before cache expiry can leave a full slow interval
before the next opportunity. Backup history runs in the refresh plan. Firmware
reads run on listener notifications, which Home Assistant can skip when a
charger poll returns unchanged data. A skipped notification does not count as
a firmware check. If notifications stop, the display still expires without
triggering an extra request.
Each display allows one slow interval plus 30 seconds for the refresh to
finish. For backup history the allowance starts fifteen minutes after successful
receipt. For firmware it starts at cache expiry. Each site retains the allowance
for that observation until the next successful read. Neither cache hits nor
changes to polling options renew expired data.
Request eligibility, retry delays and device measurement deadlines stay unchanged.
An explicit failure ends the allowance immediately.

After expiry or failure, backup queries ending by the last verified read can
still use the saved events. Later queries can return partial history when
a matched local interval intersects the requested range. An uncovered range
still fails rather than returning a misleading empty result.
A rejected response preserves the complete history
and records the validation reason in the endpoint's last error without storing
the rejected payload. System history needs a complete scan to confirm an empty
range. For chargers the version source is firmware details, while the catalogue
supplies release notes. Weather,
tariff periods, event history, confirmed alarms and VPP enrollment retain
their independent source policies.

Instantaneous site telemetry has bounded freshness: after a core outage, the
last successful sample has a 30-minute grace period. Battery telemetry and grid mode have separate 30-minute windows. A live
gateway operating profile cannot refresh import and export permissions.
Daily heat-pump totals and their breakdown expire independently after 15
minutes or at midnight in the source time zone, whichever comes first. Entity-owned timers
publish expiry without waiting for another coordinator callback and are cancelled
on recovery/removal. Current-power and VPP managers retain their separate
source-specific policies. Cumulative energy totals retain their baselines internally while
cloud readings expire after 30 minutes. Fresh local increments can maintain availability for supported site totals. Restoration retains the original clock.
A rejected decrease cannot extend a counter's deadline. The inverter inventory
persists the accepted counter with its verification time so a restart preserves
the floor for both individual sensors and arrays. Daily heat-pump totals expose a source-day `last_reset` so recorder
handles midnight and within-day corrections correctly.

Site lifetime energy sensors preserve their last accepted total as the restore
baseline. The manager guards decreases during polling; the entity also holds
lower cloud corrections against that baseline after a restart. Solar
production, consumption, import, export, charge and discharge can continue
below that baseline when additive daily channels cover the report date in Home
Assistant local time. The sensor saves a raw reset reference, the current
day's credited energy and the published total in Wh. The normal lifetime guard
still accepts higher totals. If the daily report is missing, pending or
repeated, the sensor reserves any increase already published against the next
comparable reading. On an advancing report it takes the larger of the guarded
total and the previous published total plus plausible new daily energy.

Only increases present in both the lifetime and daily counters qualify for the
adjustment. A daily increase in the same report as a lifetime decrease could
be a transfer between days. That report establishes a new comparison point.
The adjustment never backfills that ambiguous interval. At midnight it
considers the previous day's final reading before crediting the new day. A
shortfall against yesterday's observed peak could have moved into today, so it
reserves that shortfall for one day. The shortfall estimate expires at the
next midnight. Same-day readings consume a reservation only as the daily
counter catches up. When a reservation crosses midnight, the remaining amount
is reserved against today. Revisions to yesterday cannot consume it. When
yesterday is missing, the sensor keeps its previous peak until a comparable
reading arrives. After a gap of multiple days it seeds a new comparison.
Suspected resets cannot replace the saved baseline.

The adjustment stays on the entity so power calculations retain their original
inputs. Once daily accounting is active, the entity processes reports after
restore and on coordinator updates. Reading the value leaves credit unchanged. A change of source fields or start date seeds a new comparison.
For a restored total without a daily checkpoint, the sensor checks Recorder
once on its executor. The query starts five minutes before local midnight,
includes the starting state and attribute-only changes, and continues through
restore. The closing state and all later records must match the restored kWh
total and reset marker. Only the first complete report for that local day
can use this evidence, and only while the published total still matches.
It seeds today's counter without reserving the historical deficit. Otherwise
the sensor reserves the deficit against the first day's energy. Existing
checkpoints, including midnight redistribution and pending credit, take
precedence. No Recorder data is rewritten.

Diagnostics combine the current unguarded source total with the entity's
saved credit on demand. The manager keeps both the source reference and the
reader outside publication snapshots. Missing or rejected daily samples
leave the remaining credit unknown, even when a source gap is available.

Missing or nonfinite flow data retains the latest accepted finite value, and
nonfinite restore data cannot establish a baseline. A new confirmed reset
marker or a drop satisfying the manager's lifetime-reset thresholds starts a
new baseline, including resets while Home Assistant was offline. Reset
detection during polling uses the manager's last accepted total. After restart
the entity compares against the last raw daily report. When a higher lifetime
total was accepted without a comparable daily report, it reconstructs that
reference from the rounded display value plus the export migration offset.
These references can differ after a sequence of large corrections. Neither
uses the daily adjustment as a reset reference. Reset handling is independent
of migration-offset clearing and entity attribute reads. Invalid flow metadata
cannot clear migration offsets and lose that baseline across another restart.
Repeated equal totals remain valid `total_increasing` states.

Directional battery energy uses the four reported lifetime Wh arrays as one
set. Positive directional readings require corroborating charge or discharge
in the same bucket. The integration saves the covered range, closed-bucket
sums, raw totals, and any held published totals before publishing the group.
Advancing, consistent Enphase reports can revise previously counted energy.
Each direction holds its published total until the corrected raw totals catch
up. Recorder counts energy above the last published charge or discharge pair
total, using Enphase's directional sums at whole-Wh precision. Reattributing
energy within a pair adds no new energy. When a closed day is missing or fails reconciliation, energy switches
to daily tracking. It adds today's verified counters to the saved closed
baseline, or starts with today on first use. At rollover it uses the final
reading for the previous day when available and otherwise carries forward
the last accepted totals. The checkpoint retains this mode across restarts
so historical repairs cannot create a spike. Incomplete current readings
do not advance any of the four totals. The entities hold the last verified kWh
values with `using_stale` and retain `last_verified_utc` when known. On startup
the validated site checkpoint can supply totals even if Home Assistant has
no restored value. A first-use marker distinguishes new energy sensors from existing
sensors with a missing baseline. Both show Unavailable until verified.
Power can show Unknown while waiting for a second valid sample. The first verified
report replaces this marker before publishing totals.
After an upgrade from a checkpoint that lacks bucket coverage, a report that
omits old days and changes their recorded totals requires a complete report
before the integration can verify the change.
The site-scoped baseline survives removal and re-addition because Recorder
also retains its statistics.
The Device Features option controls whether the platform adds the sensors.
Home Assistant retains the registry entries and their original enablement settings.

Directional battery power shares the lifetime read and validates it against an
in-memory source history. The calculator checks all four source-precision
partial-day counters against the direct charge and discharge deltas for the
same report window. When one direction decreases and its partner rises,
the calculator removes the transfer if the pair's net change matches the
direct meter delta to floating-point precision. Neither direct meter may
decrease and at least one must advance. The rolling average accumulates
verified increments so a transfer cannot inflate a later estimate.
After a verified reading, a flat direct meter also permits a downward
adjustment or exact transfer of up to 1 Wh per report in its pair. The
calculator removes these adjustments from the interval deltas, including
across short reports. This preserves genuine increments on either meter
and leaves raw restart checkpoints unchanged. Both meters may stay flat
when the adjusted deltas are all zero.
Other revisions restart the window. During a plausible correction the
group keeps its last verified readings until their original expiry.
The power baseline is independent of the saved cumulative energy baseline.
Missing, stale, or inconsistent current-day counters break the group's
calculation history. Unreported days before battery activity
are allowed when no prior checkpoint requires them. Power can still use verified current-day counters when
the daily arrays remain aligned. The validator retains the closed days,
including gaps, when comparing revisions. It excludes partial lifetime
sums from power plausibility checks after a daily reconciliation failure.
Corrections to closed history need confirmation at an advancing report
timestamp before power can seed again. Same-clock revisions break the window.
Each charge and discharge pair tracks its last independently reconciled,
plausible report and its timestamp. If a direction and its direct aggregate
fall below that report, the group waits for a reconciled recovery to its
pre-drop levels before reseeding. An implausible advance or an unmatched
increase keeps the original time allowance while the pair waits for a
reconciled, plausible report. This check uses the same five-minute minimum
window as the estimator. A fresh report with unusable counters can preserve
that time allowance through a reload without contributing any raw counters
or watts.
Site-local day rollover seeds a new power baseline even if the closing bucket
was revised. The group's qualification and both power readings participate in
coordinator snapshot equality. Each entity uses the group's source timestamp
for freshness. Reloads use saved raw counters and a checksum of closed history
to detect a dropout or revision. The group publishes after storage acknowledges
the raw counter checkpoint and the refresh is still current. The integration
saves the display readings after publication so an interrupted refresh cannot
replace them. The opt-in directional power
setting registers the sensors on the known IQ Battery device. Startup can
discover the IQ Battery and load the sensor platform while the background power
task reads lifetime energy. The group shows
its last fresh interval or rolling average from the checkpoint, with
`using_cached: true`, until a new
[verified short-window reading](api/directional_battery_power.md) is ready.
The original source timestamp still bounds expiry. A matching trusted raw
checkpoint can seed the next window. With no eligible reading, the group shows
**Unknown** while waiting for its first verified reading. A raw checkpoint read
or save failure makes the group unavailable. A display write failure leaves the
last saved group available for restart. The integration saves an initial
waiting checkpoint before registering the sensors.
This allows recovery after a restart or entity removal before the cloud supplies
a baseline. If storage is temporarily unavailable, new entities appear when the
integration can acknowledge the initial checkpoint. Later checkpoints protect
the verified source history.

Current Grid Power and Current Battery Power reseed their cumulative-energy
baselines when missing source channels return, including during reload or reauth.
Synthetic zero placeholders never authorize a delta from zero to a lifetime total.

Current Grid Power and Current Battery Power expire when their contributing
source samples reach a 30-minute freshness window, even if core polling remains
healthy. Battery and heat-pump family recovery is published when freshness is
restored, including when the measurement itself has not changed. This restores
availability and expiry timers without publishing every identical successful poll.

The Polling option `use_15_minute_power_average` defaults to false. Disabled
entries retain the existing Production/Grid/Battery delta and Consumption Power
calculations. When enabled, `power_average.EnergyPowerAverage` retains bounded,
accepted cumulative-energy observations for a rolling 900-second average. It
interpolates only the left edge between already observed cursors, weights actual
elapsed time, and uses the shorter available window during startup. Repeated
source clocks do not add observations; corrections are included at the next
advancing clock. Gaps over 30 minutes, changed clock provenance, resets, missing
channels and rejected/reseeded calculations clear averaging continuity. Newly
discovered contributing flows also reseed the smoothed baseline, so their entire
lifetime totals cannot be mistaken for an increment in an existing window.
Accepted reset/source-reseed observations and confirmed extreme readings seed
the next window; rejected observations do not. Reseed and confirmed-extreme
checkpoints with fully identified live flows omit the predecessor that cannot
be restored as watts, so restore validation retains the accepted baseline for
the next interval. Synthetic or unidentified flows still undergo the original
conservative restore validation. A validated saved rolling point also establishes
the live counter baseline, so the first report after restart passes the normal
per-flow reset and outlier checks before averaging. The domain helper owns
continuity and signed energy accumulation. Enabled entities advance it during
coordinator/source updates and startup, while properties only present their
stored result. This is a delayed estimate, not instantaneous telemetry or a
completed-bucket guarantee.

Enabled Consumption Power balances published Production, Grid and Battery Power
only when their calculation end times and actual window lengths match. Otherwise
it retains the last valid balance with its original expiry or uses its separately
averaged consumption-energy fallback. The expiry timer selects a still-fresh
fallback when the retained balance expires, even when a subsequent rejected
sample left the accepted fallback cached. A reseed preserves the accepted
fallback's calculation method while those watts remain eligible. An advancing
rejected interval cannot validate fallback watts loaded privately at restart.
Independently accepted
restore history remains eligible until its original deadline. Calculation and
freshness clocks remain separate. The four directional battery power estimates
also use this option. Changing the option reloads the integration.
Aggregate site power tags its private restore data with the averaging mode.
When the mode matches, restore retains the bounded averaging buffer and its
original expiry. Directional estimates build a fresh averaging window on
reload.
For aggregate site power, averaging validates its final watts independently of
the consecutive interval calculation, including consumption-energy fallback.
An extreme average requires a comparable, independently measured increment
in the next interval.
That interval starts a new rolling window, so a single suspect increment cannot
confirm itself or affect later averages. Duplicate reports preserve quarantine
and the last accepted average and its freshness. Restored buffers reject invalid clock types, overflowing numbers, and unsafe averages.
Saving the default-off value on older entries does not trigger a reload.
Untagged legacy power restore data belongs to the original calculation mode:
it remains usable with smoothing disabled and is discarded when smoothing is
enabled, including the Consumption Power restore history.

During cloud polling, Production Power uses the same lifetime-energy delta
calculation as Grid Power
and Battery Power. Its `solar_production` flow is the guarded sum of the
`production` Wh buckets from `/pv/systems/<site_id>/lifetime_energy`, already used
by Site Solar Production. It reports average watts over the source-report window,
respecting any reported minimum interval. Fresh local or MQTT readings take
precedence for display. The first valid energy observation seeds a baseline, and the next
source timestamp permits a power calculation. Same-timestamp energy corrections
are included in the next calculation rather than divided by a zero time window.
Lifetime-energy responses with regressed or excessively future-dated source
timestamps are recorded in fetch diagnostics. Their counters and reset markers
cannot replace the published flows or change the guard used by later reports.
An uninitialized placeholder is not an energy baseline: the first valid source
report may seed from an earlier clock than that placeholder's receipt or metadata.
If a newer accepted reading survives without its calculation baseline, older
live reports cannot replace it or seed a calculation behind its source timestamp.
Resets, missing channels, source changes, outliers, freshness and bounded restart
history follow the shared Grid/Battery implementation. All three use a 30-minute
source freshness limit; unchanged source timestamps, including overnight zeros,
do not extend it. This differs from the former latest-power idle exception.

In both polling modes, flat grid counters indicate pending import when
simultaneous consumption or battery charging exceeds solar generation and
battery discharge beyond meter rounding. Grid Power then shows Unknown with
`method: import_pending`. Consumption Power also suppresses zero estimates
during this wait. The next verified import increment spans the observed delay.
Consumption Power uses the resulting grid average in its power balance.
Sites with batteries need both battery counters.
Sites with a known generator keep the ordinary window because generator
output to local loads is missing from this balance.
Consecutive reports can span more than 30 minutes, but a gap of 30 minutes
between reports, a change in export or a meter reset breaks continuity.
The demand counters and their source identifiers are saved with the grid
baseline across restarts. Missing, stale, reset or replaced demand meters
cancel the extended window even on the report where import resumes.
If local generation or discharge also arrives late, this estimate can
understate a new load because the readings cannot identify which meter lagged.
For the optional 15-minute average, the integration distributes the confirmed
increment uniformly across the delay, subject to the meter’s minimum interval,
before calculating the rolling window.
Each subsequent window includes only its share of that increment, even if
the delay began more than 15 minutes ago. Published history stays unchanged.

Cloud energy corrections and batched delivery can be misaligned with the report
clock, producing short-window spikes or under-reading even when daily energy
totals agree. Sharing the calculation does not establish instantaneous accuracy.

The Production Power entity retains its identity, translation and cloud device.
Upgrade restoration discards old `get_latest_power` measurements instead of
presenting them as energy-derived averages. Accepted energy-derived history
retains its original expiry across restarts while new inputs warm up. Consumption
Power's existing balance uses the published derived production estimate.

The `current_power_runtime` still acquires `get_latest_power` for normalized
endpoint diagnostics; it is not a Production Power fallback. Its raw sample
validation and receipt metadata are independent of the derived sensor. Samples
more than 60 seconds ahead of receipt are rejected before extreme-power
confirmation; failed, malformed or rejected acquisitions cannot renew diagnostic
receipt time. Diagnostics and sanitized measurement logs expose `future_timestamp`.
Successful diagnostic reads are cached for five minutes. Overlapping reads
share an acquisition. Shutdown blocks queued requests and discards late
responses and errors before they can update samples or endpoint health.
With **Enable MQTT Readings** on, this separate diagnostic request is deferred
while a usable MQTT frame exists. Local readings alone do not defer it. Diagnostic
samples keep their endpoint cache and health checks and stay outside coordinator
snapshot equality.

The site-only MQTT reader shares a bounded connection across scheduled ticks
when the authorizer lifetime covers another interval. It consumes packets
between ticks without advancing sensor freshness. It skips decoding those
packets unless a System Profile observer is attached.
The next pending sample accepts one complete frame. Site discovery determines
the required meter groups. Production is mandatory, battery sites require all
groups, and absent channels on battery-free sites remain unset. The optional
gateway mode and generator relay use the same frame lifetime. Only the
bounded System Profile observer above uses gateway mode for confirmation.

Scheduled MQTT reads honor Retry-After and use a two-minute cooldown on a
headerless HTTP 429. A rate-limited broker handshake ends that acquisition
without a second socket. Already published readings retain their normal expiry.
Charger activation and meter requests have an independent cooldown so site
samples can continue. After two combined attempts produce no reading while the
site-only fallback succeeds, scheduled samples use the site-only route for
five minutes. The next combined attempt can resume charger readings, and a
change in gateway or active charger set clears the failure evidence.
Each scheduled sample decodes one valid reading per topic while waiting for
the remaining topics. Live Power continues decoding subsequent readings.

### EVSE charging power and observation times

Charger status supplies charging and connectivity evidence. Summary supplies
per-charger lifetime energy and, where available, a meter timestamp and reporting
interval. A configured default current, a reported session limit and measured
phase currents have different meanings. None directly measures charging power.

Polling reports the bounded mean over an accepted energy interval
(3,600,000 × change in kWh / elapsed seconds). It can lag a change in load.
A valid live charger MQTT reading, including zero, takes precedence. When it
expires, only a still-valid polling estimate can replace it. A confirmed idle
charger can report zero watts. During charging, a baseline alone or an expired
estimate leaves the power sensor unavailable. The meter baseline is retained.

During gateway Live Power, the 90-second refresh window starts when the
integration begins setting up the charger subscription. A positive charger
publication can trigger a fresh MeterValues request after 18 seconds
of silence, before the 25-second display deadline. Only subscribed chargers
already eligible for MeterValues participate. A zero reading disarms the
request. A request alone never refreshes the sample, and a further request
requires another positive publication. Scheduled one-shot reads keep their
single request. A timeout on one charger leaves other live chargers eligible.
A shorter charger lease bounds the refresh window. Closing the socket cancels
the pending work.

For a positive reporting interval up to 600 seconds, the polling estimate's
lifetime is the reporting interval plus the configured fast poll period and
15 seconds, capped at 600 seconds. The clock starts at the earlier of the
charger's Summary `lastReportedAt` and the accepted response time. If the field
is absent or null, the accepted response time is the observation time. In that
case the actual measurement time and any upstream delay are unknown. An invalid
timestamp does not qualify for this fallback. Without a usable reporting
interval the Summary cache deadline applies.

Fresh status and repeated counter values cannot renew an existing charging
power window. Status freshness is checked independently. Local expiry requires
no extra cloud read. The charging power deadline does not limit the age of a
confirmed idle device report.

### Standalone IQ EV Charger Live Power (proof of concept)

The existing Live Power switch chooses the gateway when its serial is known.
When the independent gateway inventory explicitly confirms that no gateway is
present, and a fresh authoritative EVSE status response identifies exactly one
charger, the same switch and card can instead use the EVSE controller's signed
MQTT route. A populated general device inventory is not required: standalone
sites can have an empty dashboard device inventory. Unknown or conflicting
gateway inventory and cached-only charger identities do not qualify.
Entity registration does not require the stream to be ready: incomplete
topology evidence retains a previously registered grid power sensor through
reloads and temporary status failures. Only confirmed unsupported topology
can remove it when no polled grid channel is known. A retained sensor never
authorizes a new MQTT session or substitutes for fresh EVSE status.
The Gateway inventory expires after 10 minutes, so a publication can land just
before the next poll renews it. During that renewal the switch stays available
and a running session keeps its source for at most one polling interval plus
30 seconds. A failed or inconclusive read ends this allowance immediately.
Turning the switch on meanwhile renews the inventory first. Starting a stream
always requires the unexpired inventory.
The switch's `data_source` attribute distinguishes the selected hardware path
from its existing `source` attribute (polling or live display). Multiple charger
sites, scheduled MQTT readings without a gateway and lease renewal are outside
this initial proof of concept.

The EVSE route obtains a site-scoped authorizer, requests the existing EVSE
stream lease and uses the common MQTT WebSocket connection, packet framing and
keepalive. It accepts fresh, unretained messages on the exact authorized
`v2/evse/prod/live-stream/<serial>` topic. Observed messages carry grid power
in `meter.agg` and charger import power in `power_imp.agg`, both in watts.
The latter updates the existing charger power sensor. Optional per-phase
measurements from the same message are published under `phase_measurements`
on the existing grid and charger power sensors. The grid sensor carries the
coherent site/charger phase snapshot; the charger sensor carries its own
measurements only. Each reported phase can contain signed `grid_w`,
nonnegative `charger_w`, `voltage_v` and `current_a`. Missing or invalid
fields are omitted, not converted to zero. The card switches between the
aggregate and individual phases locally; the aggregate comes from the
reported `agg` rather than a sum of available phases. Phase attributes expire
with the underlying live frames and are excluded from recorder attributes.
No new cloud requests or required entities are introduced.
Unreported channels remain unknown: no PV, home or battery power is synthesized. The same EVSE
meter is not added as a second source when a gateway is present.

The session is on demand and limited to the advertised lease and 15 minutes.
EVSE readings observed about every five seconds have a 15-second display
freshness limit. On stop, expiry or source change the display returns to
normal polling, releases the MQTT socket, and stops the cloud lease unless a
charging control operation still uses it. No local meter API, additional
integration, credential storage, or new polling schedule is introduced.
On standalone sites without a polled grid reading, the grid power sensor is
unavailable outside a Live Power session.

With the optional automatic start enabled, Live Power opens after Enphase accepts
a start or stop command from Home Assistant, or after fresh status confirms
a change made elsewhere. An accepted command is not a charging report. Its later
confirmation within 15 minutes does not reopen a session that ended or was
turned off. A successful gateway session covers pending commands for every
charger on the site. A standalone session covers only the selected charger.
A fresh idle report retires a current adjustment made while already charging,
even after a polling gap. A Start from idle still awaits confirmation.
Pending Start and Stop confirmations are tracked in order per charger. An
earlier Start cannot confirm another Start after an intervening Stop. The same
rule applies when the directions are reversed. A matching report captured
before a retry can confirm the original command. A disconnect captured
before the retry cannot cancel it.
An opposite no-op permits a retry without erasing an accepted command's
pending confirmation. A fresh unplugged, idle report ends pending confirmations
only for commands dispatched by the time of that observation, including
commands still awaiting a response. Reconnecting starts a new
session for command tracking.
If a report reaches an active session or opens one before the command
response arrives, the matching response cannot reopen Live Power. This also
applies if backoff blocked the report and a session serving that charger
started before the response arrived. Changing
the automatic start option clears pending confirmations and the previous
charging baseline. A running session keeps its deadline.
If provider backoff, an outage or a missing route blocks Live Power, accepted
commands still keep their order. A confirmed change or retry can start the
session when the block clears. After a polling gap, an idle reading alone
cannot distinguish a delayed Start from a missed Start and Stop. Keep the
queue in order until a matching report, disconnect or expiry resolves it.

The per-inverter Lifetime Energy and Power feature switches independently gate
entity creation. Switching a feature off removes its registered entities, including
previously disabled entries, without waiting for cloud inventory. Switching it on
allows discovery again. Total capacity and connectivity sensors are unaffected.

#### Local microinverter monitoring

With local gateway access enabled and one verified gateway, a separate
60-second task reads `/api/v1/production/inverters`,
`/inventory.json?deleted=1` and `/ivp/pdm/device_data` through the pinned
owner session. It checks
the gateway identity and active serial set around each request. Inventory
can take up to 30 seconds without consuming the site power polling budget.
A failed document or endpoint-specific HTTP 403 withdraws its own readings
immediately. Repeated failures of an already absent document and consecutive
empty polls do not trigger further inverter updates.
Authentication and shared retry delays follow the other local monitors.

`lastReportWatts` is a panel measurement at `lastReportDate`. All members
of an array must have usable local measurements before local power can
replace the cloud value. The oldest member bounds its freshness. A newer
cloud power timestamp takes precedence. Individual sensor discovery still
requires the existing power option. Local power attributes identify
`source: local_gateway` and the oldest contributing `sampled_at_utc`.

Provisioned PCU rows supply explicit `communicating` flags and separate
`last_rpt_date` timestamps. Neither watts nor the `operating` flag proves
connectivity. Incomplete inventories, unrecognized online status flags and
cloud warnings or errors retain cloud reporting. Overnight readings keep
the existing cloud policy, including the sunrise grace for offline panels.
Last Reported keeps the newest observed time per panel across partial read
failures within the same gateway and roster. A power timestamp can advance
that diagnostic without confirming communication or refreshing status flags.
Local samples are for display only. No local inverter lifetime counter
feeds the energy sensors because observed counters tracked daily production.

##### Panel energy and yield

During daylight, the existing array power sensor exposes `panel_energy`
with `source`, a `panels` mapping keyed by serial, and complete array sums
in `today_wh`, `yesterday_wh` and `previous_7_days_wh`. This works even when
individual power sensors are disabled. An enabled individual power sensor
shows its own record under `panel_energy`. When panel details are available
but power is missing, the power state is unknown. Home Assistant excludes this
attribute from recorder history. Cloud power and lifetime values continue
to follow their usual policies when local counters are unavailable.

Single-channel PCU counters require the timezone reported by Enphase.
A new site day requires a new report. A same-day counter decrease or older timestamp
withdraws the row until it recovers. Each panel includes `sampled_at_utc`,
`gateway_max_w` (unknown measurement window), and the largest power sample
observed by the running monitor today in `observed_peak_w` and
`observed_peak_at_utc`. Restarting monitoring or changing the roster resets
observed peaks. Individual maxima can occur at different times.

The `status` field distinguishes `reporting`, `missing`, `stale` (over 16
minutes or from a previous site day) and `not_reporting`. Missing counters prevent
totals and comparisons for the affected array. If the inventory endpoint
times out, the monitor waits five minutes before retrying inventory while
continuing the other reads each minute. Fresh same-day panel counters can
still supply energy totals and electrical readings with the panel status
`communication_unknown`. These readings cannot confirm connectivity, drive
comparisons or qualify a day for persistent low yield. A successful inventory
read restores the usual checks. An incomplete PCU
inventory can still verify individual panel counters. Local power and
connectivity retain their existing inventory rules. Only complete arrays of three or
more panels with a positive weekly median show
`previous_7_days_deviation_pct`, relative to their own median for the seven
completed days. This keeps different orientations separate.

The same panel record includes valid `ac_voltage_v`, `dc_voltage_v`,
`dc_current_a`, `ac_frequency_hz` and `temperature_c` values from the
channel's `lastReading`. The gateway reports millivolts, milliamps,
millihertz and degrees Celsius. Each value is checked independently.
On an individual power sensor, `local_electrical_fields` lists the local
keys in `sampled_at`. A newer timestamped cloud reading takes precedence
for that top-level field. Missing or stale local values leave existing
cloud telemetry intact. AC current and signal strength remain cloud-only.
The nested panel record always describes the gateway sample.

For complete arrays with at least three members, samples within six
minutes of each other, at least 10 W per panel and median power of at
least 50 W, each complete metric gets a signed difference from the array
median. These are `ac_voltage_deviation_v`, `dc_voltage_deviation_v`,
`ac_frequency_deviation_hz` and `temperature_deviation_c`. DC current
uses `dc_current_deviation_pct` when the median is at least 0.5 A.
Shade and export limiting can affect these comparisons. The additional
`low_dc_current` flag appears only for panels with confirmed persistent
low yield and is true at least 20% below median current. These comparisons
do not change device status or trigger alarms.

The optional `persistent_low_yield` flag requires seven completed site days
with export limiting confirmed off and all members observed producing each
day. Monitoring starts with the next full day. Restarting the monitor,
changing the roster, losing or changing the timezone, or a missing, stale
or enabled export setting restarts that observation window. Export status
must be verified within the configured slow poll interval plus 60 seconds.
A daytime gap over 16 minutes in panel energy or communication evidence
restarts qualification for that panel. Overnight silence is expected when
Home Assistant reports the sun below the horizon.
The descriptive seven-day comparison remains available during this time.

A panel must fall at least 10% below its array median in all three measures
to qualify for the flag. They are yesterday's yield, yield over the preceding
six days and the highest power observed over the seven days. Minimum energy
medians of 100 Wh and 600 Wh respectively filter out very low production.
The peak check helps exclude panels that recover after morning shade.
Repeated differences can still reflect shade or panel ratings. They never
change connectivity or raise a hardware fault.

`sensor_inverter_array.py` discovers per-array production sensors from authoritative
inverter inventory on coordinator updates, including array-name changes with
unchanged serials. The inventory runtime reuses one array membership index across
discovery and entity reads and rebuilds it when array assignments change.
Trimmed array names determine collision-resistant site-scoped
entity identities; unnamed members are excluded. Array energy is independent of
individual energy sensor enablement. Array power is also created independently
of the individual microinverter power option and remains registered when that
option is disabled. Removed or renamed arrays remain unavailable
instead of losing their registry history. A total requires valid values from every
member; an entity-owned timer expires power at the oldest member's telemetry
deadline, bounded by the provider measurement timestamp when present as well as
the successful fetch time. Refetching an old measurement does not renew it.
Individual and array power sensors compare the underlying receipt and provider
deadlines when scheduling expiry so small clock-conversion differences do not
replace an existing timer.
A successful, empty first page for today's power can supply an overnight
zero for healthy microinverters while `sun.sun` is below the horizon and the
same site's Production Power sensor confirms zero from a fresh live sample
or unchanged energy readings. Both the empty response and the production
measurement expire independently. Sunrise and changes in production trigger
a new evaluation. Failed requests, partial readings, restored values and
missing production evidence cannot establish a zero. This fallback never
enters the measured telemetry cache.
Lifetime sums use `total`, rather than `total_increasing`, because an
inventory change can lower the sum without representing a meter reset.

Microinverter Last Reported uses the latest valid inventory report or Enphase
power sample timestamp across active inverters. The runtime retains each
inverter’s latest report across refreshes when power expires or older samples
arrive. For a power interval, the first valid measurement time in `timestamp`,
`date` or `sampled_at` takes precedence over `reported_at`. A calendar date
without a time cannot establish a sample. When all supplied times are invalid,
power stays unknown. Zero watts is a valid reading. Local receipt times never advance the
report. The report does not extend power availability. Online and reporting
count use the oldest known report among reporting members and the last
successful read of each source supplying status flags. The count expires even for a partially
reporting array. A valid observation can carry through the night and the
first 30 minutes after sunrise. The inventory-only exception used by cloud
incident detection applies to the member report deadline. An old report alone
cannot establish that a device is offline. A restored roster alone cannot
verify a zero reporting count. A fresh all-offline status can confirm zero.
Complete per-device inventory flags also confirm zero when no aggregate
inventory count contradicts them. Aggregate counts alone cannot confirm zero.

The production endpoint supplies lifetime totals separately. Only a newly
fetched, finite, nonnegative and nondecreasing member value advances
`production_verified_at`. This is the verification time, since the range
end date does not establish when a meter was read. Cached responses and
omitted members retain the earlier clock. Downloaded diagnostics include
`production_observations` with each member’s last verification time and the
reason a replacement value was rejected. Array lifetime totals expire at
the earliest member deadline. Membership changes still use the total state
class to avoid inventing a reset.

Inverter discovery uses `inverter_inventory.py` for bounded pagination with an
explicit completeness result. Partial, repeated, or malformed inventory cannot
authorize pruning previously known devices. On restart the integration restores
the original production counters and deadlines. Discovery waits for authoritative
inventory before publishing individual sensors or array sums. A confirmed
removal still follows the existing registry cleanup policy.

VPP/ELRP is a Cloud-device feature, not a separate device family. `calendar.py`
and `sensor_vpp.py` dynamically publish six read-only entities only after a valid
events response, or immediately from their registry records during a reload. A
confirmed unenrolled response removes them; ambiguous enrollment keeps registered
entities unavailable and never selects an eligible program speculatively.

`discovery_snapshot.py` persists stable discovery metadata and the endpoint family
retry records described above. Deadline changes trigger immediate saves. Cleanup
flushes outstanding retry changes after cancelling background work. The manager
observes a lightweight discovery revision on refresh completion. Unchanged telemetry does
not deep-copy or JSON-serialize inverter and battery snapshots. Delayed writes
coalesce revisions and reuse the already captured compact payload.

`InventoryView.type_device_info` caches compact shared metadata by inventory
revision and bucket identity, returning detached copies. Inventory summary
rebuilds explicitly invalidate it even when membership is stable, so model,
firmware, and preferred-gateway changes remain visible. Repeated per-device
registration does not copy and rescan the entire type bucket.

Feature publication uses explicit dataclass field metadata to exclude clocks,
locks, and raw diagnostic payloads. Dataclass capabilities are normalized
consistently with mappings, allowing unchanged immutable family snapshots to be
reused. Changed families normalize dataclasses and freeze containers in one
traversal without constructing an intermediate mutable inventory copy.
Acquisition deadlines cannot create entity updates by themselves.

## Diagnostics, Redaction, And Repairs

`diagnostics.py` builds Home Assistant config-entry and device diagnostics. `coordinator_diagnostics.py` builds coordinator health snapshots and manages repair issues. `log_redaction.py` and `runtime_helpers.redact_battery_payload` are the shared redaction helpers.

Optional Enphase service degradation still updates diagnostics and service-status entities when degraded service repair issues are disabled in the integration options; only the Home Assistant Repairs notifications are suppressed and cleared.

Diagnostics may include raw or near-raw Enphase payloads after redaction. Any new diagnostics payload should be reviewed for:

- Tokens, cookies, credentials, emails, user IDs, and auth headers.
- Site IDs, serials, device UIDs, MAC addresses, IP addresses, hostnames, URLs, and modem/SIM identifiers.
- Nested payloads where future fields may add identifiers.

Downloaded diagnostics redact UUID fields in charger profiles and other nested
payloads. Scheduler-mode maps use unique per-export `[charger_N]` keys, preserving
every mode without exposing serials or merging entries. Cached schedule serials
become redaction markers while retaining list length. These transformations run
at the diagnostic export boundary and leave runtime caches and source payloads
unchanged.

VPP diagnostics deliberately expose only enrollment/availability state, aggregate
event counts, last-success and cached-data flags, and truncation. Site, enrollment,
program, event, gateway, and request identifiers are never included.

VPP diagnostics under `coordinator.vpp.session_renewal` include the last renewal
attempt's UTC time, HTTP status, fixed outcome/reason codes, the latest preflight
skip reason, the next allowed attempt time, and suspension state/reason. Attempt
details belong to the current runtime and reset on reload; the persisted cooldown
and allowlisted suspension reason survive reloads. Suspension state and reason
apply only while their credential binding matches the current entry/client
snapshot; credential replacement immediately releases them in diagnostics without
writing state or changing the persisted retry deadline. Successful renewal and later
usable-token preflights retain the previous attempt outcome. No credentials,
account identifiers, raw response bodies or exception messages are exported.

`coordinator.vpp_credential_selection` captures the last VPP header selection in
process memory, including failed requests. Downloading diagnostics does not select
credentials, read the cookie jar, or make requests. Later credential updates do
not rewrite this snapshot; the next VPP request replaces it. A bounded alternate
credential retry sets `fallback_attempted` and records the retry's selected source.
Before a request, the source is `not_attempted`. Source categories are `live_manager`,
`stored_manager`, `stored_access`, and `none` when no candidate is eligible.
Each candidate has an `eligible` boolean and an expiry category: `absent`,
`expired`, `not_expired`, `unknown`, or `not_evaluated`. Unknown expiry preserves
opaque-token compatibility; it does not establish server acceptance. Live-manager
expiry remains `not_evaluated` when the existing policy skips reading the jar.
`account_match` is `match`, `mismatch`, `unknown`, `conflicting_context`, or
`not_evaluated`; it describes decoded-claim comparison, not verified identity.
`retained_candidate_excluded` is true when an evaluated jar candidate matches
the token already excluded by an explicit credential update. The export permits
only these fixed categories and booleans. It contains no tokens, hashes, decoded
identities, account identifiers, cookies, or exact expiry times. This evidence does
not identify the cause of a Grid Services HTTP 401 or change login/refresh policy.

When in doubt, redact broadly and expose counts, status summaries, field names, or shape summaries instead of raw values.

Domain actions are registered once during integration setup and remain registered
after unloading the last entry. `service_routing.py` requires loaded runtime data
for actions and resolves targets without falling back from an invalid explicit
entry to another site. Platform setup uses a separate runtime accessor.

## Schedule Editing And Sync

`schedule_sync.py` caches Enphase slots for the charger editor and removes legacy schedule helpers. This slot list is independent of the `sch_d` window summary in charger status. It keeps server timestamps as optimistic concurrency metadata and refreshes shortly after writes because scheduler reads can lag writes.

Schedule sync applies accepted reads and revokes failed chargers' edit authority
before notifying the editor once per batch. If the batch confirms pending
controls, the coordinator publishes those changes together. The editor
receives that publication while schedule-only listeners receive a direct
notification. Cached reloads use one timer for the earliest remaining expiry.

Schedule write helpers return an explicit success result, including existing-slot
updates, toggles, collection replacements, and deletion. Save and Delete buttons
surface rejection with the same translated error instead of treating a swallowed
transport failure as a successful action. Lifecycle checks prevent writes that
finish after shutdown from publishing stale state or restarting refresh timers.
All schedule mutations use the same authentication-failure handling.

For slot saves and collection replacements, Enphase can recalculate
`reminderTimeUtc` and clear `sourceType`. The integration preserves both fields
in writes, cached readbacks and Update Status details but excludes them from
the comparison used for confirmation. Requested
reminder settings (`remindFlag` and `remindTime`) still have to match, along
with the slot ID, schedule type, times, days, current and enabled state.

Schedule startup and shutdown serialize on a lifecycle lock. Legacy helper
cleanup awaits each storage-collection deletion, which also awaits its entity
listeners. It must not drain all Home Assistant tasks while holding that lock:
a config-entry update listener can be waiting for schedule shutdown during reload.

Writes are serialized per charger, including collection preparation and the
read-modify-write enabled-state map. Reads capture the mutation revision before
requesting data. An accepted write invalidates older slot data. Read errors
still update retry deadlines and revoke cached edit authority. A lifecycle
change discards the entire result. Different chargers can operate concurrently. Scheduler responses
must contain an explicit slot list; malformed envelopes cannot authorize an
empty cache or remove known helper schedules.

The [tariff action](electricity-prices.md#action-reference) resolves registered
rate entities to locators from their current state. Directional fields check
the branch. Pricing Edits gates number creation and direct number writes,
while the administrator action validates its own inputs. A configured number
follows one rate key across readbacks. Current price sensors select by site
time and can change at a boundary without a cloud write. Their configured
rate lists are descriptive. Dated export fallback carries no write locator.

Tariff writes are serialized per config-entry runtime across read, modification,
write, and immediate reconciliation. Recently acknowledged changes are retained
for at most 60 seconds per accepted transition while cloud reads lag. The ordered
history distinguishes intermediate readback of the integration's own writes from
external edits, and incomplete responses cannot erase pending acknowledgements.
Stable item identifiers allow independent period edits to be merged; external
conflicting values and structural changes remain authoritative. Failed writes do
not become acknowledged state or extend its deadline. If a tariff write succeeds
but the following billing update fails, bounded best-effort notification and
reconciliation still run while the original error is preserved. Diagnostics expose
partial completion without including tariff payloads. Readback continues to
determine visible tariff values, and failure logs use shared redaction helpers.
Cancelled writes perform bounded follow-up inline without creating new delayed
reconciliation tasks. Without cloud version tokens, an external edit matching a
recent acknowledged value cannot be distinguished from lagging readback; each
transition's 60-second expiry bounds that ambiguity.

Battery schedule editing is separate and lives in `battery_schedule_editor.py`. It normalizes BatteryConfig schedule families (`cfg`, `dtg`, `rbd`) into one editor model while preserving schedule type, days, limits, and fallback state from coordinator scalar fields.

`schedule.py` normalizes EVSE slot payloads before scheduler writes. Preserve unknown or scheduler-owned fields unless there is a specific reason to drop them; Enphase PATCH endpoints often expect more than the fields directly edited by the UI.

## Adding New Behavior

Use this starting-point map:

- New cloud endpoint: implement it in the relevant `api_client/` surface and add a thin `api.py` facade method when needed; keep payload normalization in a parser/helper.
- New endpoint family state: add or extend a runtime manager, then expose normalized coordinator properties.
- New entity: add the entity in the relevant platform and gate it through `InventoryView` or existing coordinator capability flags.
- New diagnostic payload: add redaction first, then add summaries or payload copies.
- New user-facing string: update `strings.json`, every locale file under `translations/`, and translation tests when applicable.
- New control action: route through coordinator/runtime helpers, translate validation failures, and update optimistic caches only when the Enphase read-after-write behavior requires it.

## Testing Pointers

Keep tests close to the changed behavior under `tests/components/enphase_ev/`.

- Coordinator refresh and endpoint health: `test_coordinator_*.py`, `test_rate_limit_and_switch_kick.py`, `test_latency_and_connectivity.py`.
- API client and parsers: `test_api_*.py`, `test_session_history_parsers.py`, `test_evse_timeseries.py`, `test_site_energy.py`.
- Entity setup and cleanup: `test_entity_*.py`, `test_device_info.py`, `test_inventory_runtime.py`.
- Battery controls and schedules: `test_battery_*.py`, `test_battery_schedule_editor_parity.py`.
- EVSE controls and schedules: `test_evse_*.py`, `test_select_charge_mode.py`, `test_schedule_sync.py`.
- Diagnostics and redaction: `test_diagnostics*.py`, `test_log_redaction.py`, `test_payload_debug.py`.
- Framework lifecycle and queued entry changes: `test_entry_lifecycle.py`, `test_reload_snapshot.py`, `test_init_module.py`.
- Concurrent authentication and publication: `test_transport_publication_contracts.py`, `test_feature_snapshot.py`, `test_evse_state.py`.
- Recorder statistics, serialization, and actual stale entity states: `test_entity_architecture.py`.

Use the pinned Docker commands from `CONTRIBUTING.md` for validation.

`test_transport_history_reliability.py` exercises acquisition ordering,
cancellation, invalidation, incomplete pagination, and provider cooldowns.
`test_inventory_view_contracts.py` bounds shared metadata work for a mixed
500-inverter/20-battery inventory and verifies snapshot reuse and cache isolation.
Run `PYTHONPATH=. python scripts/benchmark_snapshots.py --iterations 100` in
`ha-dev` for observational charger and mixed-inventory snapshot timings and
allocation measurements. These exclude network latency and recorder load;
regressions assert bounded work and reuse rather than machine-specific timings.

`session_history_pages.py` owns envelope validation, stable-identity deduplication,
repeated-page detection, and completeness within the five-page budget. A valid
empty result remains authoritative. Invalid or incomplete fetches reuse valid
cached history; diagnostics expose only counts and categorical outcomes.
Session history shares in-flight pagination for the same charger and local date.
Different dates can load independently, and background publication checks the
date selected by the charger's current state.
The site-wide filter criteria lock also protects publishing Retry-After. Session
reads recheck eligibility after transport queueing, and blocked callers can reuse
stale results during cooldown. A sent read's HTTP 429 still applies to the active
site after inventory prunes its charger. Retired acquisitions cannot update
charger caches or publish their results.

For [on-demand charging reports](charging-reports.md), the response-only admin
action resolves one charger via ServiceRouter. SessionHistoryManager shares one
in-flight range per entry, cancels it when the last caller leaves and tracks it
for coordinator shutdown. Sequential optional reads share the transport budget,
dispatch guards and retry deadlines. A simultaneous daily read and one-day
report can share the same in-flight page when charger, dates, timezone, offset
and limit match. They validate and normalize the response independently.
Range-specific errors leave daily data
alone. SessionReport uses SessionHistoryPages with a separate 40-page budget,
checks echoed criteria and conflicting duplicates, then aggregates allowlisted
fields by site-local start date. Report rows never enter the sensor cache,
discovery snapshots or diagnostics. No polling or per-session tariff reads occur.

System Events builds one serial redactor per payload, one issue-registry snapshot
per alarm reconciliation, and at most 20 projected rows per sensor display read.
Calendar queries can reuse a fresh, complete containing range in the same locale.
Reads follow the provider's cursors to exhaustion or the existing safety bounds
because older pages can contain events that overlap the requested interval.
A different range with missing or incomplete coverage starts a fresh provider
scan. Concurrent queries can share a same-locale scan they were already waiting
for. The background availability probe skips an active or queued scan so normal
coordinator refreshes do not wait on calendar pagination. A scan stopped at a safety bound reports incomplete coverage. If a later
page fails, validated matches can serve only the exact range through its
cooldown.

`FirmwareCatalogManager` is shared by catalog URL within a Home Assistant instance.
Concurrent refreshes share one acquisition and consumers receive detached data,
so entries cannot modify one another's public catalog cache. Authentication and
site telemetry are never part of this shared cache.
The separate IQ Gateway firmware progress reader honors provider Retry-After
deadlines, including during a forced refresh. Normal polling waits for the
later of that deadline and the local failure cooldown.

The catalog generator currently discovers an authoritative IQ Gateway software
source. Enphase's global documentation product facets do not expose an IQ EV Charger
software source. This known optional absence is recorded in catalog crawl metadata
and logged at informational level when a readable previous catalog confirms that
neither an EV source nor a device was published. Unavailable or malformed history
retains a warning because prior publication cannot be ruled out.
Previously published devices remain cached when their source disappears, with a
warning; unexpected product gaps and regional bootstrap or crawl failures also
retain warnings. Do not infer charger firmware from gateway releases or invent
a product identifier to fill the gap.

### Consumption Power Recovery

An all-zero lifetime consumption report cannot seed a power calculation,
including during startup before lifetime restoration completes. A positive
total repeated across compatible reports can confirm zero watts.

`EnphaseSiteConsumptionPowerSensor` derives average watts from compatible
consumption buckets over at most 30 minutes. The averaging window and reading
freshness are separate: a recovered average can span a 20-minute source gap,
but its latest source timestamp must still be less than 30 minutes old for the
entity to be available. Repeated or rejected payloads never extend that expiry.
Larger gaps reseed the baseline; decreasing buckets, incompatible rollovers,
changed intervals, and invalid timestamps remain guarded. The actual averaging
window is exposed in `last_window_seconds` and consumption-power diagnostics.
When consumption is calculated from published production, grid and battery watts,
the oldest contributing sample bounds its 30-minute expiry. Production uses the
same source-based freshness rule as Grid and Battery, including overnight. Missing
inputs retain the last valid calculation only until its original expiry; fresh
consumption buckets can supply the existing fallback.
Production, Grid and Battery Power expose `freshness_reference_utc` separately from their
calculation timestamp, so consumption also respects the oldest contributing flow
when import/export or charge/discharge clocks differ. Stale numeric candidates
cannot overwrite a still-valid retained balance or its original deadline.
Rejected extreme/outlier calculations and cumulative-source reseeds preserve
the accepted watts' `freshness_reference_utc`, even when the new payload clock
advances. That bound survives restoration of a validated two-sample history.
Coordinator outage deadlines apply separately to entity availability; they never
replace the accepted source clock or the clock saved for restoration. Recovering
core polling can therefore restore availability while the same source reading
is still fresh, without renewing its original expiry. Out-of-range restored
timestamps discard the restored history instead of failing entity setup.
Normal coordinator publication can recover an expired reading as soon as a new
valid delta is calculated. The same publication path processes recovery after an
initial rejected or reseeded calculation, even before any accepted power clock
exists. Availability cannot prevent the next valid sample from being evaluated.
Recovery evaluation first validates the current source freshness deadline. Stale
or future-dated responses cannot change cumulative baselines or the accepted
clock, so the next valid reading uses the previous valid calculation window.
Consumption marks retained source watts as
`using_cached`, and ignores numeric `seeded`/`no_live_data` placeholders.

Consumption Power listens to its three registered source entities and follows
registry changes. It combines coordinator and source events in one evaluation
after the source states have settled. An unchanged expiry deadline keeps its
existing timer.

Consumption diagnostics separate the current `power_balance_blocker` (source
key and categorical reason) from `last_rejection`, which is historical rejection
evidence for the consumption-bucket fallback. A healthy power balance can coexist
with an older `missing_consumption` rejection. `power_balance_source_freshness`
records the effective clock used for each input to the last accepted balance;
`power_balance_source_timestamps` retains the reported calculation clocks.
These clocks can differ when contributing sensors retain an accepted reading.

Consumption Power persists its last valid power balance in Home Assistant's
restore data, separately from the consumption-bucket delta baseline. During
startup, a restored balance can bridge missing source entities only for the
remaining part of its original 30-minute freshness window. It exposes the original
`sampled_at_utc` and `using_cached: true`; fresh published inputs take priority.
Repeated restarts never renew the stored timestamp. Older display states can
also restore a numeric balance when their units and every required contributing
source clock are valid. Missing, future, expired, malformed or extreme restored
readings remain unavailable. Display restoration does not authorize a new delta
calculation from the restored watts or bypass bucket-baseline validation.

Directional battery energy and power use one scan of each daily report to
normalize buckets and reconcile charge and discharge pairs. Each keeps its own
coverage and continuity checks. Energy retains its Recorder rounding rules and
power retains its independent recovery checkpoint.

### Power Sensor Restart Continuity

Production, Grid, Battery, and Consumption Power retain the last two distinct
accepted readings in versioned private Home Assistant restore data. Each reading
stores native watts, its source timestamp, its effective freshness reference,
and calculation metadata.
Repeated unchanged observations, rejected candidates, and restarts do not renew
the accepted clocks. Overnight near-zero energy-derived production follows the
same source timestamp expiry as Grid and Battery Power.

Restoration finishes before entity freshness evaluation and first publication.
Supported entities reuse persisted discovery metadata. A valid live reading takes
priority; otherwise the newest eligible saved reading is published with
`using_cached: true`, including while cloud inputs or dependent entities warm up.
A corrupt newest record can fall back to the older valid record. Readings expire
at their original 30-minute deadline through entity timers without another poll.
This continuity starts once integration setup permits entity creation; it does
not bypass authentication, setup failures, or coordinator health checks.

Production, Grid and Battery persist both cumulative samples, source signatures,
and interval metadata privately, independently of display-state attributes. Their accepted
watts are separate from mutable calculation baselines, so missing startup data
and synthetic zero placeholders cannot erase the accepted history. Restored
watts never become cumulative-energy samples. Source changes, resets, partial
channels, and invalid deltas retain the existing baseline-validation safeguards.
Consumption can bridge startup with either a saved balance or a saved accepted
bucket-derived reading while its calculation baseline awaits live validation.
The oldest contributing source still bounds balance freshness. Production exposes
its effective `freshness_reference_utc` separately from calculation time so a
restored source cannot extend a dependent balance's deadline. Accepted cached
watts retain their calculation metadata while a new cumulative baseline seeds;
Consumption diagnostics describe the same reading as the displayed state.
Malformed extra-data envelopes are ignored so live acquisition can recover.
Existing restore formats remain readable conservatively; new records use watts regardless of a
user's selected display unit. HA manages persistence for ordinary restarts and
reloads; this does not guarantee the latest sample survives an abrupt power loss.

`EnergyManager.site_energy_fetch_diagnostics` exposes detached, process-local
attempt and cumulative failure counts, attempt/completion/success timestamps,
and categorical outcomes. The last failure timestamp and category survive
subsequent successes so intermittent failures can be correlated with outages.
Skipped TTL/backoff calls do not count as attempts;
cancellation propagates and is recorded without counting as a request failure.
Successful responses record source progression against a high-water mark,
including consecutive unchanged responses. Regressions and missing timestamps
do not move the watermark backwards. Timestamps more than 60 seconds ahead of
the current clock are recorded as `future` and cannot advance the watermark.
Responses with no usable energy flows are recorded as invalid payloads, leaving
the last successful cache and source-progress timestamps intact. These fetch diagnostics remain available
before any successful payload, independently of the existing service/backoff
policy. They contain no raw payloads or exception messages.

Site-energy acquisition is serialized within its manager. Queued callers share
a completed fetch in the current cache generation. Skipped polls leave queued
forced reads eligible to run. Cancellation releases waiters and preserves a
pending reset confirmation in the active generation. Entry retirement prevents
queued reads and further enrichment. Warmup and polling exit before syncing site
energy discovery or Repairs for a retired entry. Charger status and secondary
EVSE warmup reads are guarded before transport dispatch. Warmup also checks
retirement between the charge mode, green battery, auth, and charger
configuration lookups. A late status response cannot update status, auth
Repairs, or retry backoff. The primary and HEMS lifetime paths discard superseded
results before changing energy data, shared HEMS capability, or the manager's
fallback cooldown and auth state. Guarded reads check validity before HTTP
dispatch, including redirects and retries, before accepting response cookies,
and before reauthentication. The guarded read session shares Home Assistant's
connector and cookie jar and checks validity again after acquiring a
connection. Pending guarded requests unwind before session detachment, even if
the unload caller is cancelled. An in-flight HEMS
lifetime response from replaced credentials leaves primary flows eligible for
publication and cannot change the fallback state for the new credentials.
Sequential forced reads accept same-clock corrections. Regressed and excessively
future-dated reports leave the last accepted flows and their source metadata
intact. Ordinary refresh throttling applies to every completed response,
including one with no usable flows.
A supplied malformed primary timestamp is recorded as an invalid payload
before optional enrichment or counter aggregation. An absent timestamp remains
supported until that source supplies a dated report. Later undated responses
cannot advance the lifetime guard or renew the last accepted total. The accepted cache retains its original age. Optional HEMS lifetime
data has its own source watermark and can supply metadata only to the device flows it
fills. Malformed, future-dated, and regressed HEMS timestamps leave primary
flows eligible for publication. A HEMS response advances its watermark only
when it fills a device channel with usable buckets.

For explicit device selections, missing or zero lifetime buckets trigger HEMS
fallback only for selected chargers or heat pumps, known EV charging or
water-heating flows, or water-heater discovery on confirmed HEMS sites.
Failed and paused reads retain known site channels without publishing stale
readings. Legacy entries retain discovery. Unread primary channels do not
count as missing when restoring a lifetime authentication pause.
An optional discovery auth pause remains visible in diagnostics. Cloud Service
Status reports it only for affected loads and then exposes the endpoint, reason,
HTTP status, failure count and UTC retry time. Setup checks restored channels before dropping obsolete
pauses. Reused coordinators also check when the device selection changes.

Site-energy and EVSE timeseries transport/general fetch failures use independent
transient streaks with local delays of 60, 120, 240 and 480 seconds plus up to
ten percent positive jitter. From the fifth failure onward, each retry uses
a fresh random delay between 810 and 900 seconds.
For lifetime energy, latest power, battery status and settings, battery schedules,
tariffs, site inventory and inverter reads (including dashboard inventory and
parameter telemetry), a first connection error or timeout caps the local delay
at 30 seconds. When a dated
export rate fails, the main tariff cache expires by the dated retry deadline.
The next eligible poll retries the read. HTTP errors and repeated failures retain their
usual backoff, and longer provider Retry-After deadlines still apply.
Cloud Reachable can be on while individual reads are pending. The retry does
not extend the source timestamps used for power freshness. Valid acquisitions
reset those streaks; cancellation is not a failure. Recognized service outages
retain their existing cooldowns. Forced reads bypass the ordinary refresh
interval while respecting active failure or provider deadlines. Accepted
payloads and source clocks are retained during errors.
The HEMS lifetime fallback uses the longer of its one-hour local cooldown, a
numeric or HTTP-date Retry-After (including wrapped HTTP errors), and any existing
later deadline. Its authentication circuit remains independent. Service Status
shows the shared deadline in `hems_auth_backoff_until` while that pause is active.
The `retry_schedule.hems_auth` value gives the later applicable deadline.
When only the lifetime pause remains, both fields show its deadline. A successful inventory read cannot release the lifetime
endpoint's own cooldown.

EVSE timeseries registers acquisition ownership for both endpoint families
before awaiting either. Lifetime callers share one acquisition; daily callers
share by requested calendar date. Locks and completion revisions distinguish
overlapping forced reads from later sequential requests. Acquisition records
are removed when their last caller finishes; no background tasks are created.
Summary reads use the same completion/invalidation distinction around their
existing lock. Cancelled owners release waiters, and invalidation rejects late
successes and failures before cache or health state changes.

Daily EVSE timeseries retains only the three newest requested date keys. Older
requests cannot displace newer dates. Authoritative serial pruning removes
retired charger records from daily and lifetime payloads, and runtime retirement
invalidates outstanding reads before clearing caches. These policies are local
runtime state and introduce no persisted settings or migrations.

Within one lifetime-energy response, grid and battery fallback calculations
reuse the totals and usable counts for site channels. When HEMS fills a device
channel, aggregation reuses its separately computed total and count.

### Microinverter Telemetry Rate Limits

`inverter_telemetry_cooldown.py` persists the telemetry endpoint's HTTP 429 retry
deadline as UTC, scoped to the config entry. The optional telemetry refresh
restores it before making requests and rebuilds a process-local monotonic
deadline. Reloads and restarts therefore cannot reset an active retry window.
A manual retry that receives no new 429 clears this separate deadline so a
restart cannot reinstate it. Expired records are ignored. No account credentials
or telemetry are stored.
The existing Microinverter Connectivity Status sensor exposes power telemetry
status and the next retry timestamp, including before any power entities exist.

### Charger-Status Recovery

`EvseStatusHealth` isolates HTTP 5xx responses from the EV charger status endpoint.
The site refresh pipeline continues during its cooldown, including on cold setup,
while entities that depend on charger status remain unavailable. Cached charger
payloads preserve device metadata without confirming pending commands. Serial
selection and charger caches are preserved until authoritative inventory returns.
Tracked charger writes reject unavailable status. An explicit Stop action
remains available during normal polling outages and requires fresh readback for
confirmation. After a cached reload, Stop also needs an unexpired status
observation for the target charger. Every cached charger write checks the
per-charger deadline again before dispatch. Amperage bounds and scheduler settings retain their
own confirmation deadlines. A failed schedule read leaves the slots visible and
withdraws write access until the next valid read.
Status-dependent availability and charger writes resume after fresh status has
been normalized and awaited recovery work finishes. During a cached reload,
Charger Status, Electrical Phase and Charger Power can publish independently
verified values until their original source deadline, even when the core
status request fails.

During an outage, the coordinator continues polling Summary with the idle
cache lifetime and independent retry backoff. Only a single non-retired record
for a tracked serial can supply fallback readings. The summary receipt deadline
bounds historical readings. Health, phase and connectivity also expire ten
minutes after the charger report. These observations cannot confirm commands,
supply charging or plug state, or establish a meter reset.

Charger status retries use local delays of 60, 120, 240 and 480 seconds plus
up to 25 percent positive jitter. From the fifth failure onward, each retry uses
a fresh random delay between 480 and 600 seconds. A longer provider
`Retry-After` takes precedence.
An independent entry-owned timer requests recovery without pausing sibling polls;
unload cancels it. HTTP 429 retains the existing shared rate-limit cooldown, and
HTTP 5xx does not trigger reauthentication.
An HTTP server response resets preceding network and malformed-payload failure
streaks so a later failure of another kind starts at its normal retry delay.

Cloud Backoff Ends shows the charger-status deadline when no shared cooldown is
active. Its charger-status attributes are hidden while a shared cooldown takes
precedence. Service Status identifies `charger_status` degradation, and cloud
diagnostic attributes expose its HTTP status, next retry, and last successful
status read.
Optional degraded-service repairs refresh their retry timestamp on each failure.
Cloud reachability advances only when a sibling endpoint actually succeeds;
source freshness guards continue to expire stale battery and power readings.

A config-entry storage record retains the latest 16 server failures through
recovery and restarts. It contains timestamps, HTTP status codes, a fixed allowlist
of backend error codes, and UUID request IDs. It excludes credentials, raw URLs,
response bodies, telemetry, and exception messages. Restore validates these fields,
honors an outstanding retry deadline and resumes the retry stage from the
unresolved outage count. Cached reloads carry the latest incident or recovery
and bounded failure history directly, so an older storage record cannot
override them. Neither path restores authoritative charger status.
Disabling charger polling retains the history but clears its active timer and
repair so site-only entries do not report an obsolete charger outage. Re-enabling
polling resumes any remaining provider delay.
Config-entry diagnostics can read the history even while setup is retrying.

## Battery and event polling

Idle battery settings use a ten-minute cache. Storm Guard profile and grid
outage context normally use five minutes. Battery status uses five minutes
unless every known battery reports a normal local status and a charge
reading under five minutes old. Cloud warnings and faults retain the
normal cadence.
With complete local coverage the integration waits up to ten minutes between
successful cloud reads. Each poll checks coverage again. Loss of local data
restores the normal interval. Local readings never confirm a cloud command
or renew a cloud measurement. Backup history uses fifteen minutes.
Battery schedules and dashboard system
events (including standing alarms) use fifteen minutes plus up to ninety
seconds of random delay. External changes can take that long plus the next
coordinator poll to appear. AI-managed grid controls retain five-minute
checks. The locked AI reserve exception retains the
shorter settings and profile cadence required for editing. Without a
confirmed grid relay state, outage context retains its one-minute cadence.
Schedule edits revalidate snapshots aged at least one minute before merging
fields. Savings After Peak changes check the profile and reserve again when the
profile sample is at least a minute old. A failed or blocked preflight stops the edit.

The coordinator uses the pending control's source mapping to admit confirmation
reads and preserve unrelated cache deadlines. Grid outage reads recheck the
cache under a lock. Two overlapping HTTP 429 cooldowns on one coordinator
defer ordinary reads for these families and storm alerts until fewer than two
remain. Confirmation reads can still run against healthy sources. Explicit
forced reads have separate admission. This heuristic does not assume an
account-wide Enphase quota. Background backup history, inverter dashboard
inventory, parameter catalog and parameter telemetry reads yield while even
one other HTTP 429 cooldown remains. This gives site status, settings,
schedules and alerts a chance to recover before a background retry can
recreate a second overlapping throttle. Existing per-endpoint deadlines
and provider Retry-After limits still apply.

During startup warmup, HTTP 429 cooldowns and the first minute after a
site or endpoint failure cooldown ends, the refresh runner spaces optional cloud
read admissions by 250 ms per site. Each request checks the site deadline after
acquiring both HTTP slots and releases both before waiting. Live power,
explicit refreshes and control confirmation skip the delay. Unrelated reads
remain paced while a control is pending.

The site metric `http_attempts_last_hour` counts attempts through the client's
JSON and text request paths, including retries. It retains up to 65,536
timestamps per client, resets on client replacement and excludes MQTT traffic.
Endpoint family counts measure logical refresh outcomes and may include
multiple HTTP calls per outcome.
