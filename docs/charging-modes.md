# Reading IQ EV Charger modes

Use the **Charge Mode** selector to choose a strategy. Use the **Charge Mode**
sensor to inspect what Home Assistant knows about that choice and the charger's
operation. For actual charging, check the **Charging** binary sensor (`on`).
A vehicle can be idle, suspended or unplugged with a strategy still selected.
The Charging switch can reflect intent even when the vehicle has paused.

Manual and Scheduled are standard options. Check the dropdown for this
charger's solar choices. Older chargers may lack Smart. Green is the default
when there is no solar choice information or other hint. Hidden entries do
not advertise choices, though a current or pending value can still appear.
A temporary preference endpoint failure disables the affected selector
until Enphase confirms a mode for that charger. Green Charging settings
and other chargers recover independently. After a cached reload the
selector also needs fresh preference evidence for that charger.

## Smart selected, Green reported

A contributor with a standalone IQ EV Charger 2 reported this combination
when a window became active in [#1157](https://github.com/barneyonline/ha-energy-manager-for-enphase/discussions/1157).

```yaml
preferred_mode: SMART_CHARGING
effective_mode: GREEN_CHARGING
schedule_type: smartcharging
```

With Smart confirmed, the English selector shows **Smart** and the sensor
state is `SMART_CHARGING`. The operating value is Green. The type identifies
a Smart window. Check `schedule_status` separately for activity. These readings
can coexist without a pending request or fault. Leave the setting alone if
Smart is what you want. Reapplying it whenever the values differ can create
a control loop. The readings cannot explain why Enphase chose Green, whether
power is flowing or which energy source it uses. [#1170](https://github.com/barneyonline/ha-energy-manager-for-enphase/discussions/1170)
tracks that investigation.

## What changes after a selection?

1. While a selection is pending the dropdown normally shows the requested option.
   The sensor state prioritizes the latest accepted preference observation
   (newer explicit charger preference or valid scheduler readback), then
   retained control data when applicable, then the snapshot's preferred
   or, failing that, effective mode. It can differ from either attribute.
2. A matching fresh scheduler read confirms the preference, even if operation
   changes later or stays different. Acceptance alone is insufficient. A
   failed or cancelled submission clears the request without promoting it.
   If follow-up fails after acceptance the dropdown can revert while
   confirmation is still pending.
3. Check **Update Status** on the same charger, under `updates.charge_mode`.
   After ten minutes without confirmation the status can become `unconfirmed`
   and the dropdown returns to its resolved value. The request can remain
   visible until matching readback or a later admitted request replaces it.
   Wait while `pending`. Check the app and refresh history before retrying.

Changes in the Enphase App appear through cloud refreshes. The scheduler
preference cache lasts five minutes and can renew early in anticipation of
the next poll. Explicit preference fields in status can avoid a lookup.
Confirmation accelerates reads for up to ten minutes, subject to each charger’s
preference retry deadline. Delays, failed reads and different sample times can leave the last
value, a fallback or no value. There is no fixed app-to-display delay.
The same rules apply with and without an IQ Gateway.

## Charge Mode sensor attributes

Examples illustrate individual fields. A missing value can appear as `null`.
Check entity availability first. An unavailable entity may lack attributes.

| Attribute | Meaning | Source | Example | Availability or fallback | Automation use |
| --- | --- | --- | --- | --- | --- |
| `requested_mode` | Outstanding local intent | Charger command tracking | `SMART_CHARGING` | Null without a tracked request, can survive timeout | Pair with Update Status |
| `preference_readback_stale` | Preference confirmation is unavailable | Failed preference request | `true` | Present only during recovery | Wait for the selector to recover |
| `last_confirmed_mode` | Last confirmed scheduler preference | Earlier readback | `MANUAL_CHARGING` | Only during recovery, null without a cached reading | Historical reference only |
| `preferred_mode` | Resolved strategy | Scheduler response or cache | `SMART_CHARGING` | Can use a Green window hint, cached mode or single-charger profile, otherwise null | Check configured strategy with fallback caveat |
| `effective_mode` | Operating value | Charger status mode, then embedded mode fields | `GREEN_CHARGING` | Can copy preference or infer `IMMEDIATE` / `IDLE` from charging state | Observe changes, avoid inferring power |
| `charge_mode_supported` | General mode capability | Resolved preference or embedded mode/window evidence | `true` | Falls back to feature flag, then null | Check selector options for specific support |
| `schedule_status` | Window status | Status `sch_d.status` | `1` | Raw, null if absent | Test for a known active code |
| `schedule_type` | Window label | First `sch_d.info` type | `smartcharging` | Raw status if type is empty or missing, possibly null | Match label and status together |
| `schedule_slot_id` | Window identifier | Info `id` | `"42"` | Text or null | Correlate observations |
| `schedule_start` | Start boundary | Info `startTime` | `1770591600` | Raw or null, Unix seconds in captured Green example | Validate format before converting |
| `schedule_end` | End boundary | Info `endTime` | `1771196400` | Same as start | Display reported boundary |
| `schedule_days` | Day codes | Info `days` | `[1, 3, 5]` | Parsed integers or null if none usable | Preserve codes unless mapping verified |
| `schedule_reminder_enabled` | Reminder flag | Info `remindFlag`, then `reminderEnabled` | `true` | Boolean or null | Check explicitly for true |
| `schedule_reminder_minutes` | Reminder minutes | Info `remindTime` | `15` | Integer or null | Use with enabled flag |
| `amp_control_applies_in_modes` | Direct current modes | Fixed sensor list | `[MANUAL_CHARGING, SCHEDULED_CHARGING, IMMEDIATE]` | Static even when controls unavailable | Identify candidate modes |
| `amp_control_applicable` | No automatic mode managing current | Resolved control mode | `false` | Can be true with unknown mode | Also check mode and number |
| `amp_control_managed_by_mode` | Automatic manager | Same resolution | `SMART_CHARGING` | Smart or Green mode code, otherwise null | Explain automatic management |

The status summary uses the first entry or a single object. It does not
enumerate the scheduler editor's saved `CUSTOM` slots. An enabled slot alone
cannot establish an active window. Treat absent or unfamiliar status as
unknown. The example below uses status `1` from a captured Green window
with the contributor's Smart label. A matching Smart status payload still
needs verification. A type may still be present for an inactive window. See also
[Smart Charging goal fields](smart-charging-goals.md).

**Charging Amps** can remain visible in Smart or Green. **Set Amps** can be unknown.
A stored setpoint
does not override automatic current management. Manual on supported non-Gen1
chargers writes the persistent default directly. If you switch charging on
while that change awaits confirmation, Start includes the accepted amps
on chargers that support a session limit. If a session limit is unavailable,
Start is blocked while the change is pending. Retry after Enphase confirms
the new default. The session path can store
a value for the next start and restart an active session when applicable.
Scheduled timing stays with Enphase. `IMMEDIATE` is an operating value,
not a selector option. Capability, fresh status, limits and command guards
still apply.

## Read-only examples

Replace the garage IDs with yours. Each test below returns true only with
positive evidence. False can also mean missing data. The two mode attributes
do not expose their provenance, so even a match can reflect fallback data.

```jinja
{% set m = 'sensor.garage_charge_mode' %}
{% set p = state_attr(m, 'preferred_mode') %}
{% set e = state_attr(m, 'effective_mode') %}
{% set u = 'sensor.garage_update_status' %}
{% set updates = state_attr(u, 'updates') or {} %}
{% set change = updates.get('charge_mode') or {} %}
Smart preference: {{ has_value(m) and p == 'SMART_CHARGING' }}
Green operation: {{ has_value(m) and e == 'GREEN_CHARGING' }}
Different: {{ has_value(m) and p is not none and e is not none and p != e }}
Active Smart window: {{ has_value(m) and state_attr(m, 'schedule_status') == 1
  and state_attr(m, 'schedule_type') == 'smartcharging' }}
Mode pending: {{ has_value(u) and change.get('status') == 'pending' }}
Manual current candidate: {{ has_value(m) and has_value('number.garage_charging_amps')
  and state_attr(m, 'amp_control_applicable') is true
  and states(m) in (state_attr(m, 'amp_control_applies_in_modes') or [])
  and has_value(u) and change.get('status') not in ['pending', 'unconfirmed'] }}
```

This automation updates one notification when all three checks become true,
including after recovery or a preference change during a window. Adjacent
windows with no change in the result will not trigger it again. It never
changes the mode.

```yaml
alias: Garage Smart Charging window
triggers:
  - trigger: template
    value_template: >-
      {% set m = 'sensor.garage_charge_mode' %}
      {{ has_value(m) and state_attr(m, 'preferred_mode') == 'SMART_CHARGING'
         and state_attr(m, 'schedule_status') == 1
         and state_attr(m, 'schedule_type') == 'smartcharging' }}
actions:
  - action: persistent_notification.create
    data:
      notification_id: garage_smart_window
      message: Enphase reports a Smart window. Check Charging for vehicle activity.
```
