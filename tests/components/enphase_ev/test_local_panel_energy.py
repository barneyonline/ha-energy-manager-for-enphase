"""Gateway panel energy validity, peaks and yield comparisons."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.local_inverters import LocalInverters, PanelReport
from custom_components.enphase_ev.local_panel_energy import (
    PanelObservation,
    PanelHistory,
    parse_energy,
)
from .api_test_helpers import panel_device


def test_parse_panel_energy():
    stamp = int(dt_util.utcnow().timestamp())
    valid = panel_device("A", stamp)
    roster = frozenset(["A"])
    mixed = {"meta1": 1, "1": valid, "meta2": stamp, "2": panel_device("B", stamp)}
    assert set(parse_energy(mixed, frozenset(["A", "B"]))) == {"A", "B"}
    assert parse_energy({"1": valid, "2": {"sn": None}}, roster)["A"].today == 500
    for bad in (
        None,
        {"1": None},
        {"1": valid, "2": True},
        {"1": valid, "2": valid},
        {"1": {"sn": "A"}, "2": valid},
    ):
        with pytest.raises(ValueError):
            parse_energy(bad, roster)
    for bad in (
        {"1": {"sn": "A"}},
        {"1": dict(valid, channels=[])},
        {"1": dict(valid, active=False)},
        {"1": dict(valid, devName="meter")},
        {"1": dict(valid, modGone=True)},
        {"1": panel_device("A", stamp + 60)},
        {"1": panel_device("A", True)},
        {"1": panel_device("A", 0)},
        {"1": panel_device("A", stamp, today=True)},
        {"1": panel_device("A", stamp, week=10)},
        {"1": panel_device("A", stamp, maximum=2)},
    ):
        assert not parse_energy(bad, roster)
    missing = panel_device("B", stamp)
    del missing["channels"][0]["wattHours"]["week"]
    assert set(parse_energy({"1": valid, "2": missing}, frozenset(["A", "B"]))) == {"A"}


def test_site_day_and_history(monkeypatch):
    now = datetime(2026, 1, 1, 12, 59, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    zone = timezone(timedelta(hours=11))
    roster = frozenset(["A"])
    history = PanelHistory()
    first = parse_energy({"1": panel_device("A", int(now.timestamp()))}, roster)["A"]

    options = dict(reports={}, daylight=True, export_confirmed_off=False)

    def update(row):
        return history.update(roster, zone, {"A": row}, now=now, **options).rows

    assert update(first)["A"].peak == 90
    assert not history.update(roster, zone, {}, now=now, **options).rows
    now += timedelta(seconds=30)
    assert not update(replace(first, today=1))
    assert not update(replace(first, yesterday=1))
    assert not update(replace(first, week=first.week - 1))
    assert not update(replace(first, sampled=first.sampled - timedelta(seconds=1)))
    later = replace(first, sampled=now, watts=20, peak=20, peak_at=now)
    assert update(later)["A"].peak_at == first.sampled
    assert update(replace(later, watts=102, peak=102))["A"].peak == 102
    now += timedelta(minutes=1)
    stale = update(first)
    sample = LocalInverters(
        {},
        {"A": PanelReport(True, now)},
        now,
        "test",
        roster,
        energy=PanelObservation(stale, {}),
        zone=zone,
    )
    assert sample.panel_display(("A",)).attributes["panels"]["A"] == {"status": "stale"}
    assert not update(replace(later, today=0, sampled=now, peak_at=now, yesterday=0))
    assert not update(replace(later, today=0, sampled=now, peak_at=now, week=1500))
    assert not update(replace(later, sampled=now, peak_at=now))
    new_day = update(
        replace(later, today=5, yesterday=500, week=7700, sampled=now, peak_at=now)
    )["A"]
    assert new_day.peak == 20
    assert new_day.verified_at(PanelReport(True, first.sampled), now, zone) is None
    assert history.update(
        frozenset(["A", "B"]), zone, {"A": first}, now=now, **options
    ).rows == {"A": first}


def test_complete_array_comparisons(monkeypatch):
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    stamp = int(now.timestamp())
    members = ("A", "B", "C")
    roster = frozenset(members)
    readings = parse_energy(
        {
            "1": panel_device("A", stamp, yesterday=900, week=6300),
            "2": panel_device("B", stamp),
            "3": panel_device("C", stamp),
        },
        roster,
    )
    reports = dict.fromkeys(members, PanelReport(True, now))
    sample = LocalInverters(
        {},
        reports,
        now,
        "test",
        roster,
        energy=PanelObservation(readings, {"A": 180, "B": 280, "C": 285}),
        zone=UTC,
    )

    def panel(**kwargs):
        return (
            replace(sample, energy=replace(sample.energy, **kwargs))
            .panel_display(members)
            .attributes["panels"]["A"]
        )

    timeout = replace(sample, reports={}, inventory_timed_out=True)
    details = timeout.panel_display(members)
    assert details.attributes["today_wh"] == 1500
    assert details.deadline == now + timedelta(minutes=16, microseconds=1)
    assert details.attributes["panels"]["A"] == {
        "status": "communication_unknown",
        **readings["A"].attributes(),
    }
    now += timedelta(minutes=17)
    expired = timeout.panel_display(members).attributes
    assert "today_wh" not in expired
    assert expired["panels"]["A"] == {"status": "stale"}
    now -= timedelta(minutes=17)
    assert panel()["previous_7_days_deviation_pct"] == -25
    assert panel()["persistent_low_yield"]
    assert not panel(weekly_peaks={"A": 280, "B": 280, "C": 285})[
        "persistent_low_yield"
    ]
    assert "persistent_low_yield" not in panel(weekly_peaks={"B": 280, "C": 285})
    assert not sample.panel_display(()).attributes
    assert not sample.panel_display(("removed",)).attributes
    assert not replace(sample, zone=None).panel_display(members).attributes
    assert (
        "previous_7_days_deviation_pct"
        not in sample.panel_display(("A",)).attributes["panels"]["A"]
    )
    assert "previous_7_days_deviation_pct" not in panel(
        rows={sn: replace(row, week=0, yesterday=0) for sn, row in readings.items()}
    )
    assert "persistent_low_yield" not in panel(
        rows={sn: replace(row, week=1, yesterday=1) for sn, row in readings.items()}
    )
    for status, changes in [
        ("missing", dict(energy=PanelObservation({}, {}))),
        ("missing", dict(energy=PanelObservation({"B": readings["B"]}, {}))),
        ("missing", dict(reports={})),
        ("not_reporting", dict(reports=dict(reports, A=PanelReport(False, now)))),
        (
            "stale",
            dict(
                reports=dict(reports, A=PanelReport(True, now - timedelta(minutes=17)))
            ),
        ),
        (
            "stale",
            dict(
                energy=PanelObservation(
                    dict(
                        readings,
                        A=replace(readings["A"], sampled=now - timedelta(days=1)),
                    ),
                    {},
                )
            ),
        ),
    ]:
        details = replace(sample, **changes).panel_display(members).attributes
        assert details["panels"]["A"] == {"status": status}
        assert "today_wh" not in details
        assert "previous_7_days_deviation_pct" not in details["panels"]["B"]


def test_qualification_across_completed_days(monkeypatch):
    now = datetime(2026, 1, 1, 23, 50, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    history = PanelHistory()
    roster = frozenset(["A", "B", "C"])
    row = parse_energy({"1": panel_device("A", int(now.timestamp()))}, roster)["A"]

    def observe(off=True, zone=UTC):
        current = replace(row, today=now.hour * 50, sampled=now, peak_at=now)
        rows = {"A": current}
        if now.day != 5 or now.hour != 12:
            rows["B"] = current
        daylight = 6 <= now.hour < 19
        if not daylight or (now.day == 11 and now.hour == 11):
            rows = {}
        reports = {sn: PanelReport(True, now) for sn in rows}
        if daylight:
            # Unverified production followed by a verified zero does not qualify.
            watts = 100 if now.minute == 5 else 0
            rows["C"] = replace(current, watts=watts, peak=watts)
            reports["C"] = PanelReport(now.minute != 5, now)
        history.update(
            roster,
            zone,
            rows,
            now=now,
            reports=reports,
            daylight=daylight,
            export_confirmed_off=off,
        )

    def advance_days(days):
        nonlocal now
        for _ in range(days * 288):
            now += timedelta(minutes=5)
            observe()

    observe()
    assert not history.weekly_peaks(now.date())
    advance_days(8)
    assert history.weekly_peaks(now.date()) == {"A": 90}
    observe(False)
    observe()
    assert not history.weekly_peaks(now.date())
    now += timedelta(days=1)
    observe()
    assert not history.weekly_peaks(now.date())
    advance_days(8)
    assert not history.weekly_peaks(now.date())
    advance_days(1)
    assert history.weekly_peaks(now.date()) == {"A": 90, "B": 90}
    now += timedelta(hours=1)
    observe()
    assert not history.weekly_peaks(now.date())

    advance_days(8)
    assert history.weekly_peaks(now.date())
    observe(False, None)
    observe()
    assert not history.weekly_peaks(now.date())


def test_electrical_comparisons(monkeypatch):
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    roster = frozenset("ABC")
    reports = {sn: PanelReport(True, now) for sn in roster}
    raw = {sn: panel_device(sn, int(now.timestamp())) for sn in roster}
    for device in raw.values():
        device["channels"][0]["lastReading"].update(
            acVoltageINmV=238100,
            dcVoltageINmV=32100,
            dcCurrentINmA=3000,
            acFrequencyINmHz=50000,
            channelTemp=35,
        )
    channel = raw["A"]["channels"][0]
    channel["wattHours"].update(yesterday=900, week=6300)
    reading = channel["lastReading"]
    reading.update(
        acVoltageINmV=237816,
        dcVoltageINmV=31000,
        dcCurrentINmA=2100,
        acFrequencyINmHz=49983,
        channelTemp=45,
    )

    def display(peaks=None):
        rows = parse_energy(raw, roster)
        sample = LocalInverters(
            {},
            reports,
            now,
            "gateway",
            roster,
            energy=PanelObservation(rows, peaks or {}),
            zone=UTC,
        )
        return sample.panel_display(tuple("ABC")).attributes["panels"]

    a = display()["A"]
    assert a["temperature_deviation_c"] == 10
    assert a["ac_voltage_deviation_v"] == -0.284
    assert a["dc_voltage_deviation_v"] == -1.1
    assert a["ac_frequency_deviation_hz"] == -0.017
    assert a["dc_current_deviation_pct"] == -30
    assert "low_dc_current" not in a
    peaks = dict(A=200, B=300, C=300)
    assert display(peaks)["A"]["low_dc_current"] is True
    reading["dcCurrentINmA"] = 2900
    assert display(peaks)["A"]["low_dc_current"] is False
    for sn in ("B", "C"):
        raw[sn]["channels"][0]["lastReading"]["dcCurrentINmA"] = 2800
    reading["dcCurrentINmA"] = 2240
    boundary = display(peaks)["A"]
    assert boundary["dc_current_deviation_pct"] == -20
    assert boundary["low_dc_current"] is True
    reading["dcCurrentINmA"] = 2241
    assert display(peaks)["A"]["low_dc_current"] is False
    reading.update(
        acVoltageINmV=True,
        dcVoltageINmV=-1,
        dcCurrentINmA=0,
        acFrequencyINmHz=float("nan"),
        channelTemp=-12,
    )
    panels = display()
    assert panels["A"]["temperature_c"] == -12
    assert panels["A"]["dc_current_a"] == 0
    assert "dc_voltage_v" not in panels["A"]
    assert "ac_voltage_v" not in panels["A"]
    assert "ac_frequency_hz" not in panels["A"]
    assert "ac_voltage_deviation_v" not in panels["B"]
    for device in raw.values():
        device["channels"][0]["lastReading"]["dcCurrentINmA"] = 100
    assert "dc_current_deviation_pct" not in display()["A"]
    channel["watts"]["now"] = 0
    assert "temperature_deviation_c" not in display()["A"]
    for device in raw.values():
        device["channels"][0]["watts"]["now"] = 20
    assert "temperature_deviation_c" not in display()["A"]
    for device in raw.values():
        device["channels"][0]["watts"]["now"] = 90
    reading["endDate"] -= 361
    assert "temperature_deviation_c" not in display()["A"]
    reading["endDate"] -= 600
    assert "temperature_c" not in display()["A"]
