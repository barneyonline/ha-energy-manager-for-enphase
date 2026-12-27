# Charging history and reimbursement

Use **Get charging sessions** as an administrator. Select one IQ EV Charger
using its charging switch or device. Area, group and other Home Assistant
targets must resolve to exactly one charger. The action requires a response
variable in scripts. Each call reads Enphase history, including data from
before installation when Enphase still has it.

## Retrieve a month

Replace the example entity with your charger's switch. This script sequence
retrieves April and displays the number of sessions that started that month.

```yaml
sequence:
  - action: enphase_ev.get_charging_sessions
    target:
      entity_id: switch.garage_charging
    data:
      start_date: "2026-04-01"
      end_date: "2026-04-30"
    response_variable: report
  - action: persistent_notification.create
    data:
      title: April charging history
      message: "{{ report.summary.session_count }} sessions in {{ report.summary.timezone }}"
```

Both dates are inclusive, in YYYY-MM-DD format, with a maximum of 366 calendar
days. The first day cannot be in the future at the site. The site must have
reported a valid time zone. The action converts each
start instant to that zone, including daylight saving changes. A session
starting at 23:59 on April 30 belongs entirely to April even if it ends in May.
A start at midnight on May 1 belongs to May. Use consecutive, non-overlapping
ranges. Daily sensor allocations can differ from whole-session totals.

## Review a reimbursement claim

This example lists each session and the reported amount. It withholds the
claim if either completeness flag is false or the report is empty. A
notification and automation traces may retain financial details and session
IDs. Limit access and check the report against your employer's requirements.

```yaml
sequence:
  - action: enphase_ev.get_charging_sessions
    target:
      entity_id: switch.garage_charging
    data:
      start_date: "2026-04-01"
      end_date: "2026-04-30"
    response_variable: claim
  - action: persistent_notification.create
    data:
      title: Charging reimbursement
      message: |-
        {% set s = claim.summary %}
        {{ s.start_date }} – {{ s.end_date }} ({{ s.timezone }})
        {% if s.session_count == 0 %}
        No sessions returned.
        {% elif s.complete and s.cost_complete %}
        {% for item in claim.sessions %}
        {{ item.start }} · {{ item.session_id }} · {{ item.energy_kwh }} kWh · {{ item.cost }} {{ item.currency }}
        {% endfor %}
        Total for {{ s.session_count }} sessions — {{ s.total_energy_kwh }} kWh, {{ s.total_cost }} {{ s.currency }}
        {% else %}
        Review required. Missing or unconfirmed costs — {{ s.missing_or_unconfirmed_costs }}.
        Check for open sessions, missing readings and unknown or mixed currencies.
        {% endif %}
```

## Response

The response contains a `sessions` list and a `summary` object. Missing values
are null. Numeric amounts retain the precision returned by the JSON client.
Zero is a valid reading. Signed session costs are preserved if supplied,
including credits. Negative delivered energy is invalid.

| Session field | Meaning |
| --- | --- |
| `session_id` | Provider session ID as a string |
| `start`, `end` | ISO timestamps with local UTC offset. End may be null |
| `energy_kwh`, `active_seconds` | Full reported energy and active duration, without daily estimates |
| `cost`, `currency` | Reported amount, even when provisional, and explicit active or historical ISO 4217 currency if available |
| `cost_status`, `cost_calculated` | Recognized provider calculation state and boolean flag. Estimated costs remain provisional |
| `cost_final` | Calculation confirmed without conflicting status. Check the amount and currency separately |
| `authentication_type` | Recognized method such as RFID or APP. Tokens, card identifiers and raw metadata are excluded |

| Summary field | Meaning |
| --- | --- |
| `start_date`, `end_date`, `timezone` | Requested dates and resolved site zone |
| `session_count` | Unique included sessions |
| `complete` | Period ended before the first request, all returned sessions ended, and all energy and active duration readings available |
| `total_energy_kwh`, `total_active_seconds` | Sums for a closed period with ended sessions. A missing measurement suppresses its own sum |
| `missing_or_unconfirmed_costs` | Count of absent or invalid amounts and unconfirmed calculations, counting each affected session once |
| `currency`, `mixed_currencies` | Shared currency if known for every session, and whether multiple known codes occurred |
| `cost_complete`, `total_cost` | True and a sum only for ended sessions in a closed period with every amount confirmed in one known currency. Otherwise false and null |

A closed empty period returns zero sessions, energy and seconds, with no
currency or monetary total. The documented Enphase example omits currency.
The action never assumes today's site currency, converts money or applies a
current tariff. Enphase's retention, treatment of boundary sessions and later
corrections cannot be verified by the action. Completeness describes only the
returned data. Recheck after settlement.

A report stops with an error on a failed read, conflicting duplicate, invalid
identity or timestamp (including a session dated after its page request),
inconsistent pagination or a request needing more than
40 pages of 50 records. Try smaller periods for large histories. Wait before
retrying a busy or rate-limited site. Concurrent identical calls share the
read. Run different reports for the same entry sequentially.
