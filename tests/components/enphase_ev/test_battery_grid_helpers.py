"""Grid relay observation normalization independent of coordinator ownership."""

import pytest

from custom_components.enphase_ev.battery_grid_helpers import (
    accepted_grid_command,
    outage_evidence,
    grid_relay_candidates,
    local_grid_relay,
    normalize_grid_mode_status_value,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("unsupported", None),
        (" oper_relay_open ", "off_grid"),
        ("OPER_RELAY_OFFGRID_AC_GRID_PRESENT", "off_grid"),
        ("OPER_RELAY_OFFGRID_READY_FOR_RESYNC_CMD", "off_grid"),
        ("OPER_RELAY_CLOSED", "on_grid"),
        ("OPER_RELAY_WAITING_TO_INITIALIZE_ON_GRID", "on_grid"),
    ],
)
def test_relay_mode_normalization(value, expected):
    assert normalize_grid_mode_status_value(value) == expected


def test_relay_wrapper_traversal_preserves_candidate_order_and_unknown_values():
    payload = {
        "gridRelay": "primary",
        "grid_relay": None,
        "meters": [None, {"gridRelay": "meter"}],
        "data": {"meters": {"gridRelay": "nested meter"}},
        "payload": [{"gridRelay": "nested payload"}],
        "message": "unparsed message",
        "unrelated": {"gridRelay": "ignored"},
    }
    assert grid_relay_candidates(payload) == [
        "primary",
        None,
        "meter",
        "nested meter",
        "nested payload",
    ]
    assert grid_relay_candidates("unsupported scalar") == []


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"err": True, "mains_oper_state": "closed"},
        {"mains_oper_state": []},
        {"mains_admin_state": "open"},
    ],
)
def test_reject_invalid_local_relay(payload):
    with pytest.raises(ValueError):
        local_grid_relay(payload)


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {},
        {"request_id": " "},
        {"request_id": "x", "success": False},
        {"request_id": "x", "errors": ["denied"]},
    ],
)
def test_grid_command_rejection(invalid):
    assert not accepted_grid_command(invalid)


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {},
        {"data": None},
        {"data": {"error": "invalid", "is_grid_outage": True}},
        {"is_grid_outage": -1},
        {"is_grid_outage": 2},
        {"is_grid_outage": "false"},
    ],
)
def test_invalid_outage_evidence(invalid):
    assert outage_evidence(invalid) is None
    assert outage_evidence({"data": {"is_grid_outage": False}}) is False
