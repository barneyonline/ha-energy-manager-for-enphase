<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme-banner-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/readme-banner-light.png">
  <img src="docs/images/readme-banner-light.png" alt="Energy Manager for Enphase — Control your Enphase system from Home Assistant, illustrated with a solar home, battery and EV charger." width="1200">
</picture>

<p align="center">
  <a href="https://github.com/barneyonline/ha-energy-manager-for-enphase/releases"><img src="https://img.shields.io/github/v/release/barneyonline/ha-energy-manager-for-enphase?display_name=tag&amp;sort=semver" alt="Latest release"></a>
</p>

<p align="center">Monitor solar, batteries and charging. Control your Enphase system from Home Assistant.</p>

<p align="center">
  <a href="#get-started">Install</a> ·
  <a href="#key-features">Features</a> ·
  <a href="#at-a-glance">Screenshots</a> ·
  <a href="https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki">Documentation</a>
</p>

> [!IMPORTANT]
> **Energy Manager for Enphase** is an independent community integration for Home Assistant. It is not affiliated with, sponsored by, endorsed by or supported by Enphase Energy, Inc.
>
> Enphase, Enlighten and related product names are trademarks of their respective owners and are used here to identify compatible products. This integration relies on undocumented Enphase cloud interfaces that may change or stop working without notice.

## Key features

- **Energy monitoring:** Solar, grid, battery and site telemetry, Energy Dashboard support, and optional per-microinverter sensors.
- **EV charging:** Charge modes, current limits, charging status, session history and automatic phase switching on supported three-phase chargers. See the [automation examples](docs/ev-charger-automations.md).
- **Battery controls:** Profiles, [battery reserve with local confirmation](docs/architecture.md#local-battery-reserve), grid charging, schedules, supported PowerMatch controls and experimental [local IQ Battery control](docs/architecture.md#local-iq-battery-control).
- **System controls:** Editable tariffs, supported export limits with optional [local gateway control](docs/architecture.md#local-gateway-export-control), Storm Guard and installer grid controls.
- **Heat-pump monitoring:** Status, SG-Ready mode and energy usage.
- **Automation and diagnostics:** Home Assistant actions, events, alarms, calendars, firmware information and recovery tools.

Available features depend on your equipment and account access.

## At a glance

EV charging modes, current and session controls alongside battery reserve, grid charging and schedules.

<!-- Inline images wrap onto separate rows on narrow screens. Keep their natural proportions. -->
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/charger-controls-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/charger-controls-light.png">
    <img src="docs/images/charger-controls-light.png" alt="EV charging controls: charger switch, charge mode, charging current, default charge level, and battery charging options" width="320" align="top">
  </picture>
  &nbsp;
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/battery-controls-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/battery-controls-light.png">
    <img src="docs/images/battery-controls-light.png" alt="Battery controls: reserve, shutdown level, grid charging, minimum battery for EV charging, PowerMatch, and discharge schedule" width="320" align="top">
  </picture>
</p>

<details>
<summary>More screenshots · devices, gateway, solar and cloud</summary>

### Connected devices

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/devices-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/devices-light.png">
  <img src="docs/images/devices-light.png" alt="Home Assistant device overview with IQ Battery, IQ EV Charger, IQ Gateway, IQ Microinverters, and Enphase Cloud" width="1000">
</picture>

### Gateway controls and microinverter sensors

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/gateway-controls-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/gateway-controls-light.png">
    <img src="docs/images/gateway-controls-light.png" alt="Gateway controls: export limit, system profile, Storm Guard, and Storm Alert opt in and opt out" width="320" align="top">
  </picture>
  &nbsp;
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/microinverters-sensors-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/microinverters-sensors-light.png">
    <img src="docs/images/microinverters-sensors-light.png" alt="Microinverter array sensors: current power and lifetime energy for the North and West arrays" width="320" align="top">
  </picture>
</p>

### EV charger status outages

When Enphase returns a server error for charger status, the integration continues
checking the v2 charger summary on the normal idle schedule. **Last reported**
and **Lifetime energy** can show historical readings from a successful summary
for up to ten minutes. A lower meter reading cannot confirm a reset during an outage.

**Charger status**, **Electrical phase** and connectivity also require a charger
report less than ten minutes old. A new cloud response cannot renew an old report.
Charger connectivity requires matching health and connection flags. Gateway
connectivity remains unknown when the evidence is missing or inconsistent.

The summary cannot establish whether a vehicle is plugged in or charging.
Controls that require live status wait for automatic recovery. The explicit
Stop action remains available during ordinary polling outages. After a cached
reload, Stop requires an unexpired status observation for that charger.
Site readings and the charger status retry schedule continue independently
during HTTP 5xx errors. If Home Assistant restarts during an outage, the
integration waits until the saved retry time and resumes the retry schedule
where it left off. Authentication failures, rate limits and transport
failures without reusable status data still follow the normal integration-wide
error and retry rules.

### IQ Gateway connectivity

With **Local gateway access** enabled, the existing **Connectivity** sensor
checks the paired gateway every 30 seconds, including during Live Power.
Its attributes separate local reachability, the gateway’s connection to
Enlighten (`enlighten_connected`) and the MQTT connection (`mqtt_state`).
An otherwise online site shows **Degraded** when the gateway reports that
web communication has stopped. A reachable gateway can still have trouble
uploading data.

When available, the sensor shows the primary connection method, Wi-Fi and
cellular signal strengths with their respective maximums, power-line signal
level, and MQTT authentication and provisioning status. The optional
**Last Reported** sensor uses the newer of the gateway’s last Enlighten
upload and the cloud inventory report. The last local contact and the age of
the upload in seconds are separate attributes. **Gateway Firmware** can
use the locally verified installed version. Available releases, installed
version history and update progress retain their cloud sources. Missing or expired
local readings fall back to the existing cloud data.

Check `local_equipment` on **Connectivity** for recent observations of
microinverters, batteries, the system controller and enabled meters. Each
group shows the number observed, a warning count, up to 12 warnings and
the 12 most recent recoveries among devices with fresh readings.
Device positions refer to serial-number order within the current group.
The count includes only fresh observations. A stale reading from one
device leaves other devices' warnings visible. Recovery times reflect
when Home Assistant saw the change. Panel observations require daylight.
The IQ Gateway diagnostics download includes the same summary.

The existing **Grid Profile** sensor can show the local profile name,
whether the name matches the cloud profile, and the scheduler's disconnect
state. The name comparison cannot verify a profile revision. **Export Limit**
shows `local_pel_active` when the gateway reports power export limiting
activity. A configured limit can be idle. This flag cannot tell you how
much solar production was lost or why. Both sensors share a 30-second
local check. Their existing settings and confirmation rules still apply.

The IQ Gateway **Connectivity** sensor includes **Data Update Pending**
(`data_update_pending`). It shows whether Enphase reports a pending site data
update, even when the gateway is connected and live power readings are available.
The flag applies to the whole site and does not identify the cause of the update.

When IQ Gateway is selected, the integration checks the site's `/today` response
during gateway inventory refreshes, normally every ten minutes. It also uses
scheduled heat pump readings from the same endpoint. Forcing a device inventory
refresh reuses a fresh gateway flag. All readers respect the shared retry delay
after connection failures, rate limits or server errors.
A missing, invalid or expired reading is unknown. An automation that requires
a direct change from `true` to `false` will miss a transition through unknown.

### EV charger gateway connectivity

Each EV charger has a diagnostic **Gateway connectivity** binary sensor. It uses
existing Enphase summary reads; it makes no extra requests or reconnection attempts.
The sensor shows the local connectivity Enphase reports in its charger summary.
Missing or contradictory gateway data and failed summary reads show **Unknown**.

Attributes show the number of reported gateways, the number with observed status
code `0`, the latest connection event, and separate cloud-receipt and charger-report
timestamps when available. These timestamps provide context for the reported state.
Counts describe reported entries, not a configured expected inventory;
unknown status codes do not establish disconnection. No gateway identifiers,
network addresses or raw payloads are exposed by this sensor. Green Charging
operation and physical-link reliability cannot be inferred from this diagnostic
alone.

### When an entity becomes unavailable

Each reading depends on its own source. A successful cloud connection can
coexist with an unavailable battery, charger or array reading. Home Assistant
shows **Unavailable** after the reading expires. **Unknown** means the source
cannot yet supply a meaningful value, for example while calculating power from
two energy reports. Neither state means zero, off or disconnected.

| What you see | What to check |
| --- | --- |
| Battery charge, status or available energy disappears | Check **Battery Last Reported**. A battery report expires after 30 minutes. An old member can invalidate a combined reading even when another battery just reported. Independently verified live charge can remain available. A fresh battery status response can still show a fault. |
| Site or directional energy totals disappear | Cloud reports have a 30-minute validity window. Supported local totals can continue with fresh gateway samples. The integration retains the previous counter internally for continuity. |
| Array lifetime energy disappears | Each member needs a valid production total. A missing or rejected value cannot renew its 30-minute window. The production request is separate from power telemetry. |
| Microinverters stop reporting at night | Reporting checks allow 30 minutes after sunrise and account for the inventory refresh interval. Power still requires valid measurements or confirmed overnight zero production. |
| Heat pump readings disappear | Power expires 30 minutes after the earlier of sampling and retrieval. Runtime and SG Ready expire after 90 seconds. Online status expires after 15 minutes. Daily energy and its breakdown expire independently after 15 minutes or at local midnight, whichever comes first. |
| Battery Mode disappears | This setting needs its own evidence. A live gateway operating profile cannot confirm grid import or export permissions. |
| Backup History becomes unavailable | Check `battery_backup_history` in the integration diagnostics for the last error. A failed refresh preserves previously verified events. |
| Firmware updates disappear | Check the version lookup. Chargers use their own firmware details for this check. |
| Controls are greyed out | Check permissions and the relevant settings or charger status. A displayed measurement alone cannot authorise a change. |

Backup History allows fifteen minutes from the last successful read, then one
slow polling interval plus 30 seconds for the next refresh. Firmware updates
allow the same extra time after the version cache expires.
A failed read ends this allowance immediately.

On supported **Last Reported** sensors, check the attributes `data_status`
and `valid_until_utc` for the report's freshness. The timestamp stays visible
after expiry. A device report and an independent meter reading can have
different timestamps. Battery health and cycle counts retain the last known
values with `sampled_at_utc` when reported. Check **Service Status** and
**Cloud Backoff Ends** for cloud problems and retry information.

Recovery is automatic, including when a new report confirms the same value.
In automations, use `has_value()` before numeric comparisons and avoid converting
missing readings to zero.

### Cloud energy sensors

Production, Grid and Battery Power are cloud energy-derived averages over their
source-report windows. Production Power uses the same lifetime-energy feed as
Site Solar Production. These readings can lag local gateway power; batched cloud
updates can produce spikes even when daily energy totals agree.

The separate cloud power reading in diagnostics is cached for five minutes.
This cache does not change how often Production Power updates. When MQTT
provides usable power readings, the integration skips this diagnostic request.

**Cloud Reachable** can turn on before individual readings recover. After a
first connection error or timeout, the integration retries affected site energy,
battery, tariff and inverter reads on the next eligible poll after 30 seconds.
Your polling interval still applies. For example, with five-minute polling,
the retry normally runs at the next five-minute poll. Repeated failures and
longer waits requested by Enphase can delay recovery.
Power sensors need fresh source reports before they can resume updating.

Enable **Use 15-minute Power Average** under **Configure → Polling** to smooth
Production, Grid and Battery Power over a rolling 15-minute window. Consumption
Power uses matching windows for its power balance and smooths its energy fallback.
The option defaults to off, preserving the previous calculations. Smoothing makes
readings respond more slowly. During startup, averages use the available history
and expose the actual window in `last_window_seconds`. Changing the option reloads
the integration and starts a new calculation history. Other power sensors and
energy counters are unchanged.

If the grid meters stop advancing while other meters show demand for grid
power, Grid Power shows **Unknown**. Consumption Power also shows **Unknown**
if its only available estimate is zero. When imports catch up, the integration
spreads the increase over the observed delay, including when averaging is on.
This is an estimate of past usage. The meters cannot show exactly when the
power was used during the delay.

### Local battery overrides

Enable **Local gateway access** and **Local battery control (experimental)**
under **Configure → Features → Advanced Features**. Supported gateways can
offer manual modes in **System Profile** without an IQ System Controller.
Select **Local · Release override** to return to the saved Enphase profile.

Review automations before enabling this option. **Charge Battery From Grid**
now starts or releases an immediate charging override. If Enlighten omits
the grid mode, local charging still requires fresh settings, grid charging
enabled in Enlighten and explicit gateway permission. An import restriction
blocks charging. [See permissions and troubleshooting](docs/architecture.md#local-iq-battery-control).

### Timed battery overrides

Use [Start timed battery override](docs/architecture.md#timed-battery-overrides-and-charge-targets)
to charge from the grid, prevent discharge or discharge to the home for up to
24 hours. Add a target percentage to end charging or discharging early.
Enable **Local gateway access** and **Local battery control (experimental)**
on a site with an IQ System Controller. Use **System Profile** to release early.
Home Assistant runs the timer, so connectivity loss can delay release.

### Local grid and backup monitoring

With **Local gateway access** and a supported IQ System Controller, open
**Grid Mode** to see the mains relay, its commanded position and the reported
battery and solar modes. The relay updates every 30 seconds, or every 5 seconds
during Live Power. An open relay immediately shows **Off Grid**. Check
`backup_status` before treating that change as a backup event.

- `unconfirmed` means the relay opened and the integration is waiting for
  repeated readings and a matching off-grid operating mode.
- `active` adds the first observed time, elapsed seconds and `off_grid_cause`.
  The cause stays `unknown` without supporting evidence. A fresh Enlighten
  outage report can confirm `utility_outage`. A recent Home Assistant disconnect
  command, an open commanded position and a fresh negative outage report
  together indicate `user_commanded`.
- `confirming_reconnection` means the relay has closed once. A second closed
  reading returns the status to `on_grid` and records the observed duration.

During backup, fresh local readings show solar output, home load, battery
discharge and stored energy. **Battery Available Energy** also shows the
reserved energy when reported. `estimated_backup_minutes` projects time to
empty from recent net battery discharge. It includes energy reserved for
backup. Changing loads, sunlight, shutdown limits and losses affect actual
runtime. The estimate disappears when discharge is low or readings expire.

**Backup History** retains up to 64 completed local intervals across
Home Assistant restarts. Overlapping Enlighten records take priority.
During a cloud outage, `history_partial` indicates incomplete coverage and
`local_observed_intervals` counts retained observations. Recent queries
without a matching observation can still be unavailable. An interruption
during backup leaves a gap. Check **Grid Mode** for the current relay state.

### Local monitoring during an Enlighten outage

With **Local gateway access** enabled, a paired gateway can continue to supply
fresh power, meter, battery, grid, connectivity and microinverter readings
during temporary cloud failures. Look for `local_monitoring_only: true` on
**Service Status** and on **Connectivity** when local health data is available.
Cloud settings expire independently. Local export and battery commands wait
for cloud verification to recover. A timed override may therefore remain
active past its target or end time. Check the gateway if this occurs.

After a successful online check, supported single-gateway sites can also
restart Home Assistant during a network outage. This requires the existing
discovery snapshot, the same paired gateway and a valid owner credential.
The integration stores an encrypted copy of that credential in private
Home Assistant storage. Protect backups and the configuration directory,
which also contain the session needed to decrypt it. Disabling local access
removes the cache. Initial pairing, renewal and reauthentication still
require Enlighten. Expired readings become unavailable as usual.

### Local power monitoring

Enable **Configure → Features → Advanced Features → Local gateway access**
on a trusted network. On supported sites the integration automatically pairs
with the IQ Gateway and updates the existing power sensors every 30 seconds,
or every 5 seconds during a Live Power session. Export Limit Controls can stay
off. The Live Power card shows
**Local gateway** and the sensors report `source: local_gateway`.

The gateway supplies solar and grid power. On IQ Battery sites the integration
also reads battery power and aggregate charge, then calculates household
consumption from the power balance. Charge refreshes on the first power sample
after its 30-second cache expires or the battery roster changes.

On IQ Battery sites, the same option updates **Battery Available Energy**,
**Battery Last Reported**, and each battery’s charge and operating status.
The integration checks battery inventory every 30 seconds. Individual
charge and power follow the power polling interval. Battery reports can
arrive several minutes apart, so the last report time may stay unchanged
across polls. Local readings show `source: local_gateway`. If the gateway
report is missing, stale or older than Enlighten, the sensor falls back
to the cloud. Available power, individual battery health and cycle counts
continue to use Enlighten.

When the cloud battery inventory is rate-limited at startup, a paired gateway
can use previously discovered battery identities to resume individual charge
and status readings. If health or cycle count is missing at startup, the
sensor checks the last 32 Recorder state changes for the same entity and
uses a valid reading less than seven days old from its current registration.
Historical readings show `source: recorder` and `recorded_at_utc`, expire
after seven days and do not contribute new measurement statistics. Current
cloud values take precedence. Without suitable history these diagnostics
stay unavailable.

The charge-from-grid schedule status can show **Active** or **Pending**
from a fresh, successful schedule read even when editing is locked.
This diagnostic does not grant permission to edit the schedule.

With **Local gateway access**, check these existing attributes on supported
IQ Battery systems.

- Each battery's **Status** can show temperature and maximum cell temperature
  in °C, DC switch state, grid and operating modes, administrative state
  and rated power in watts.
- **Battery Overall Status** adds a `local_gateway` section with total
  rated watts, aggregate state of health (%), permission to charge from
  the grid and the forced discharge flag. These flags describe the gateway
  scheduler. When reported, `acb_current_mode` is the executing mode code
  and `acb_debug_mode` is the override code (−1 means released). Both
  are available without enabling local battery control. With local battery
  control enabled, both codes follow the control's scheduler readback
  immediately after a command. A failed readback hides the codes until
  the scheduler responds again. The saved system
  profile still comes from Enlighten. **Battery Power** shows actual flow.
  When Enlighten supplies no aggregate status, fresh reports from every
  battery can supply a display-only status marked `source: local_gateway`.
  A fault LED reports **Error**. **Normal** requires recognized non-fault
  LEDs on every battery and no conflicting cloud fault or warning.
  This fallback does not authorize battery controls.
- **Battery Overall Charge** shows PowerMatch status and the number of
  running and total battery microinverters in `power_match`. When the local
  reading is missing, `power_match_source` identifies a fresh MQTT fallback.

The ratings describe installed equipment. Use **Battery Available Power**
for Enlighten’s available kW. Neither the ratings nor the number of running
microinverters establishes a dynamic charge or discharge limit.

The existing **Production Meter** and **Consumption Meter** diagnostics on
IQ Gateway also use Local Gateway Access. Enable these optional entities
to see meter health, status flags, last report time and phase configuration.
The Consumption Meter measures net grid exchange. Its readings can differ
from household consumption.

Open the entity attributes and look for `source: local_gateway` and
`phase_measurements`. Each valid channel shows voltage, current, frequency,
active power, apparent power, reactive power and power factor. Inconsistent
power factors show as unknown. Channel values can differ from site totals
during load changes. If local readings fail or expire, the entities return
to cloud status and local measurements disappear.

The optional **System Controller** and **Dry Contacts** diagnostics also
use Local gateway access. The integration checks enabled diagnostics
every 30 seconds, reusing recent battery inventory where available.
System Controller reports connectivity, device status flags, the last
device report, grid mode, mains relay position and available DER relay
codes. Unknown status flags leave the Enlighten health label in place.

For assigned loads, open **Dry Contacts** and inspect `contacts`. A unique
terminal match adds `source: local_gateway`, `relay_state` and available
settings such as control mode, priority, grid actions and override flags.
An open relay alone cannot tell you whether a load is powered. Unassigned
terminals do not create entities. Missing, stale or ambiguous readings
fall back to Enlighten. Both diagnostics are read-only.

With **Local gateway access** enabled, IQ Microinverters can also use local
readings for individual and array power, Active Microinverters, Connectivity
Status and Last Reported. The integration checks once a minute, including
during Live Power. Panels report at different times, often several minutes
apart. Array power adds the latest reading from each member and may differ
from the site production meter. Individual power sensors remain optional.
Microinverter and array lifetime energy continue to use Enlighten.
The [`panel_energy` attribute](docs/architecture.md#panel-energy-and-yield)
on power sensors shows daily energy, observed peaks and same-array comparisons
during daylight. It also shows AC and DC voltage, DC current, AC frequency
and microinverter temperature. When the array is producing enough power,
you can compare each reading with the array median. Individual power sensors
use the same local readings in their existing telemetry attributes.
If the gateway inventory request times out, fresh panel readings remain
visible with `communication_unknown` status. Comparisons pause until
communication can be verified again.
The low-yield flag requires seven complete days with export
limiting confirmed off.

Sites with a generator or a legacy AC Battery use fallback sources when
household power is required.
If a complete reading is unavailable, the sensors use a current MQTT sample
when available or return to their normal cloud estimates. Control inputs
keep their existing sources.

The same samples update existing lifetime energy sensors after the first
cloud total. Solar production, grid import and grid export use changes in
gateway meter counters. Household consumption and battery charge and discharge
are estimates calculated from power over time. The attribute
`local_energy_estimated` distinguishes these estimates from metered energy
while `source` is `local_gateway`.

During a gap, the integration holds any higher local total until Enlighten
catches up. The same meter can recover measured energy across gaps of up to
30 minutes. Power estimates skip restarts, failed reads and gaps longer
than two polling intervals.
After the cloud reading expires, a sensor needs fresh local samples or a
new cloud report to become available again.

On sites with an IQ System Controller, the existing **Grid Mode** sensor
also reads the mains relay locally on the same 30-second or 5-second schedule.
It falls back to MQTT or cloud status if the local reading fails or expires.
An open relay indicates off-grid operation, which can also be intentional.

See [local power requirements and fallback](docs/architecture.md#local-instantaneous-power).

### Live Power

On supported IQ Gateway sites, turn on **Live Power** to stream Production
Power. Sites without batteries also show Consumption Power and Grid Power
when those meters are available. Battery sites require all five readings,
including Battery Power and Battery Overall Charge. Keep the corresponding
sensors enabled. The switch turns itself off after up to 15 minutes or when
the session ends. If MQTT is silent, fresh readings from the same local
gateway keep the session active. When neither source supplies fresh power,
the switch turns off. For troubleshooting, see
[local power diagnostics](docs/architecture.md#local-power-diagnostics).

Turn on **Enable MQTT Readings** under **Configure → Polling** to update the
site sensors from one MQTT frame at the active polling interval between live
sessions. Fresh local power readings take precedence over MQTT.
MQTT follows the configured fast or slow interval as the integration
switches between them. Site-only samples can share a connection for up to
15 minutes when Enphase allows it. This option is off by default. MQTT readings are
instantaneous. The cloud power calculation and its averaging setting apply when
the sensors fall back to polling. Energy totals, control inputs, and grid
operations continue to use their existing data sources.

On supported IQ EV Chargers, the existing **Power** sensor also uses measured
charging watts during Live Power and when scheduled MQTT samples an active
charger. The charger sends its own readings, so its timestamp can differ from
the site sensors. The sensor uses its energy-based estimate when fresh
charger readings are unavailable.

If Enphase rate-limits MQTT, scheduled readings wait for the requested
delay or two minutes if Enphase gives no delay. A charger rate limit
pauses charger requests during both scheduled readings and Live Power.
Site readings can continue. If two combined attempts return no readings
but site-only requests succeed, scheduled readings use site data alone
for five minutes before trying the chargers again.

Without a fresh local relay reading, **Grid Mode** uses the shared MQTT
relay state when available, then falls back to the dedicated cloud reading.
During an on-demand Live Power session, routine cloud relay requests wait
until the session ends because they use the same stream.
A dedicated relay read still takes priority when needed to confirm a grid
change.

When the gateway reports them, **Battery Mode** shows the operating mode in
`gateway_battery_mode` and **Grid Mode** shows the generator relay in
`generator_relay_status`. These attributes expire with the MQTT reading.
They leave the configured System Profile and grid permissions unchanged.

To add the bundled **Enphase Live Power** dashboard card, register
`/enphase_energy/live-power-card.js` as a **JavaScript module** under
**Settings → Dashboards → Resources**. Then edit your dashboard, choose
**Add card → Enphase Live Power**, and select the site's **Live Power** switch.
The card follows the available site sensors and shows their current source.
Tap **Profile** to choose from the site's available system profiles, even when
Live Power is stopped. If the effective profile differs from the selection,
the card shows both. It displays the requested profile while confirmation
is pending and disables further changes until the request finishes. If the
System Profile select entity is unavailable, the card shows the read-only
profile sensor when available.

Small nonzero readings below 50 W appear in whole watts, with values below
1 W shown as `<1 W`. Coloured arrows connect each active source to the active
destinations. The meters report totals, so the diagram does not show how
much each source contributes to each destination.
[Live Power behavior and diagnostics](docs/api/live_status_trial.md)


<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/cloud-sensors-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/cloud-sensors-light.png">
    <img src="docs/images/cloud-sensors-light.png" alt="Cloud sensors: battery, consumption, grid and production power, site energy totals, EV charging, and system event history" width="320">
  </picture>
</p>

</details>

## Get started

Already using **Enphase Energy**? The integration has a new name and icon. Keep your existing setup and entity IDs.

<!-- ha-marketplace:exclude-start -->

1. <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=barneyonline&amp;repository=ha-energy-manager-for-enphase&amp;category=integration"><img src="https://my.home-assistant.io/badges/marketplace_repository.svg" alt="Open Energy Manager for Enphase in Home Assistant Marketplace"></a>
2. Select **Install** to open the integration setup.

Enter your Home Assistant URL if prompted by the link.

<!-- ha-marketplace:exclude-end -->

Sign in with your Enlighten credentials. MFA is supported.

Requires **Home Assistant 2026.12.0+** (Python 3.14+).

See the [Wiki](https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki) for installation, setup and troubleshooting.

<details>
<summary>Supported devices and features</summary>

### Supported device categories

- IQ Gateway / System Controller entities and controls
- IQ Battery telemetry and BatteryConfig controls (where supported)
- IQ EV Charger controls and session telemetry
  - [Query historical charging sessions and prepare reimbursement reports](docs/charging-reports.md)
- IQ Microinverter connectivity, inventory, lifetime production, and optional installer-level parameter telemetry
- Site and cloud energy telemetry (including supported HEMS channels such as Heat Pump and Water Heater lifetime energy)

</details>

<details>
<summary>Migrating from Enphase Envoy</summary>

Users migrating from the core Enphase Envoy integration can preserve compatible Energy-dashboard history with the [Envoy History Migration](https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki/Envoy-History-Migration) assistant. Create a full Home Assistant backup first.

</details>

[![Tests](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-energy-manager-for-enphase/tests.yml?branch=main&label=tests)](https://github.com/barneyonline/ha-energy-manager-for-enphase/actions/workflows/tests.yml)
[![codecov](https://codecov.io/gh/barneyonline/ha-energy-manager-for-enphase/graph/badge.svg?token=ichJ6LKzFK)](https://codecov.io/gh/barneyonline/ha-energy-manager-for-enphase)
[![Hassfest](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-energy-manager-for-enphase/hassfest.yml?branch=main&label=hassfest)](https://github.com/barneyonline/ha-energy-manager-for-enphase/actions/workflows/hassfest.yml)
[![Quality Scale](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fbarneyonline%2Fha-energy-manager-for-enphase%2Fmain%2Fcustom_components%2Fenphase_ev%2Fmanifest.json&query=%24.quality_scale&label=quality%20scale&cacheSeconds=3600)](https://developers.home-assistant.io/docs/integration_quality_scale_index)
[![Stars](https://img.shields.io/github/stars/barneyonline/ha-energy-manager-for-enphase)](https://github.com/barneyonline/ha-energy-manager-for-enphase/stargazers)
[![License](https://img.shields.io/github/license/barneyonline/ha-energy-manager-for-enphase)](LICENSE)
[![Open Issues](https://img.shields.io/github/issues/barneyonline/ha-energy-manager-for-enphase)](https://github.com/barneyonline/ha-energy-manager-for-enphase/issues)
![Development Status](https://img.shields.io/badge/development-active-success?style=flat-square)
