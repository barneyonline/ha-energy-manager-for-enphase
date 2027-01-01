# IQ EV Charger automation examples

Four complete automations for one charger. They also work without an IQ Gateway,
solar or a battery. Paste **one** at a time into the YAML editor of a new
automation and replace the example entity IDs. Find **Service Status** on the
**Enphase Cloud** device page and the other entities on your charger's device page.

| Example entity | Name on the device page |
| --- | --- |
| `switch.garage_charging` | Charging (switch) |
| `binary_sensor.garage_charging` | Charging (binary sensor) |
| `binary_sensor.garage_vehicle_connection` | Vehicle Connection |
| `sensor.garage_last_session` | Last Session |
| `sensor.enphase_cloud_service_status` | Service Status |

Cloud readings can lag by several minutes, especially on an idle charger. Do not
use these automations as overload protection. That belongs in the charger's own
load management and the electrical installation.

## Remind me to plug in

The condition needs an explicit `off`. An unknown or unavailable reading never
sends a reminder.

```yaml
alias: Garage charger plug-in reminder
triggers:
  - trigger: time
    at: "21:00:00"
conditions:
  - condition: state
    entity_id: binary_sensor.garage_vehicle_connection
    state: "off"
actions:
  - action: persistent_notification.create
    data:
      notification_id: garage_plug_in
      message: The car is not connected to the charger.
```

## Charge during a fixed window

Use **Manual** in the Charge Mode selector. Smart, Green and Scheduled already
manage charging, so two schedules would compete. The automation starts a
connected vehicle at 22:00, or when it is plugged in later, and stops it at
06:00. It uses the current limit set in **Charging Amps**.

```yaml
alias: Garage overnight charging
mode: queued
triggers:
  - trigger: time
    at: "22:00:00"
    id: start
  - trigger: state
    entity_id: binary_sensor.garage_vehicle_connection
    from: "off"
    to: "on"
    id: start
  - trigger: time
    at: "06:00:00"
    id: stop
actions:
  - choose:
      - conditions:
          - condition: trigger
            id: start
          - condition: time
            after: "22:00:00"
            before: "06:00:00"
          - condition: state
            entity_id: binary_sensor.garage_vehicle_connection
            state: "on"
          - condition: state
            entity_id: switch.garage_charging
            state: "off"
        sequence:
          - action: switch.turn_on
            target:
              entity_id: switch.garage_charging
      - conditions:
          - condition: trigger
            id: stop
          - condition: state
            entity_id: switch.garage_charging
            state:
              - "on"
              - "off"
        sequence:
          - action: switch.turn_off
            target:
              entity_id: switch.garage_charging
```

At 06:00 the automation sends Stop whenever the charging switch is available,
even if the vehicle is unplugged. A paused session can show `off` and still
resume unless stopped. If the switch is unknown or unavailable, the automation
skips the stop.

If Home Assistant is down at 22:00 or 06:00, that step is skipped. Use the
Enphase schedule instead when charging must stop without Home Assistant.

## Tell me when charging has finished

Ten minutes without charging filter out short pauses. The session energy can
still change with a later report.

```yaml
alias: Garage charging finished
triggers:
  - trigger: state
    entity_id: binary_sensor.garage_charging
    from: "on"
    to: "off"
    for: "00:10:00"
actions:
  - action: persistent_notification.create
    data:
      notification_id: garage_charging_finished
      message: >-
        {% set s = 'sensor.garage_last_session' %}
        Charging has stopped.
        {{ 'Last session: ' ~ states(s, with_unit=True) if has_value(s) }}
```

## Tell me about a lasting Enphase problem

Short cloud interruptions recover automatically, so this waits 30 minutes.
The timer keeps running through partial recovery while services remain affected.
The notification lists the services still affected when it is sent. Replace
the Service Status entity ID in both the trigger and the message.

```yaml
alias: Enphase service problem
triggers:
  - trigger: template
    value_template: >-
      {% set s = 'sensor.enphase_cloud_service_status' %}
      {{ states(s) in ['degraded', 'outage'] or
         (is_state(s, 'recovering') and
          (state_attr(s, 'degraded_services') or []) | count > 0) }}
    for: "00:30:00"
actions:
  - action: persistent_notification.create
    data:
      notification_id: enphase_service
      message: >-
        {% set s = 'sensor.enphase_cloud_service_status' %}
        Enphase service status is {{ states(s) }}.
        {{ (state_attr(s, 'degraded_services') or []) | join(', ') }}
```

See also [charging modes](charging-modes.md),
[Smart Charging goals](smart-charging-goals.md) and
[electricity prices](electricity-prices.md).
