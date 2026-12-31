"""Local scheduler observations remain separate from cloud grid control."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
from custom_components.enphase_ev.local_scheduler_status import (
    SchedulerFeed,
    current_scheduler,
    grid_profile_attributes,
    parse_scheduler,
    scheduler_for,
)

PAYLOAD = {
    "profile": {"profile_name": " AS/NZS  4777.2: 2020 Australia A Region "},
    "disco": {"status": "Closed", "reason": "private"},
    "events": ["PEL Active", "0"],
    "tasks": ["private"],
}


def coordinator(feed):
    return SimpleNamespace(
        live_status_runtime=SimpleNamespace(scheduler_status=feed),
        config_entry=SimpleNamespace(options={OPT_LOCAL_GATEWAY_ENABLED: True}),
        grid_profile_controls_enabled=True,
        inventory_view=SimpleNamespace(matches_monitor=lambda serial: serial == "A"),
    )


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        {},
        {"err": True, **PAYLOAD},
        {"error": "bad", **PAYLOAD},
        {"profile": [], "disco": {"status": []}},
        *(
            {"profile": {"profile_name": value}}
            for value in (
                None,
                True,
                [],
                " ",
                "profile\ntext",
                "0",
                "a" * 41,
                "test1234567890",
                "a " * 90,
            )
        ),
    ],
)
def test_invalid_payloads(invalid):
    assert parse_scheduler("A", invalid) is None


def test_independent_fields():
    sample = parse_scheduler("A", PAYLOAD)
    assert sample.profile_name == "AS/NZS 4777.2: 2020 Australia A Region"
    assert sample.disconnect_state == "closed"
    assert "private" not in repr(sample)
    assert (
        parse_scheduler("A", {"disco": {"status": "Open"}}).disconnect_state == "open"
    )
    assert (
        parse_scheduler("A", {"profile": {"profile_name": "Grid A"}}).disconnect_state
        is None
    )


async def test_observations(monkeypatch, caplog):
    feed = SchedulerFeed()
    coord = coordinator(feed)
    assert scheduler_for(None) is None
    assert scheduler_for(coord) is feed
    assert current_scheduler(coord) is None
    fetch = AsyncMock(return_value=PAYLOAD)
    await feed.poll("A", fetch)
    fetch.assert_not_awaited()
    updates = Mock()
    unsubscribe = feed.subscribe(updates)
    feed.subscribe(Mock(side_effect=ValueError("private")))
    schedule = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(asyncio.get_running_loop(), "call_later", schedule)
        await feed.poll("A", fetch)
        await feed.poll("A", fetch)
    updates.assert_called_once()
    assert "rejected its scheduler update" in caplog.text
    assert "private" not in caplog.text
    expected = {
        "local_profile_name": "AS/NZS 4777.2: 2020 Australia A Region",
        "local_disconnect_state": "closed",
    }
    assert grid_profile_attributes(coord, "id", "id") == expected
    assert grid_profile_attributes(coord, None, "id") == expected
    for name, matches in (
        ("as/NZS 4777.2: 2020 Australia A Region (1.3.12)", True),
        ("as/NZS 4777.2: 2020 Australia A Region (1.3)", False),
        ("other", False),
    ):
        assert grid_profile_attributes(coord, name, "id") == {
            **expected,
            "local_profile_name_matches": matches,
        }
    coord.grid_profile_controls_enabled = False
    assert grid_profile_attributes(coord, "other", "id") == {}
    coord.config_entry.options.clear()
    assert current_scheduler(coord) is None
    assert current_scheduler(coordinator(feed)) is feed.sample
    with monkeypatch.context() as patch:
        patch.setattr(
            "custom_components.enphase_ev.local_scheduler_status.dt_util.utcnow",
            lambda: feed.sample.received + timedelta(seconds=40),
        )
        assert current_scheduler(coordinator(feed)) is None
    delay, expire, value = schedule.call_args.args
    assert delay == 40
    expire(value)
    assert feed.sample is None
    assert updates.call_count == 2
    unsubscribe()
    await feed.poll("B", fetch)
    assert current_scheduler(coordinator(feed)) is None
    assert updates.call_count == 2
    feed.clear()


async def test_backoff_and_retirement():
    feed = SchedulerFeed()
    coord = coordinator(feed)
    feed.subscribe(Mock())
    fetch = AsyncMock(return_value=None)
    assert await feed.poll("A", fetch)
    fetch.assert_awaited_once()
    feed.clear()
    await feed.poll("A", AsyncMock(return_value={"disco": {"status": "Open"}}))
    assert grid_profile_attributes(coord, "A", None) == {
        "local_disconnect_state": "open"
    }
    await feed.poll("A", AsyncMock(return_value={"profile": {"profile_name": "A"}}))
    assert grid_profile_attributes(coord, "A", None) == {
        "local_profile_name": "A",
        "local_profile_name_matches": True,
    }

    async def retire():
        feed.clear()
        return PAYLOAD

    assert not await feed.poll("A", retire)
    assert feed.sample is None


@pytest.mark.parametrize(
    "label", ["abcdabcd-abcd-abcd-abcd-abcdabcdabcd", "Region " + "F" * 32]
)
def test_profile_identifier_does_not_suppress_other_fields(label):
    sample = parse_scheduler(
        "A",
        {
            "profile": {"profile_name": label},
            "disco": {"status": "Open"},
            "events": ["PEL Active", "0"],
        },
    )
    assert sample.profile_name is None
    assert sample.disconnect_state == "open"
    assert sample.pel_active is False
