# Synchronise electricity prices from Home Assistant to Enphase

Keep a fixed price in a helper or use a provider sensor that reports a published
tariff change. Home Assistant can copy that price to an existing Enphase plan
without a provider-specific integration in Energy Manager for Enphase. The
sensor supplies the price. The Enphase configuration determines where and
when that price applies. This is one-way and changes the site plan.

Start with a [manual import](#1-set-a-flat-import-rate) or
[export](#2-set-an-export-credit) edit and [verify it](#8-verify-a-change).
Then choose [import](#3-copy-an-import-sensor-in-cents-per-kwh),
[export](#4-copy-an-export-credit-in-currency-per-kwh),
[both](#5-copy-both-prices-together), [one time-of-use period](#6-change-one-time-of-use-period)
or a [helper](#7-maintain-a-fixed-price-with-a-helper).
See the [action reference](#action-reference) before changing a plan structure.

## Find your rates

1. Use a Home Assistant administrator account and a connected Enphase account
   authorised to change that site's tariff. Check the plan in Enphase and
   record its prices, currency, periods and billing details before editing.
   Enphase decides whether to accept a write.
2. Under **Settings → Devices & services**, open the integration and the
   correct site's **IQ Gateway**, or **Enphase Cloud** if no gateway owns
   the controls. Look for **Update Status** on that same device. Under
   **Options → Features → Device Features**, **Enable Pricing Edits** (on by
   default) exposes the editable numbers. Turning it off blocks direct number
   edits and removes those targets. The administrator action remains registered
   for deliberate updates, including billing and structure changes.
3. In **Developer Tools → States**, inspect **Current Import Rate** and
   **Current Export Rate**. When a current rate is available, look at
   `active_rate_name`, `configured_rates` and `last_refresh_utc`. The state
   follows the site clock. It can be unavailable for gaps, overlapping
   schedules or ambiguous tiers. Check **Next Billing Date** for cycle details.
4. Find the corresponding **number** under Configuration. Match its
   `season_id`, days, times, period type or tier and `tariff_locator.branch`
   (inside the locator attribute). **purchase** means import from the grid,
   **buyback** means export to it. Use this number for comparison and editing,
   even when the period is inactive. A season's off-peak baseline and a named
   off-peak period can be separate values. Recheck IDs after any plan change.

## Check the units

Supply the plan's currency per kWh as a plain number. Compare the bill and
Enphase plan with the source's `unit_of_measurement` and the target's
`currency` attribute. A currency symbol can be ambiguous. The displayed unit
prefers Home Assistant's currency and does no conversion. Stop if currencies
differ or units are unclear.

| Source | Calculation | Value to send |
| --- | --- | --- |
| 0.30 AUD/kWh | Already per kWh | 0.30 |
| 30 Australian cents/kWh | Divide by 100 | 0.30 |
| 5 Australian cents/kWh | Divide by 100 | 0.05 |
| 250 AUD/MWh | Divide by 1,000 | 0.25 |

For example 3 with AUD/MWh, replace `c/kWh` with `AUD/MWh` and `/ 100` with
`/ 1000`. Use your currency's actual subdivision. For the reverse calculation,
multiply dollars by 100 to get cents. Four decimals match the number step
(0.0001). The examples round both sides before comparing. Adjust precision
consistently if required. A tiny positive value can round to zero. Never
substitute zero for missing data or clamp a negative price to zero.

## 1. Set a flat import rate

In **Developer Tools → Actions**, switch to YAML. Replace the entity ID with the
existing import number. This sets the price you pay to 0.30 per kWh. Check that
number and the same plan in Enphase after readback (example 8).

```yaml
action: enphase_ev.update_tariff
target:
  entity_id: number.iq_gateway_import_rate_flat
data:
  rate: 0.30
```

## 2. Set an export credit

Use the export number for energy you sell. This sets a credit of 0.05 per kWh.
Use 0 only for a real zero credit. Skip a charge for exporting.

```yaml
action: enphase_ev.update_tariff
data:
  export_rate_entity: number.iq_gateway_export_rate_flat
  export_rate: 0.05
```

## Before enabling an automation

Paste **one** complete automation into the YAML editor for a new automation.
Replace every occurrence of each ID, including the owning device's Update Status.
Match the exact source unit string, divisor and Enphase currency attribute to
your verified plan. These examples expect an AUD tariff with one flat period
per direction. If Enphase returns `$`, verify which dollar it represents before
adapting the currency check. Test the manual action first.

Only source state changes trigger automatic writes. The trigger ignores attribute-only
changes and waits two minutes per source. A restart or reload resets
that timer. The automation reads the latest prices when it runs and skips
missing data or a non-idle status (even for another control). It does not retry
on destination recovery. After startup, a skipped change or an outage, verify
fresh values on both sides and use **Run actions** once if needed. The checks
are inside the actions so they still run manually.

Single mode drops overlapping runs. Avoid competing writers, including a second
automation for the same site. There is no atomic check across systems. For two
sources, one timer may fire while the other price is still settling. Use a
provider's stable published prices, never the Enphase readback as the source.

## 3. Copy an import sensor in cents per kWh

```yaml
alias: Copy retail import price to Enphase
mode: single
triggers:
  - trigger: state
    entity_id:
      - sensor.retail_import_price
    to: null
    for: "00:02:00"
actions:
  - variables:
      import_price: >-
        {% set raw = states('sensor.retail_import_price') %}
        {{ ((raw | float) / 100) | round(4)
           if is_number(raw) and raw | float >= 0 else none }}
  - condition: template
    value_template: >-
      {{ is_state('sensor.iq_gateway_update_status', 'idle')
         and import_price is number
         and state_attr('sensor.retail_import_price', 'unit_of_measurement') == 'c/kWh'
         and is_number(states('number.iq_gateway_import_rate_flat'))
         and state_attr('number.iq_gateway_import_rate_flat', 'currency') == 'AUD'
         and state_attr('number.iq_gateway_import_rate_flat', 'rate_structure') == 'Flat'
         and (state_attr('number.iq_gateway_import_rate_flat', 'tariff_locator') or {}).get('branch') == 'purchase'
         and (import_price != states('number.iq_gateway_import_rate_flat') | float | round(4)) }}
  - action: enphase_ev.update_tariff
    data:
      import_rate_entity: number.iq_gateway_import_rate_flat
      import_rate: "{{ import_price }}"
```

## 4. Copy an export credit in currency per kWh

This sensor reports credits as positive. If your provider documents negative
credits and positive charges, change **both** the export guard to
`raw | float <= 0` and the calculation to `(0 - (raw | float)) | round(4)`.
Check this convention against a bill first. Never use absolute value. A
genuinely negative price (you pay to export) cannot be copied.

```yaml
alias: Copy feed-in credit to Enphase
mode: single
triggers:
  - trigger: state
    entity_id:
      - sensor.retail_export_credit
    to: null
    for: "00:02:00"
actions:
  - variables:
      export_price: >-
        {% set raw = states('sensor.retail_export_credit') %}
        {{ ((raw | float)) | round(4)
           if is_number(raw) and raw | float >= 0 else none }}
  - condition: template
    value_template: >-
      {{ is_state('sensor.iq_gateway_update_status', 'idle')
         and export_price is number
         and state_attr('sensor.retail_export_credit', 'unit_of_measurement') == 'AUD/kWh'
         and is_number(states('number.iq_gateway_export_rate_flat'))
         and state_attr('number.iq_gateway_export_rate_flat', 'currency') == 'AUD'
         and state_attr('number.iq_gateway_export_rate_flat', 'rate_structure') == 'Flat'
         and (state_attr('number.iq_gateway_export_rate_flat', 'tariff_locator') or {}).get('branch') == 'buyback'
         and (export_price != states('number.iq_gateway_export_rate_flat') | float | round(4)) }}
  - action: enphase_ev.update_tariff
    data:
      export_rate_entity: number.iq_gateway_export_rate_flat
      export_rate: "{{ export_price }}"
```

## 5. Copy both prices together

Use this instead of separate automations. If either price is invalid the whole
run stops. When either rounded price changes, the action submits both in one
tariff PUT, preserving unrelated fields. Use only when both prices are
authoritative at four decimals, since both are written even if one matches
after rounding. With only one editable direction, use its single example.

```yaml
alias: Copy both retail prices to Enphase
mode: single
triggers:
  - trigger: state
    entity_id:
      - sensor.retail_import_price
      - sensor.retail_export_credit
    to: null
    for: "00:02:00"
actions:
  - variables:
      import_price: >-
        {% set raw = states('sensor.retail_import_price') %}
        {{ ((raw | float) / 100) | round(4)
           if is_number(raw) and raw | float >= 0 else none }}
      export_price: >-
        {% set raw = states('sensor.retail_export_credit') %}
        {{ ((raw | float)) | round(4)
           if is_number(raw) and raw | float >= 0 else none }}
  - condition: template
    value_template: >-
      {{ is_state('sensor.iq_gateway_update_status', 'idle')
         and import_price is number
         and state_attr('sensor.retail_import_price', 'unit_of_measurement') == 'c/kWh'
         and is_number(states('number.iq_gateway_import_rate_flat'))
         and state_attr('number.iq_gateway_import_rate_flat', 'currency') == 'AUD'
         and state_attr('number.iq_gateway_import_rate_flat', 'rate_structure') == 'Flat'
         and (state_attr('number.iq_gateway_import_rate_flat', 'tariff_locator') or {}).get('branch') == 'purchase'
         and export_price is number
         and state_attr('sensor.retail_export_credit', 'unit_of_measurement') == 'AUD/kWh'
         and is_number(states('number.iq_gateway_export_rate_flat'))
         and state_attr('number.iq_gateway_export_rate_flat', 'currency') == 'AUD'
         and state_attr('number.iq_gateway_export_rate_flat', 'rate_structure') == 'Flat'
         and (state_attr('number.iq_gateway_export_rate_flat', 'tariff_locator') or {}).get('branch') == 'buyback'
         and (import_price != states('number.iq_gateway_import_rate_flat') | float | round(4)
              or export_price != states('number.iq_gateway_export_rate_flat') | float | round(4)) }}
  - action: enphase_ev.update_tariff
    data:
      import_rate_entity: number.iq_gateway_import_rate_flat
      import_rate: "{{ import_price }}"
      export_rate_entity: number.iq_gateway_export_rate_flat
      export_rate: "{{ export_price }}"
```

## 6. Change one time-of-use period

Find the import number for the correct season, weekdays and peak window.
This changes only its rate. Other periods, season baselines, days, times and
billing stay intact. Repeat for another distinct period only if intended.
Verify this number even outside peak hours.

```yaml
action: enphase_ev.update_tariff
data:
  import_rate_entity: number.iq_gateway_import_rate_summer_weekdays_peak
  import_rate: 0.42
```

## 7. Maintain a fixed price with a helper

Under **Settings → Devices & services → Helpers**, create a Number helper
with minimum 0, a suitable maximum, step 0.0001 and unit AUD/kWh. Set its
actual price before enabling the automation. Other dashboards and automations
can read the same helper. Restrict who can change it. Anyone who can set
this price could cause the automation to write to Enphase.

```yaml
alias: Copy my fixed electricity price to Enphase
mode: single
triggers:
  - trigger: state
    entity_id:
      - input_number.retail_import_price
    to: null
    for: "00:02:00"
actions:
  - variables:
      import_price: >-
        {% set raw = states('input_number.retail_import_price') %}
        {{ ((raw | float)) | round(4)
           if is_number(raw) and raw | float >= 0 else none }}
  - condition: template
    value_template: >-
      {{ is_state('sensor.iq_gateway_update_status', 'idle')
         and import_price is number
         and state_attr('input_number.retail_import_price', 'unit_of_measurement') == 'AUD/kWh'
         and is_number(states('number.iq_gateway_import_rate_flat'))
         and state_attr('number.iq_gateway_import_rate_flat', 'currency') == 'AUD'
         and state_attr('number.iq_gateway_import_rate_flat', 'rate_structure') == 'Flat'
         and (state_attr('number.iq_gateway_import_rate_flat', 'tariff_locator') or {}).get('branch') == 'purchase'
         and (import_price != states('number.iq_gateway_import_rate_flat') | float | round(4)) }}
  - action: enphase_ev.update_tariff
    data:
      import_rate_entity: number.iq_gateway_import_rate_flat
      import_rate: "{{ import_price }}"
```

## 8. Verify a change

After example 1, paste this into **Developer Tools → Template**. Adjust the
expected price and IDs for other examples. Check both numbers for a batch.

```jinja
{% set actual = states('number.iq_gateway_import_rate_flat') %}
{% set status = 'sensor.iq_gateway_update_status' %}
Configured price matches: {{ is_number(actual) and actual | float | round(4) == 0.30 }}
Device status: {{ states(status) }}
Tariff update: {{ (state_attr(status, 'updates') or {}).get('tariff') }}
```

An action returning without error means the handler finished. A successful
tariff PUT acknowledges submission. Neither proves that Enphase returned
the new rate. Look for a fresh matching configured value and inspect
`updates.tariff` for the request and its confirmed values. Cross-check the
same period in the Enphase app. Check the current sensor’s
`last_refresh_utc` for a new snapshot. A match that predates the request or an
`idle` device alone proves nothing about that request.

- **pending** means wait for readback. The integration requests a refresh
  and can make bounded follow-up reads. Cached data may remain visible.
- **unconfirmed** means the confirmation window expired. A change may still
  appear later. **failed** means the tracked operation failed. Check the
  remote plan and any billing changes before retrying.
- **idle** means no outstanding problem on that status sensor. A configured
  period becomes current only when the site schedule selects it.

## Action reference

`enphase_ev.update_tariff` requires at least one rate, complete billing group
or structure update. Use `target` for Home Assistant selections and `data` for
action fields. Named rate entities can identify the site for the whole call,
including a combined billing or structure change. Without rates, supply a site
selector or a target resolving to one site. Prefer an explicit matching site
for structural changes.

| Field | Purpose | Accepted type | Requirement | Example | Limits |
| --- | --- | --- | --- | --- | --- |
| `target.entity_id` | Select a rate or site | ID or list | Required for bare `rate` unless another target resolves one rate | `number.iq_gateway_import_rate_flat` | Name one configured rate for shorthand |
| `target.device_id` or advanced `data.device_id` | Select site by Enphase device | Home Assistant registry ID or list | Optional | `"0123456789abcdef0123456789abcdef"` | Device can include multiple rates |
| `target.area_id`, `target.floor_id`, `target.label_id` | Expand Home Assistant targets | ID or list | Optional | `garage` | Avoid broad selections |
| `exclude` | Remove selections | Home Assistant target mapping | Optional | `{area_id: garage}` | Cannot write an explicitly excluded rate |
| `site_id` | Select Enphase site | String | Optional | `"1234567"` | Does not identify a rate |
| `config_entry_id` | Select loaded entry | String | Optional | `"01JEXAMPLE0000000000000000"` | Prefer one selector per call |
| `rate` | Change one value | Price | With rate target or `rate_entity` | `0.30` | Either direction |
| `rate_entity` | Identify that rate directly | Entity ID | Optional with `rate` | `number.iq_gateway_import_rate_flat` | Avoid a second direct target |
| `import_rate_entity`, `import_rate` | Change purchase price | Entity ID and price | Both or neither | `number.iq_gateway_import_rate_flat`, `0.30` | Import only |
| `export_rate_entity`, `export_rate` | Change export credit | Entity ID and price | Both or neither | `number.iq_gateway_export_rate_flat`, `0.05` | Export only |
| `rates` | Batch distinct changes | List of mappings | Optional | `[{entity_id: number.iq_gateway_import_rate_flat, rate: 0.3}]` | Both keys per row, direction from locator |
| `billing_start_date` | Bill period start | ISO date | All three billing fields together | `"2026-05-01"` | Valid date |
| `billing_frequency` | Interval unit | String | Billing | `MONTH` | `MONTH` or `DAY` |
| `billing_interval_value` | Count | Whole number | Billing | `1` | 1–24 months or 1–100 days |
| `tariff_payload` | Replace full configuration | Enphase object | Optional | Complete [PUT body](api/api_spec.md#tariff-update) | Include all metadata and branches to keep |
| `purchase_tariff`, `buyback_tariff` | Replace import or export branch | Enphase object per field | Optional independently | Corresponding branch of that body | Entire branch replaced |

A price must be finite and non-negative. Ordinary rate fields coerce numeric
strings to floats and serialize up to ten decimal places. Null, malformed,
negative and non-finite rates cannot be written. Avoid YAML booleans, which
float coercion can interpret as 1 or 0.

Use only one loaded entry per batch. Native targets expand before exclusions.
Directly named entities take precedence for bare `rate`. Otherwise exactly
one eligible rate must survive expansion. A site selector can narrow the
selection. Without a native target, `config_entry_id` takes precedence over
`site_id`. Explicit rate fields identify the actual rates, with any additional
site target constraining the site. Duplicate entities, duplicate locators,
wrong directional pairs and mixed-site rates fail validation.

The router recognises registered Enphase tariff numbers and tariff rate
sensors with a top-level `tariff_locator`. A current sensor can point to
different periods over time. Avoid using it as an automation destination.
Locators use positions and identifying fields within the current plan.
Never construct one or save it for reuse. A stale selection can fail or
refer to a changed schedule. Inspect the number again after restructuring.

### Guided replacement fields

For each direction independently, use the following fields only to rebuild
a branch. A rate edit alone keeps the existing schedule.

| Field | Purpose | Accepted type | Requirement | Example | Limits |
| --- | --- | --- | --- | --- | --- |
| `configure_import_tariff`, `configure_export_tariff` | Enable guided build | Boolean | True for chosen direction | `true` | Otherwise guided fields do not build a branch |
| `import_tariff_type`, `export_tariff_type` | Pricing model | String | Required when enabled | `tou` | `flat`, `tou`, `tiered` |
| `import_variation`, `export_variation` | Day and season pattern | String | Optional | `seasonal` | Default `single`, also `weekends`, `seasonal-and-weekends` |
| `import_flat_rate`, `export_flat_rate` | All-week flat price | Price | Flat without periods | `0.25` | Ignored with period rows |
| `import_periods`, `export_periods` | Define periods | List of objects | Required for TOU, optional for flat | `[{period_id: base, rate: 0.25}]` | No tiers |
| `import_tiers`, `export_tiers` | Define bands | List of objects | Required for tiered | `[{start_value: 0, end_value: -1, rate: 0.25}]` | No period schedule |
| `import_off_peak_rate`, `export_off_peak_rate` | Season baseline | Price | Optional for tiered | `0.12` | Defaults to 0 |
| `export_plan` | Export arrangement | String | Optional for guided export | `netFit` | Default `netFit`, also `grossFit`, `nem` |

- Rows require `rate`. Group by `season_id`, `start_month` and `end_month`
  (default season, months 1–12). Periods take `day_group_id`, `days` (1 Monday
  through 7 Sunday), `period_id`, `period_type` and paired `start_time`,
  `end_time`. Use quoted clock times like `"15:30"` or whole minutes
  0–1440, start before end, or leave both blank. Reuse identical days for
  the same group. Without days, `weekday` and `weekend` select their respective
  days and other IDs default to all week.
- Tier rows take `tier_id`, `start_value` (default 0), `end_value` (default
  −1 for unbounded) and optional `off_peak_rate` on the first row per season.
  Check that bands and periods cover the intended plan. Validation cannot
  guarantee a complete, non-overlapping schedule or account support.
- Raw structures use Enphase keys. A full object needs at least one of
  `purchase` or `buyback`. Each supplied branch needs `typeId`, `typeKind`
  and non-empty `seasons` with `days[].periods[]` or `tiers` and optional
  `offPeak` for tiered pricing. See the [API shapes](api/api_spec.md#tariff-update).
- These modes are not generally mutually exclusive. A full payload replaces
  the base, branch replacements follow, then located rate edits apply to that
  result. A non-empty raw branch wins over guided input for the same direction,
  though the guided builder still runs. Avoid mixing replacement and locator
  edits. Billing is a separate POST after the tariff PUT. Failure can leave
  only the tariff applied.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Missing rates or read-only prices | Check the correct entry, Gateway and Cloud, pricing option, disabled entities, available plan data and Enphase permissions. A dated export fallback has no editable locator. Standalone IQ EV Charger availability is under [investigation #1161](https://github.com/barneyonline/ha-energy-manager-for-enphase/discussions/1161). No cause is established. |
| Invalid or ambiguous target | Select a single configured number from this installation. Check direction, locator and exclusions. Remove duplicate or conflicting selectors. |
| Wrong amount or skipped price | Check raw state, units, currency and credit sign. Skip negative import and export prices. Inspect the automation trace for the guard that stopped it. |
| Action finished but current price unchanged | Check the configured period, site time, last refresh and [confirmation](#8-verify-a-change). An inactive period need not change today's price. |
| Pending, failed or stale during an outage | Wait for recovery and normal refresh. Respect rate limits and check the Enphase app, permissions and integration logs before trying again. Do not share identifiers, credentials or raw payloads. |
| Repeated runs | Check for duplicate writers and feedback from Enphase. Use a stable source, compare at the same precision and increase the hold for noisy sensors. |

## Limits

Use these examples for infrequent plan revisions. A changing current price
does not define a future schedule. Dated export data is a read-only fallback
for the site day. Neither it nor a successful edit demonstrates native
dynamic pricing. Avoid five-, fifteen- or thirty-minute wholesale feeds.
Safe write frequency, negative prices and future intervals still need
[research #1169](https://github.com/barneyonline/ha-energy-manager-for-enphase/discussions/1169).

The scheduler notification gives no guarantee about Smart Charging, battery
dispatch, active-session costs or historical recalculation. For separate
planning around electricity prices, battery operating profiles and EV
charging schedules, see the optional [Energy Planner](https://github.com/barneyonline/ha-energy-planner).
