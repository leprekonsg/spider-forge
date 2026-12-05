"""Parametrised tests for the 4-way deterministic request router."""

from __future__ import annotations

import pytest

from spider_forge.config import load_contract
from spider_forge.router import route_request
from spider_forge.schemas import PartRequest

POLICY = load_contract()


@pytest.mark.parametrize(
    ("description", "part_type", "expected_category"),
    [
        ("Replacement spur gear for coffee grinder", None, "gear"),
        ("Heavy load-bearing coat hook for backpack", None, "load_bearing_hook"),
        ("Reusable water bottle straw cap", None, "food_contact"),
        ("Sculpted ergonomic mouse shell", None, "ergonomic_curved_shell"),
        ("Bicycle brake mount bracket", None, "safety_critical"),
        ("Custom part", "food_contact", "food_contact"),
    ],
)
def test_out_of_scope_refused_without_logging_unsupported(
    description: str,
    part_type: str | None,
    expected_category: str,
):
    req = PartRequest(description=description, part_type=part_type)
    decision = route_request(req, POLICY)
    assert decision.outcome == "OUT_OF_SCOPE"
    assert decision.out_of_scope_category == expected_category
    assert decision.should_log_unsupported is False


@pytest.mark.parametrize(
    ("description", "part_type"),
    [
        ("D-shaft replacement volume knob for desktop amp", "d_shaft_knob"),
        ("Split cable grommet for 40 mm desk hole", None),
        ("Desk-edge headphone clip", "desk_clip"),
    ],
)
def test_unsupported_rigid_geometry_logged_not_executed(
    description: str,
    part_type: str | None,
):
    req = PartRequest(description=description, part_type=part_type)
    decision = route_request(req, POLICY)
    assert decision.outcome == "UNSUPPORTED_GEOMETRY"
    assert decision.should_log_unsupported is True
    assert decision.template_name is None


@pytest.mark.parametrize(
    ("measurements", "charging", "expected_missing"),
    [
        (
            {},
            False,
            ["usable_opening_mm", "device_thickness_mm", "slot_width_mm", "insertion_depth_mm"],
        ),
        (
            {"usable_opening_mm": 17.0, "device_thickness_mm": 11.4},
            False,
            ["slot_width_mm", "insertion_depth_mm"],
        ),
        (
            {
                "usable_opening_mm": 17.0,
                "device_thickness_mm": 11.4,
                "slot_width_mm": 78.0,
                "insertion_depth_mm": 28.0,
            },
            True,
            ["bottom_cable_cutout_width_mm"],
        ),
        (
            {
                "usable_opening_mm": 17.0,
                "device_thickness_mm": 11.4,
                "slot_width_mm": 78.0,
                "insertion_depth_mm": 0.0,
            },
            False,
            ["insertion_depth_mm"],
        ),
    ],
)
def test_missing_evidence_returns_exact_questions(
    measurements: dict,
    charging: bool,
    expected_missing: list[str],
):
    req = PartRequest(
        description="Loose phone stand needing a cradle shim",
        part_type="cradle_shim",
        measurements=measurements,
        charging_required=charging,
    )
    decision = route_request(req, POLICY)
    assert decision.outcome == "MISSING_EVIDENCE"
    assert decision.template_name == "cradle_shim"
    assert decision.missing_keys == expected_missing
    assert [q.key for q in decision.questions] == expected_missing
    assert decision.should_log_unsupported is False


def test_complete_cradle_shim_matches_template():
    req = PartRequest(
        description="Zebra-style cradle spacer shim",
        measurements={
            "usable_opening_mm": 17.0,
            "device_thickness_mm": 11.4,
            "slot_width_mm": 78.0,
            "insertion_depth_mm": 28.0,
            "bottom_cable_cutout_width_mm": 16.0,
        },
        charging_required=True,
    )
    decision = route_request(req, POLICY)
    assert decision.outcome == "TEMPLATE_MATCH"
    assert decision.template_name == "cradle_shim"
    assert decision.template_version == "1.1.0"
    assert decision.missing_keys == []
