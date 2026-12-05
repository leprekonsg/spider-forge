"""Parametrised tests for interface-specific signed clearance math."""

from __future__ import annotations

import pytest

from spider_forge.config import default_printer_profile, load_contract
from spider_forge.schemas import CradleShimInput, PrinterProfile
from spider_forge.tolerance import plan_cradle_shim

POLICY = load_contract()
PROFILE = default_printer_profile(POLICY)


def test_reconciled_printer_wall_thickness():
    p_std = PrinterProfile(id="p1", name="0.4 std", nozzle_diameter_mm=0.4, min_wall_perimeters=3, min_wall_mm=1.2)
    assert p_std.effective_min_wall_mm == 1.2

    p_big_nozzle = PrinterProfile(id="p2", name="0.8 nozzle", nozzle_diameter_mm=0.8, min_wall_perimeters=2, min_wall_mm=1.2)
    # 2 * 0.8 = 1.6 mm overrides 1.2 mm
    assert p_big_nozzle.effective_min_wall_mm == 1.6


def test_sign_convention_thicker_shim_tightens_and_thinner_coupon_loosens():
    inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.1,
        device_thickness_mm=11.4,
        device_u_mm=0.1,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
    )
    plan = plan_cradle_shim(inp, PROFILE, POLICY)
    assert plan.feasible is True
    assert plan.gap_nom_mm == 5.6
    # target_clearance = 0.4 -> nominal shim = 5.2 mm
    assert plan.nominal_shim_thickness_mm == 5.2
    assert plan.remaining_clearance_nom_mm == 0.4

    # Coupon variants: [0.0, -0.2, -0.4] shim thickness offsets -> [0.0, +0.2, +0.4] clearance deltas
    by_label = {v.label: v for v in plan.coupon_variants}
    assert by_label["nominal"].shim_thickness_mm == 5.2
    assert by_label["nominal"].remaining_clearance_nom_mm == 0.4

    assert by_label["looser_0p2mm"].shim_thickness_offset_mm == -0.2
    assert by_label["looser_0p2mm"].clearance_delta_mm == 0.2
    assert by_label["looser_0p2mm"].shim_thickness_mm == 5.0
    assert by_label["looser_0p2mm"].remaining_clearance_nom_mm == 0.6

    assert by_label["looser_0p4mm"].shim_thickness_mm == 4.8
    assert by_label["looser_0p4mm"].remaining_clearance_nom_mm == 0.8


def test_worst_case_smallest_gap_vs_thickest_shim_flags_binding_risk():
    # Wide ruler uncertainty (±0.5 and ±0.3) -> G_min = 4.8, S_nom + u_print = 5.4 -> C_min = -0.6 mm
    ruler_inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.5,
        device_thickness_mm=11.4,
        device_u_mm=0.3,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
    )
    plan_ruler = plan_cradle_shim(ruler_inp, PROFILE, POLICY)
    assert plan_ruler.feasible is True
    assert plan_ruler.gap_min_mm == 4.8
    assert plan_ruler.remaining_clearance_min_mm == -0.6
    assert plan_ruler.binding_risk is True
    assert plan_ruler.worst_case_guaranteed_clear is False
    assert any("binding risk" in w.lower() for w in plan_ruler.warnings)

    # Caliper uncertainty (±0.05 and ±0.05) + calibrated u_print (0.15) -> C_min = +0.15 >= 0.10
    caliper_profile = PROFILE.model_copy(update={"u_print_mm": 0.15})
    caliper_inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.05,
        device_thickness_mm=11.4,
        device_u_mm=0.05,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
    )
    plan_cal = plan_cradle_shim(caliper_inp, caliper_profile, POLICY)
    assert plan_cal.remaining_clearance_min_mm == 0.15
    assert plan_cal.binding_risk is False
    assert plan_cal.worst_case_guaranteed_clear is True


@pytest.mark.parametrize(
    ("opening", "thickness", "cutout_w", "expected_fragment"),
    [
        (12.0, 11.9, None, "does not leave room"),
        (13.0, 11.4, None, "below printer profile minimum wall"),
        (17.0, 11.4, 75.0, "side leg"),
    ],
)
def test_unfeasible_dimensions_blocked(
    opening: float,
    thickness: float,
    cutout_w: float | None,
    expected_fragment: str,
):
    inp = CradleShimInput(
        usable_opening_mm=opening,
        device_thickness_mm=thickness,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
        charging_required=cutout_w is not None,
        bottom_cable_cutout_width_mm=cutout_w,
    )
    plan = plan_cradle_shim(inp, PROFILE, POLICY)
    assert plan.feasible is False
    assert any(expected_fragment in r.lower() for r in plan.blocking_reasons)


def test_coupon_claim_reproduces_adjusted_insertion_length_and_orientation():
    inp = CradleShimInput(
        usable_opening_mm=17.0,
        device_thickness_mm=11.4,
        slot_width_mm=78.0,
        insertion_depth_mm=32.5,
        insertion_depth_u_mm=0.5,
    )
    plan = plan_cradle_shim(inp, PROFILE, POLICY)
    claim = plan.coupon_claim
    # 32.5 - 0.5 (u_H) - 0.2 (u_print) - 0.2 (depth_bottom_clearance) = 31.6 mm
    assert plan.shim_height_mm == 31.6
    assert claim.insertion_length_mm == plan.shim_height_mm
    assert claim.print_orientation == "flat_front"
    assert claim.slicer_estimate_required is True
    assert "top_lead_in_chamfer" in claim.reproduced_features
    assert "full_insertion_depth_contact_surface" in claim.reproduced_features
    assert "full_slot_width_lateral_fit" in claim.non_reproduced_features


def test_lateral_width_and_insertion_depth_uncertainty_prevent_interference():
    # Previously 78.0 ± 0.5 produced 77.4 mm shim -> 77.5 - 77.6 = -0.1 mm interference!
    inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.5,
        device_thickness_mm=11.4,
        device_u_mm=0.3,
        slot_width_mm=78.0,
        slot_width_u_mm=0.5,
        insertion_depth_mm=28.0,
        insertion_depth_u_mm=0.5,
    )
    plan = plan_cradle_shim(inp, PROFILE, POLICY)
    assert plan.feasible is True
    # Adjusted shim width: 78.0 - 0.5 - 0.2 - 0.2 = 77.1 mm -> L_min = 77.5 - 77.3 = +0.20 mm
    assert plan.shim_width_mm == 77.1
    assert plan.lateral_clearance_min_mm == 0.2
    assert plan.lateral_binding_risk is False
    # Adjusted shim height: 28.0 - 0.5 - 0.2 - 0.2 = 27.1 mm -> M_min = 27.5 - 27.3 = +0.20 mm
    assert plan.shim_height_mm == 27.1
    assert plan.depth_margin_min_mm == 0.2
    assert plan.depth_bottoming_risk is False
    assert any("shim width reduced" in w.lower() for w in plan.warnings)

    # Large lateral/depth uncertainty warns user to re-measure with calipers
    sloppy_inp = inp.model_copy(update={"slot_width_u_mm": 1.5, "insertion_depth_u_mm": 2.0})
    sloppy_plan = plan_cradle_shim(sloppy_inp, PROFILE, POLICY)
    assert sloppy_plan.lateral_clearance_min_mm == 0.2
    assert sloppy_plan.lateral_clearance_max_mm > 2.5
    assert any("re-measure slot_width_mm" in w.lower() for w in sloppy_plan.warnings)
    assert any("re-measure insertion_depth_mm" in w.lower() for w in sloppy_plan.warnings)
