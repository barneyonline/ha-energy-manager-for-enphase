"""Exercise Export Limit options through Home Assistant's real flow manager."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.const import (
    DOMAIN,
    OPT_EXPORT_LIMIT_CONTROLS_ENABLED,
    OPT_EXPORT_LIMIT_DEFAULT_WATTS,
    OPT_EXPORT_LIMIT_SLEW_RATE,
    OPT_LOCAL_GATEWAY_ENABLED,
)
from custom_components.enphase_ev.export_limit_runtime import (
    ExportLimitRuntime,
    ExportLimitSnapshot,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.select import ExportLimitSelect


@pytest.mark.parametrize(
    ("action", "watts", "local_change"),
    [
        ("export_limit_defaults", None, False),
        ("export_limit_set", 0, False),
        ("export_limit_set", 3000, False),
        ("export_limit_set", 3000, True),
        ("export_limit_disable", None, False),
    ],
)
async def test_export_limit_action_menu_routes_through_flow_manager(
    hass, config_entry, action, watts, local_change
):
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True,
            OPT_EXPORT_LIMIT_SLEW_RATE: 1200.0,
            OPT_LOCAL_GATEWAY_ENABLED: local_change,
        },
    )
    coord = SimpleNamespace(
        hass=hass,
        config_entry=config_entry,
        site_id="test-site",
        inventory_view=SimpleNamespace(),
    )
    runtime = ExportLimitRuntime(coord)
    runtime.async_prepare = AsyncMock(
        return_value=ExportLimitSnapshot(
            "gateway", False, False, False, 1.0, 100.0, 1000.0
        )
    )
    runtime.async_apply = AsyncMock()
    coord.export_limit_runtime = runtime
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "advanced"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "export_limit"}
    )
    assert result["type"] == "menu"
    assert result["step_id"] == "export_limit_action"
    assert result["menu_options"] == [
        "export_limit_defaults",
        "export_limit_set",
        "export_limit_disable",
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": action}
    )
    assert result["type"] == "form"
    assert result["step_id"] == (
        "export_limit_confirm" if action == "export_limit_disable" else action
    )
    if action == "export_limit_set":
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"limit_watts": watts}
        )
        assert result["step_id"] == "export_limit_confirm"
        assert result["description_placeholders"]["requested"] == f"{watts} W"
    if action == "export_limit_defaults":
        # Core must strip the hidden, invalid manual value before validation.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"limit_watts": 2500, "restore_slew_rate": True, "slew_rate": 0},
        )
        assert result["type"] == "create_entry"
        assert config_entry.options[OPT_EXPORT_LIMIT_DEFAULT_WATTS] == 2500
        assert OPT_EXPORT_LIMIT_SLEW_RATE not in config_entry.options
        assert runtime.async_prepare.await_count == 2
    else:
        runtime.async_prepare.assert_awaited_once()
    runtime.async_apply.assert_not_awaited()
    if local_change:
        runtime.async_apply.side_effect = ServiceValidationError(
            translation_domain=DOMAIN, translation_key="export_limit_changed"
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"confirm": True}
        )
        assert result["step_id"] == "export_limit"
        assert result["last_step"] is False
        assert result["errors"] == {"base": "export_limit_changed"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["step_id"] == "export_limit_action"
        assert runtime.async_prepare.await_count == 2
        runtime.async_apply.assert_awaited_once()


@pytest.mark.parametrize(
    ("supported", "error_key", "expected_error"),
    [
        (False, None, None),
        (True, "export_limit_unavailable", "export_limit_unavailable"),
        (True, "export_limit_session_expired", "export_limit_session_expired"),
        (True, "export_limit_pending", "export_limit_pending"),
    ],
)
async def test_export_limit_configuration_reports_form_errors_and_unsupported_settings(
    hass, config_entry, supported, error_key, expected_error
):
    hass.config_entries.async_update_entry(
        config_entry,
        options={OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True},
    )
    coord = SimpleNamespace(
        hass=hass,
        config_entry=config_entry,
        site_id="test-site",
        inventory_view=SimpleNamespace(),
    )
    runtime = ExportLimitRuntime(coord)
    runtime.snapshot = ExportLimitSnapshot(
        gateway="gateway",
        enabled=True,
        export=True,
        dynamic=not supported,
        reference=3.0,
        watts=3000.0,
        slew=1000.0,
    )
    runtime.async_prepare = AsyncMock(
        return_value=runtime.snapshot,
        side_effect=(
            ServiceValidationError(translation_domain=DOMAIN, translation_key=error_key)
            if error_key
            else None
        ),
    )
    runtime.async_apply = AsyncMock()
    coord.export_limit_runtime = runtime
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "advanced"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "export_limit"}
    )

    assert result["type"] == "form"
    if expected_error is None:
        assert result["step_id"] == "export_limit_readonly"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["type"] == "create_entry"
        assert result["data"] == {OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True}
    else:
        assert result["step_id"] == "export_limit"
        assert result["errors"] == {"base": expected_error}
    runtime.async_prepare.assert_awaited_once()
    runtime.async_apply.assert_not_awaited()
    assert ExportLimitSelect(coord).available is supported


async def test_local_gateway_switch(hass, config_entry):
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_PIN

    flows = hass.config_entries.options
    from custom_components.enphase_ev.local_recovery import recovery_store

    store = recovery_store(hass, config_entry.entry_id)
    for enabled in (True, False):
        result = await flows.async_init(config_entry.entry_id)
        form = await flows.async_configure(
            result["flow_id"], {"next_step_id": "features"}
        )
        assert form["type"] == "form"
        saved = await flows.async_configure(
            result["flow_id"],
            {
                "device_features": {},
                "advanced_features": {OPT_LOCAL_GATEWAY_ENABLED: enabled},
            },
        )
        assert saved["type"] == "create_entry"
        assert config_entry.options[OPT_LOCAL_GATEWAY_ENABLED] is enabled
        assert not config_entry.options[OPT_EXPORT_LIMIT_CONTROLS_ENABLED]
        assert OPT_LOCAL_GATEWAY_PIN not in config_entry.options
        if enabled:
            hass.config_entries.async_update_entry(
                config_entry,
                options={**config_entry.options, OPT_LOCAL_GATEWAY_PIN: "ab" * 32},
            )
            await store.async_save({"sealed": "previous"})
    assert not await recovery_store(hass, config_entry.entry_id).async_load()
