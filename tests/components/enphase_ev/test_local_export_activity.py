"""The export diagnostic reflects reported PEL activity only."""

import pytest

from custom_components.enphase_ev.local_export_activity import (
    export_activity_attributes,
    parse_pel_active,
)
from custom_components.enphase_ev.local_scheduler_status import parse_scheduler


@pytest.mark.parametrize(
    "events",
    [
        None,
        "PEL Active",
        {"PEL Active": "0"},
        [],
        [["PEL Active", "1"]],
        ["PEL Active"],
        ["Other", "PEL Active"],
        ["PEL Active", "1", "Other"],
        ["Other", None, "PEL Active", "1"],
        [None, "0", "PEL Active", "1"],
        [" ", "0", "PEL Active", "1"],
        ["PEL Active", "0", "PEL Active", "0"],
        ["PEL Active", "1", "PEL Active", "0"],
        ["PEL Active", "1", "PEL Active ", "0"],
        ["pel  active", "1", "PEL Active", "0"],
        ["PEL Active", "0", "Other", {}],
        *(
            ["PEL Active", value]
            for value in (False, True, 0, 1, None, [], {}, "", " 1", "true", "2")
        ),
    ],
)
def test_unverified_activity(events):
    assert parse_pel_active(events) is None
    assert export_activity_attributes(parse_pel_active(events)) == {}


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        (["PEL Active", "0"], False),
        (["PEL Active", "1"], True),  # Synthetic active encoding.
        (["Other", "1", "PEL Active", "0", "Third", "1"], False),
    ],
)
def test_scheduler_activity(events, expected):
    sample = parse_scheduler("A", {"events": events})
    assert sample.pel_active is expected
    assert export_activity_attributes(sample.pel_active) == {
        "local_pel_active": expected
    }


def test_ambiguous_events_preserve_grid_profile():
    sample = parse_scheduler(
        "A",
        {
            "events": ["PEL Active", "0", "PEL Active", "1"],
            "profile": {"profile_name": "Grid A"},
        },
    )
    assert sample.profile_name == "Grid A"
    assert export_activity_attributes(sample.pel_active) == {}
