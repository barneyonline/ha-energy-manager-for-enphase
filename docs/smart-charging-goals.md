# Smart Charging goals on the Charge Mode sensor

The **Charge Mode** select lists available choices and can show a pending request.
On the IQ EV Charger **Charge Mode** sensor, `requested_mode` records an outstanding
[mode request](charging-modes.md) that can outlast pending status.
`preferred_mode` gives the resolved preference and `effective_mode`
describes operation. For example, Smart can be preferred while Green is effective.
None of these values establishes whether a goal exists.

| Sensor attribute | How to read it |
| --- | --- |
| `smart_charging_default_goal_added` | `true` means Enphase reports a default goal added. `false` means it reports no default goal added. This says nothing about other goals. |
| `smart_charging_goals_enabled` | The number Enphase returned. Preserve zero. The meaning is unconfirmed, so avoid treating it as a count or an on/off switch. |

Both attributes can appear with any selected mode on standalone chargers and
sites with an IQ Gateway. Either can be `null` on older chargers or whenever
Enphase omits it or returns an invalid value. A successful preference read
replaces both values. After a failed read, the last values remain usable for
up to five minutes from the original request. Expiry is reflected on the next
publication. Status alone can supply the mode without refreshing these fields.
The integration makes no extra requests. Manage goals in the Enphase app.

Replace `sensor.garage_charge_mode` with your sensor ID. This template keeps an
unavailable reading distinct from an explicit negative answer.

```jinja
{% set charger = 'sensor.garage_charge_mode' %}
{% set added = state_attr(charger, 'smart_charging_default_goal_added') %}
{% if not has_value(charger) or added is none %}
  Unknown
{% elif added is true %}
  Default goal added
{% else %}
  No default goal added
{% endif %}
```

This automation reminds you in the evening only when Enphase explicitly
reports no default goal. Missing data and unavailable sensors skip the reminder.

```yaml
alias: Check the garage charging goal
triggers:
  - trigger: time
    at: "20:00:00"
conditions:
  - condition: template
    value_template: >-
      {{ has_value('sensor.garage_charge_mode') and
         state_attr('sensor.garage_charge_mode', 'smart_charging_default_goal_added') is false }}
actions:
  - action: persistent_notification.create
    data:
      title: Garage charger
      message: Enphase reports no default charging goal. Check the Enphase app.
```
