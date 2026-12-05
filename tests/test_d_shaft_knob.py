"""Tests for Template #2 (d_shaft_knob): signed internal D-bore math, CAD export, and feature gates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spider_forge.cad_gate import evaluate_knob_artifact
from spider_forge.cli import main as cli_main
from spider_forge.config import default_printer_profile, load_contract
from spider_forge.schemas import DShaftKnobInput
from spider_forge.templates.base import KnobGeometrySpec
from spider_forge.templates.d_shaft_knob import (
    _export_knob_with_build123d,
    build_d_shaft_knob_bundle,
)
from spider_forge.tolerance import plan_d_shaft_knob

POLICY = load_contract()
PROFILE = default_printer_profile(POLICY)


def test_knob_sign_convention_larger_bore_loosens_fit():
    inp = DShaftKnobInput(
        shaft_diameter_mm=6.0,
        shaft_diameter_u_mm=0.1,
        shaft_flat_thickness_mm=4.5,
        shaft_flat_u_mm=0.1,
        shaft_length_mm=12.0,
        shaft_length_u_mm=0.3,
        knob_outer_diameter_mm=22.0,
        knob_height_mm=16.0,
    )
    plan = plan_d_shaft_knob(inp, PROFILE, POLICY)
    assert plan.feasible is True
    # target_bore_clearance = 0.25 -> nominal bore = 6.25 mm, flat = 4.75 mm
    assert plan.nominal_bore_diameter_mm == 6.25
    assert plan.nominal_bore_flat_thickness_mm == 4.75
    # Worst-case tightest: (6.25 - 0.20) - (6.0 + 0.10) = -0.05 mm -> binding risk
    assert plan.bore_clearance_min_mm == -0.05
    assert plan.binding_risk is True
    # Full bore depth = 12.0 + 0.3 + 0.2 + 0.4 = 12.9 mm -> top cap = 3.1 mm (>= 1.4 mm)
    assert plan.bore_depth_mm == 12.9
    assert plan.top_cap_thickness_mm == 3.1

    # Opposite sign from cradle_shim: POSITIVE bore offset loosens the fit
    by_label = {v.label: v for v in plan.coupon_variants}
    assert by_label["nominal"].bore_diameter_mm == 6.25
    assert by_label["looser_0p2mm"].bore_diameter_offset_mm == 0.2
    assert by_label["looser_0p2mm"].bore_diameter_mm == 6.45
    assert by_label["looser_0p2mm"].bore_clearance_min_mm == 0.15
    assert by_label["looser_0p2mm"].binding_risk is False
    assert by_label["looser_0p4mm"].bore_diameter_mm == 6.65

    # Full-depth coupon claim (not a shallow 3 mm wafer)
    assert plan.coupon_claim.insertion_length_mm == plan.bore_depth_mm
    assert plan.coupon_claim.print_orientation == "cap_down_bore_up"


@pytest.mark.parametrize(
    ("outer_d", "height", "expected_fragment"),
    [
        (8.0, 16.0, "radial outer wall"),
        (22.0, 13.5, "top cap"),
    ],
)
def test_unfeasible_knob_dimensions_blocked(
    outer_d: float,
    height: float,
    expected_fragment: str,
):
    inp = DShaftKnobInput(
        shaft_diameter_mm=6.0,
        shaft_flat_thickness_mm=4.5,
        shaft_length_mm=12.0,
        knob_outer_diameter_mm=outer_d,
        knob_height_mm=height,
    )
    plan = plan_d_shaft_knob(inp, PROFILE, POLICY)
    assert plan.feasible is False
    assert any(expected_fragment in r.lower() for r in plan.blocking_reasons)


def test_build_knob_bundle_passes_all_feature_and_mesh_gates(tmp_path: Path):
    inp = DShaftKnobInput(
        shaft_diameter_mm=6.0,
        shaft_flat_thickness_mm=4.5,
        shaft_length_mm=12.0,
        knob_outer_diameter_mm=22.0,
        knob_height_mm=16.0,
    )
    manifest = build_d_shaft_knob_bundle(inp, PROFILE, POLICY, tmp_path / "knob_out")
    assert manifest.all_gates_passed is True
    assert manifest.template_name == "d_shaft_knob"
    assert len(manifest.artifacts) == 4  # 3 full-depth coupons + 1 full knob
    for art in manifest.artifacts:
        assert Path(art.stl_path).exists()
        assert art.step_path is not None and Path(art.step_path).stat().st_size > 0
        assert art.gate_report.passed is True
        check_names = {fc.name: fc.passed for fc in art.gate_report.feature_checks}
        assert check_names["bore_diameter_opening"] is True
        assert check_names["d_flat_present"] is True
        assert check_names["bore_depth_stop"] is True
        assert check_names["reconciled_min_wall_thickness"] is True


def test_knob_gate_catches_watertight_circular_bore_missing_d_flat(tmp_path: Path):
    """A watertight, bbox-matching knob with a circular bore MUST fail `feature:d_flat_present`."""
    spec = KnobGeometrySpec(
        label="full_knob",
        role="full_part",
        outer_diameter_mm=22.0,
        total_height_mm=16.0,
        bore_diameter_mm=6.25,
        bore_flat_thickness_mm=4.75,
        bore_depth_mm=12.9,
        top_cap_thickness_mm=3.1,
    )
    stl_path = tmp_path / "circular_bore_bug.stl"
    step_path = tmp_path / "circular_bore_bug.step"
    _export_knob_with_build123d(spec, stl_path, step_path, omit_d_flat=True)

    report = evaluate_knob_artifact(
        spec=spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
    )
    assert report.mesh_check.is_watertight is True
    assert report.mesh_check.bbox_within_tolerance is True
    assert report.passed is False
    assert any("feature:d_flat_present" in r for r in report.failure_reasons)


def test_knob_gate_catches_shallow_bore_depth_even_when_watertight(tmp_path: Path):
    """A watertight, bbox-matching knob whose bore is too shallow MUST fail `feature:bore_depth_stop`."""
    shallow_spec = KnobGeometrySpec(
        label="full_knob",
        role="full_part",
        outer_diameter_mm=22.0,
        total_height_mm=16.0,
        bore_diameter_mm=6.25,
        bore_flat_thickness_mm=4.75,
        bore_depth_mm=6.0,
        top_cap_thickness_mm=10.0,
    )
    stl_path = tmp_path / "shallow_bore_bug.stl"
    step_path = tmp_path / "shallow_bore_bug.step"
    _export_knob_with_build123d(shallow_spec, stl_path, step_path)

    expected_spec = KnobGeometrySpec(
        label="full_knob",
        role="full_part",
        outer_diameter_mm=22.0,
        total_height_mm=16.0,
        bore_diameter_mm=6.25,
        bore_flat_thickness_mm=4.75,
        bore_depth_mm=12.9,
        top_cap_thickness_mm=3.1,
    )
    report = evaluate_knob_artifact(
        spec=expected_spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
    )
    assert report.mesh_check.is_watertight is True
    assert report.mesh_check.bbox_within_tolerance is True
    assert report.passed is False
    assert any("feature:bore_depth_stop" in r for r in report.failure_reasons)


@pytest.mark.parametrize(
    ("actual_bore_d", "actual_flat_t"),
    [
        (5.85, 4.35),  # 0.40 mm undersized (smaller than 6.0 mm shaft!)
        (6.45, 4.95),  # 0.20 mm adjacent coupon mix-up
    ],
)
def test_knob_gate_catches_undersized_and_adjacent_coupon_bore_errors(
    tmp_path: Path,
    actual_bore_d: float,
    actual_flat_t: float,
):
    """Cross-section bore measurement catches 5.85 mm undersized bore and 0.20 mm coupon mix-ups."""
    wrong_spec = KnobGeometrySpec(
        label="coupon_nominal",
        role="coupon",
        outer_diameter_mm=12.45,
        total_height_mm=16.0,
        bore_diameter_mm=actual_bore_d,
        bore_flat_thickness_mm=actual_flat_t,
        bore_depth_mm=12.9,
        top_cap_thickness_mm=3.1,
    )
    stl_path = tmp_path / f"bore_{actual_bore_d}.stl"
    step_path = tmp_path / f"bore_{actual_bore_d}.step"
    _export_knob_with_build123d(wrong_spec, stl_path, step_path)

    expected_spec = KnobGeometrySpec(
        label="coupon_nominal",
        role="coupon",
        outer_diameter_mm=12.45,
        total_height_mm=16.0,
        bore_diameter_mm=6.25,
        bore_flat_thickness_mm=4.75,
        bore_depth_mm=12.9,
        top_cap_thickness_mm=3.1,
    )
    report = evaluate_knob_artifact(
        spec=expected_spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
    )
    assert report.mesh_check.is_watertight is True
    assert report.mesh_check.bbox_within_tolerance is True
    assert report.passed is False
    assert any("feature:bore_diameter_opening" in r for r in report.failure_reasons)
    assert any("feature:d_flat_present" in r for r in report.failure_reasons)


def test_knob_gate_catches_barred_mouth_blocking_insertion(tmp_path: Path):
    """A 1 mm-wide, 0.5 mm-thick bar across the bore mouth MUST fail `feature:bore_insertion_path_clear`."""
    from build123d import Align, Box, Cylinder, Location, export_stl

    spec = KnobGeometrySpec(
        label="full_knob",
        role="full_part",
        outer_diameter_mm=22.0,
        total_height_mm=16.0,
        bore_diameter_mm=6.25,
        bore_flat_thickness_mm=4.75,
        bore_depth_mm=12.9,
        top_cap_thickness_mm=3.1,
    )
    outer = Cylinder(
        radius=spec.outer_diameter_mm / 2.0,
        height=spec.total_height_mm,
        align=(Align.CENTER, Align.CENTER, Align.MIN),
    )
    cyl_cut = Location((0.0, 0.0, spec.top_cap_thickness_mm)) * Cylinder(
        radius=spec.bore_radius_mm,
        height=spec.bore_depth_mm + 0.5,
        align=(Align.CENTER, Align.CENTER, Align.MIN),
    )
    chord_keep = Location(
        (spec.flat_x_mm, -spec.bore_radius_mm - 1.0, spec.top_cap_thickness_mm - 0.5)
    ) * Box(
        spec.bore_diameter_mm + 2.0,
        spec.bore_diameter_mm + 2.0,
        spec.bore_depth_mm + 2.0,
        align=(Align.MIN, Align.MIN, Align.MIN),
    )
    knob = outer - (cyl_cut - chord_keep)

    # Add a 1.0 mm-wide, 0.5 mm-thick bar directly across the mouth of the bore (Z in [15.5, 16.0])
    mouth_bar = Location((0.0, 0.0, spec.total_height_mm - 0.5)) * Box(
        spec.bore_diameter_mm + 2.0,
        1.0,
        0.5,
        align=(Align.CENTER, Align.CENTER, Align.MIN),
    )
    blocked_knob = knob + mouth_bar

    stl_path = tmp_path / "barred_mouth_knob.stl"
    export_stl(blocked_knob, str(stl_path))

    report = evaluate_knob_artifact(
        spec=spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
    )
    assert report.mesh_check.is_watertight is True
    assert report.mesh_check.bbox_within_tolerance is True
    assert report.passed is False
    assert any("feature:bore_insertion_path_clear" in r for r in report.failure_reasons)


def test_cli_knob_coupon_to_unified_promote_coupon_loop(tmp_path: Path, capsys):
    db_path = tmp_path / "forge.db"
    rc_build = cli_main(
        [
            "build-knob",
            "--shaft-diameter-mm", "6.0",
            "--shaft-flat-mm", "4.5",
            "--shaft-length-mm", "12.0",
            "--knob-od-mm", "22.0",
            "--knob-height-mm", "16.0",
            "--coupons-only",
            "--out-dir", str(tmp_path / "knob_coupons"),
            "--db", str(db_path),
        ]
    )
    assert rc_build == 0
    coupon_manifest = json.loads(capsys.readouterr().out)
    assert coupon_manifest["fit_readiness"] == "COUPON_REQUIRED"
    assert len(coupon_manifest["artifacts"]) == 3

    # Omit --orientation: record-trial must default to the knob build's cap_down_bore_up
    rc_trial = cli_main(
        [
            "record-trial",
            "--db", str(db_path),
            "--build-id", coupon_manifest["build_id"],
            "--role", "coupon",
            "--variant", "looser_0p2mm",
            "--slicer-seconds", "300",
            "--seats-fully",
            "--play-removed",
            "--removable-by-hand",
        ]
    )
    assert rc_trial == 0
    trial_out = json.loads(capsys.readouterr().out)
    assert trial_out["print_orientation"] == "cap_down_bore_up"
    trial_id = trial_out["id"]

    # Unified `promote-coupon` detects d_shaft_knob and builds exact 6.45 mm full_knob
    rc_promote = cli_main(
        [
            "promote-coupon",
            "--db", str(db_path),
            "--trial-id", trial_id,
            "--out-dir", str(tmp_path / "knob_final"),
        ]
    )
    assert rc_promote == 0
    promoted = json.loads(capsys.readouterr().out)
    assert promoted["template_name"] == "d_shaft_knob"
    assert promoted["fit_readiness"] == "READY_FROM_COUPON"
    assert promoted["source_coupon_trial_id"] == trial_id
    assert promoted["artifacts"][0]["label"] == "full_knob"
    assert promoted["artifacts"][0]["bore_diameter_mm"] == 6.45
    assert promoted["artifacts"][0]["bore_flat_thickness_mm"] == 4.95
