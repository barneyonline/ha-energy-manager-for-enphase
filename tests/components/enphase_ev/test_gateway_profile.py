"""Gateway observations during ordinary System Profile changes."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

from homeassistant.util import dt as dt_util
import pytest

from custom_components.enphase_ev import battery_runtime
from custom_components.enphase_ev.api_models import (
    LiveStatusFrame,
    LiveStatusFrameRejection,
)
from custom_components.enphase_ev.select import SystemProfileSelect

from .random_ids import RANDOM_SERIAL, RANDOM_SERIAL_ALT

SELF = "self-consumption"
SAVINGS = "cost_savings"
AI = "ai_optimisation"
BACKUP = "backup_only"


class ProfileTrial:
    """Drive a profile request, independent Profile reads and gateway frames."""

    def __init__(self, coord, monkeypatch):
        self.coord = coord
        self.runtime = coord.battery_runtime
        self.select = SystemProfileSelect(coord)
        self.clock = dt_util.utcnow()
        monkeypatch.setattr(dt_util, "utcnow", lambda: self.clock)
        self.baseline = SAVINGS
        self.target = SELF
        self.stopped = asyncio.Event()
        self.receive = None
        self.identity = MagicMock(return_value=(RANDOM_SERIAL, False))
        monkeypatch.setattr(
            coord.inventory_view, "verified_primary_gateway_identity", self.identity
        )
        self.refresh = MagicMock()
        monkeypatch.setattr(
            coord.evse_runtime, "schedule_profile_charge_mode_refresh", self.refresh
        )
        self.runtime.parse_battery_profile_payload(
            {"data": {"profile": AI, "batteryBackupPercentage": 20}}
        )
        coord._battery_user_is_owner = True
        coord._battery_show_full_backup = True
        coord._battery_show_savings_mode = True
        coord._battery_show_ai_optimisation_mode = True
        coord._battery_supports_mqtt = True
        coord.kick_fast = MagicMock()
        coord.async_request_refresh = AsyncMock()
        coord.client.storm_guard_profile = AsyncMock()

        async def subscribe(*, on_subscribed, **kwargs):
            on_subscribed()

        coord.client.wait_for_battery_profile_readback_signal = subscribe
        coord.client.capture_live_status = self.capture
        coord.client.set_battery_profile = AsyncMock(side_effect=self.write)

    async def capture(self, serial, receive, ended, *, profile_observation):
        assert serial == RANDOM_SERIAL and profile_observation
        self.receive = receive
        try:
            self.frame(self.baseline)
            await asyncio.Event().wait()
        finally:
            ended()
            self.stopped.set()

    async def write(self, *, on_profile_dispatch, profile, **kwargs):
        assert profile == self.target
        on_profile_dispatch()

    def frame(self, mode, seconds=1):
        self.clock += timedelta(seconds=seconds)
        self.receive(
            LiveStatusFrame(10, 10, 0, 0, 50, self.clock, gateway_battery_mode=mode)
        )

    def targets(self, count=3):
        for _ in range(count):
            self.frame(self.target)

    @property
    def status(self):
        return self.select.extra_state_attributes["control_update_status"]

    async def start(self):
        await self.runtime.async_set_system_profile(self.target)
        assert self.status == "pending"

    async def read(self, **fields):
        self.coord.client.storm_guard_profile.return_value = {
            "data": {"profile": AI, **fields}
        }
        assert await self.runtime.async_refresh_storm_guard_profile(force=True)

    async def queue(self, **fields):
        data = {
            "isBatteryChangePending": True,
            "siteProfileStatus": "BATTERY_CHANGE_PENDING",
            "requestedConfigMqtt": {
                "profile": self.target,
                "batteryBackupPercentage": self.coord.battery_pending_backup_percentage,
            },
        }
        await self.read(**{**data, **fields})


@pytest.fixture
async def trial(coordinator_factory, monkeypatch):
    trial = ProfileTrial(coordinator_factory(), monkeypatch)
    yield trial
    trial.runtime.clear_battery_pending()
    if trial.receive:
        await asyncio.wait_for(trial.stopped.wait(), 1)


@pytest.mark.parametrize(
    "target,label", [(SELF, "Self-Consumption"), (BACKUP, "Full Backup")]
)
async def test_confirmed_mode_survives_lagging_reads(trial, monkeypatch, target, label):
    monkeypatch.setattr(
        type(trial.coord), "storm_alert_active", property(lambda self: False)
    )
    trial.target = target
    await trial.start()
    trial.targets()
    assert trial.status == "pending"
    await trial.queue()
    trial.targets(2)
    assert trial.status == "pending"
    trial.targets(1)
    assert trial.status == "confirmed"
    assert trial.select.current_option == label
    assert not trial.coord.battery_profile_pending
    assert trial.coord._battery_backend_profile_update_pending is True
    assert trial.coord.battery_live_profile is None
    assert trial.coord.battery_profile == AI
    await trial.queue()
    assert trial.select.current_option == label
    await trial.read(profile=target)
    assert trial.coord.battery_profile == target
    assert trial.runtime.gateway_profile_for_display is None
    trial.refresh.assert_called_once()


async def test_shared_live_power_accepts_profile_only_echo(trial, monkeypatch):
    async def shared(serial, receive):
        await trial.capture(serial, receive, lambda: None, profile_observation=True)

    live = MagicMock(live_power_active=True, observe_live_power=shared)
    monkeypatch.setattr(
        type(trial.coord), "live_status_runtime", property(lambda self: live)
    )
    trial.coord.client.capture_live_status = AsyncMock()
    await trial.start()
    await trial.read(requestedConfigMqtt={"profile": SELF})
    trial.targets()
    assert trial.status == "confirmed"
    trial.coord.client.capture_live_status.assert_not_awaited()


@pytest.mark.parametrize("baseline", [None, SELF])
async def test_requires_different_known_baseline(trial, baseline):
    trial.baseline = baseline
    await trial.start()
    await trial.queue()
    trial.targets()
    assert trial.status == "pending"


@pytest.mark.parametrize(
    "fields",
    [
        {"requestedConfigMqtt": None},
        {"requestedConfigMqtt": {"profile": SAVINGS}},
        {"requestedConfigMqtt": {"profile": SELF, "batteryBackupPercentage": 25}},
        {"systemTask": True},
        {"systemTask": "true"},
        {"drEventActive": 1},
        {"drEventActive": True},
        {"isBatteryChangePending": False},
        {"siteProfileStatus": "READY"},
    ],
)
async def test_conflicting_or_missing_queue_evidence(trial, fields):
    await trial.start()
    await trial.queue()
    trial.targets(2)
    await trial.queue(**fields)
    trial.targets()
    assert trial.status == "pending"


@pytest.mark.parametrize("seconds", [0, 6, -10])
async def test_discontinuous_receipt_times_disqualify_capture(trial, seconds):
    await trial.start()
    await trial.queue()
    trial.targets(2)
    trial.frame(SELF, seconds)
    trial.targets()
    assert trial.status == "pending"


@pytest.mark.parametrize("mode", [None, SAVINGS])
async def test_require_new_sequence_after_interruption(trial, mode):
    await trial.start()
    await trial.queue()
    trial.targets(2)
    if mode:
        trial.frame(mode)
    else:
        trial.clock += timedelta(milliseconds=10)
        trial.receive(LiveStatusFrameRejection(trial.clock))
    trial.targets(2)
    assert trial.status == "pending"
    trial.targets(1)
    assert trial.status == "confirmed"


@pytest.mark.parametrize("target,alert", [(SELF, True), (BACKUP, None)])
async def test_storm_override_cannot_confirm(trial, monkeypatch, target, alert):
    trial.target = target
    monkeypatch.setattr(
        type(trial.coord), "storm_alert_active", property(lambda self: alert)
    )
    await trial.start()
    await trial.queue()
    trial.targets()
    assert trial.status == "pending"


async def test_gateway_replaced(trial):
    await trial.start()
    await trial.queue()
    trial.identity.return_value = (RANDOM_SERIAL_ALT, False)
    trial.targets()
    assert trial.status == "pending"


async def test_entry_retired(trial):
    await trial.start()
    await trial.queue()
    trial.coord.mark_runtime_stopped()
    trial.targets()
    assert trial.status == "idle"
    trial.refresh.assert_not_called()


@pytest.mark.parametrize("gateway", [None, RANDOM_SERIAL])
async def test_write_failure_ends_optional_capture(trial, gateway):
    trial.identity.return_value = (gateway, not gateway)
    trial.coord.client.set_battery_profile.side_effect = OSError()
    with pytest.raises(OSError):
        await trial.runtime.async_set_system_profile(SELF)
    if gateway:
        await asyncio.wait_for(trial.stopped.wait(), 1)


async def test_retry_disqualifies_gateway(trial):
    async def retry(**kwargs):
        await trial.write(**kwargs)
        await trial.write(**kwargs)

    trial.coord.client.set_battery_profile.side_effect = retry
    await trial.start()
    await trial.queue()
    trial.targets()
    assert trial.status == "pending"


@pytest.mark.parametrize("failure", [OSError, None])
async def test_unavailable_gateway_keeps_profile_readback(trial, monkeypatch, failure):
    monkeypatch.setattr(battery_runtime, "_SYSTEM_PROFILE_MQTT_SETUP_TIMEOUT_S", 0.01)

    async def unavailable(*args, **kwargs):
        if failure:
            raise failure
        await asyncio.Event().wait()

    trial.coord.client.capture_live_status = unavailable
    await trial.start()
    await trial.read(profile=SELF)
    assert trial.status == "confirmed"


@pytest.mark.parametrize("target", [SAVINGS, AI])
async def test_ambiguous_gateway_modes_use_profile_readback(trial, target):
    await trial.read(profile=BACKUP)
    trial.target = target
    await trial.start()
    assert trial.receive is None
    await trial.read(profile=target)
    assert trial.status == "confirmed"


async def test_preexisting_queue_uses_profile_readback(trial):
    await trial.read(requestedConfigMqtt={"profile": SELF})
    await trial.start()
    await trial.queue()
    trial.targets()
    assert trial.status == "pending"
    await trial.read(profile=SELF)
    assert trial.status == "confirmed"


async def test_normal_confirmation_wins_race(trial):
    await trial.start()
    await trial.queue()
    trial.targets(2)
    await trial.read(profile=SELF)
    trial.targets(1)
    assert trial.status == "confirmed"
    assert trial.runtime.gateway_profile_for_display is None
    trial.refresh.assert_called_once()


async def test_gateway_replaces_previous_configured_confirmation(trial):
    trial.target = SAVINGS
    await trial.start()
    await trial.read(profile=SAVINGS)
    assert trial.runtime.confirmed_system_profile == SAVINGS
    trial.coord._battery_profile_last_write_mono = None
    trial.target = SELF
    await trial.start()
    await trial.queue(profile=SAVINGS)
    trial.targets()
    assert trial.status == "confirmed"
    assert trial.select.current_option == "Self-Consumption"


async def test_boolean_reserve_is_invalid(trial):
    trial.coord._battery_backup_percentage_min = 0
    trial.runtime.remember_battery_reserve(SELF, 0)
    await trial.start()
    assert trial.coord.battery_pending_backup_percentage == 0
    await trial.queue(
        requestedConfigMqtt={"profile": SELF, "batteryBackupPercentage": False}
    )
    trial.targets()
    assert trial.status == "pending"
