"""Exercise the published examples through Home Assistant without a cloud client."""

from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.components.automation.config import async_validate_config_item
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.script import Script
from homeassistant.helpers.template import Template
import pytest
from pytest_homeassistant.common import MockConfigEntry
import yaml

from custom_components.enphase_ev.const import CONF_SITE_ID, DOMAIN
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.services import async_setup_services

GUIDE = Path(__file__).parents[3] / "docs/electricity-prices.md"
IMPORT = "sensor.retail_import_price"
EXPORT = "sensor.retail_export_credit"
HELPER = "input_number.retail_import_price"
STATUS = "sensor.iq_gateway_update_status"
BUY = "number.iq_gateway_import_rate_flat"
SELL = "number.iq_gateway_export_rate_flat"
PEAK = "number.iq_gateway_import_rate_summer_weekdays_peak"


@pytest.fixture
def examples():
    text = GUIDE.read_text(encoding="utf-8")
    return re.findall(r"```(?:yaml|jinja)\n(.*?)```", text, re.S)


@pytest.fixture
async def tariff_site(hass):
    write = AsyncMock()
    coord = SimpleNamespace(
        site_id="example", tariff_runtime=SimpleNamespace(async_update_tariff=write)
    )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "example"})
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    async_setup_services(hass)
    hass.states.async_set(STATUS, "idle")
    for source, value, unit in [
        (IMPORT, "30", "c/kWh"),
        (EXPORT, "0.05", "AUD/kWh"),
        (HELPER, "0.30", "AUD/kWh"),
    ]:
        hass.states.async_set(source, value, {"unit_of_measurement": unit})
    locators = {}
    for entity, direction, branch in [
        (BUY, "import", "purchase"),
        (SELL, "export", "buyback"),
        (PEAK, "import", "purchase"),
    ]:
        registered = er.async_get(hass).async_get_or_create(
            "number",
            DOMAIN,
            f"{DOMAIN}_site_example_tariff_{direction}_rate_{entity.split('.')[1]}",
            suggested_object_id=entity.split(".")[1],
            config_entry=entry,
        )
        assert registered.entity_id == entity
        locator = {
            "branch": branch,
            "kind": "period",
            "season_index": 1,
            "day_index": 1,
            "period_index": 2 if entity == PEAK else 1,
        }
        locators[entity] = locator
        hass.states.async_set(
            entity,
            "0.10",
            {
                "tariff_locator": locator,
                "currency": "AUD",
                "rate_structure": "Time of use" if entity == PEAK else "Flat",
            },
        )
    return write, locators


async def _run(hass, snippet):
    config = yaml.safe_load(snippet)
    if "triggers" in config:
        validated = await async_validate_config_item(hass, "automation", config)
        actions = validated["actions"]
    else:
        actions = cv.SCRIPT_SCHEMA([config])
    await Script(hass, actions, "Tariff example", "automation").async_run(
        context=Context()
    )


@pytest.mark.parametrize(
    ("index", "expected"),
    [
        (1, {BUY: 0.30}),
        (2, {SELL: 0.05}),
        (3, {BUY: 0.30}),
        (4, {SELL: 0.05}),
        (5, {BUY: 0.30, SELL: 0.05}),
        (6, {PEAK: 0.42}),
        (7, {BUY: 0.30}),
    ],
)
async def test_documented_tariff_actions(hass, tariff_site, examples, index, expected):
    write, locators = tariff_site
    await _run(hass, examples[index - 1])
    write.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": locators[k], "rate": v} for k, v in expected.items()],
    )


@pytest.mark.parametrize(
    ("index", "entity", "value"),
    [
        *(
            (3, IMPORT, v)
            for v in (
                "unknown",
                "unavailable",
                "",
                "bad",
                "nan",
                "inf",
                "True",
                "-0.001",
                "10",
                "10.000001",
            )
        ),
        (3, BUY, None),
        (3, BUY, "unavailable"),
        (4, EXPORT, "-0.05"),
        (5, EXPORT, "unknown"),
        (5, IMPORT, "-1"),
        (7, HELPER, "unknown"),
        *((i, STATUS, "pending") for i in (3, 4, 5, 7)),
    ],
)
async def test_documented_tariff_skip(
    hass, tariff_site, examples, index, entity, value
):
    write, _ = tariff_site
    if value is None:
        hass.states.async_remove(entity)
    else:
        hass.states.async_set(entity, value, hass.states.get(entity).attributes)
    await _run(hass, examples[index - 1])
    write.assert_not_awaited()


async def test_documented_zero_and_mwh_conversion(hass, tariff_site, examples):
    write, locators = tariff_site
    hass.states.async_set(IMPORT, "250", {"unit_of_measurement": "AUD/MWh"})
    hass.states.async_set(EXPORT, "0.00", {"unit_of_measurement": "AUD/kWh"})
    await _run(hass, examples[4])
    write.assert_not_awaited()
    await _run(
        hass, examples[4].replace("c/kWh", "AUD/MWh").replace("/ 100)", "/ 1000)")
    )
    write.assert_awaited_once_with(
        billing=None,
        rate_updates=[
            {"locator": locators[BUY], "rate": 0.25},
            {"locator": locators[SELL], "rate": 0.0},
        ],
    )


async def test_documented_readback(hass, tariff_site, examples):
    check = Template(examples[7], hass)
    assert "matches: False" in check.async_render()
    hass.states.async_set(BUY, "0.30")
    assert "matches: True" in check.async_render()


@pytest.mark.parametrize("credit", ["-0.05", "0.05"])
async def test_documented_negative_credit_convention(
    hass, tariff_site, examples, credit
):
    write, locators = tariff_site
    hass.states.async_set(EXPORT, credit, {"unit_of_measurement": "AUD/kWh"})
    adapted = (
        examples[3]
        .replace("raw | float >= 0", "raw | float <= 0")
        .replace("((raw | float))", "(0 - (raw | float))")
    )
    await _run(hass, adapted)
    if credit == "-0.05":
        write.assert_awaited_once_with(
            billing=None, rate_updates=[{"locator": locators[SELL], "rate": 0.05}]
        )
    else:
        write.assert_not_awaited()


@pytest.mark.parametrize(
    "attribute",
    [{"currency": "USD"}, {"rate_structure": "Time of use"}, {"tariff_locator": None}],
)
async def test_documented_destination_changed(hass, tariff_site, examples, attribute):
    write, _ = tariff_site
    hass.states.async_set(BUY, "0.10", {**hass.states.get(BUY).attributes, **attribute})
    await _run(hass, examples[2])
    write.assert_not_awaited()
