"""Interface-specific signed clearance math. Pure functions: no I/O.

For `cradle_shim`:
  Measured gap:         G = D - T
  Smallest gap:         G_min = (D - u_D) - (T + u_T)
  Largest gap:          G_max = (D + u_D) - (T - u_T)
  Remaining clearance:  C = G - S
  Worst-case tightest:  C_min = G_min - (S + u_print)
  Worst-case loosest:   C_max = G_max - (S - u_print)

Sign convention (explicit, total basis):
  Positive C = free/loose clearance remaining after inserting device + shim.
  Negative C = interference/binding.
  Increasing shim thickness S reduces C (tightens the fit).
"""

from __future__ import annotations

from spider_forge.schemas import (
    CouponClaim,
    CouponVariantPlan,
    CradleShimClearancePlan,
    CradleShimInput,
    PrinterProfile,
)

_NDP = 6


def _r(x: float) -> float:
    return round(x, _NDP)


def _variant_label(offset_mm: float) -> str:
    if abs(offset_mm) < 1e-9:
        return "nominal"
    mag = f"{abs(offset_mm):.2f}".rstrip("0").rstrip(".").replace(".", "p")
    if offset_mm < 0:
        return f"looser_{mag}mm"
    return f"tighter_{mag}mm"


def evaluate_shim_thickness(
    *,
    label: str,
    shim_thickness_mm: float,
    shim_thickness_offset_mm: float,
    gap_nom_mm: float,
    gap_min_mm: float,
    gap_max_mm: float,
    u_print_mm: float,
    effective_min_wall_mm: float,
    min_safe_clearance_mm: float,
    max_acceptable_play_mm: float,
) -> CouponVariantPlan:
    """Evaluate one candidate shim thickness against worst-case gap & printer bounds."""
    s = _r(shim_thickness_mm)
    c_nom = _r(gap_nom_mm - s)
    # Worst-case tightest: smallest plausible gap minus thickest plausible printed shim.
    c_min = _r(gap_min_mm - (s + u_print_mm))
    # Worst-case loosest: largest plausible gap minus thinnest plausible printed shim.
    c_max = _r(gap_max_mm - (s - u_print_mm))

    min_printed_thickness = _r(s - u_print_mm)
    printable = min_printed_thickness >= effective_min_wall_mm
    binding_risk = c_min < min_safe_clearance_mm

    warnings: list[str] = []
    if not printable:
        warnings.append(
            f"Thinnest plausible print ({min_printed_thickness:.2f} mm) is below "
            f"printer profile minimum wall ({effective_min_wall_mm:.2f} mm)."
        )
    if binding_risk:
        warnings.append(
            f"Worst-case remaining clearance is {c_min:.2f} mm "
            f"(smallest gap {gap_min_mm:.2f} mm vs thickest shim {_r(s + u_print_mm):.2f} mm, "
            f"threshold {min_safe_clearance_mm:.2f} mm)."
        )
    if c_max > max_acceptable_play_mm:
        warnings.append(
            f"Worst-case loosest play is {c_max:.2f} mm "
            f"(exceeds play target {max_acceptable_play_mm:.2f} mm)."
        )

    return CouponVariantPlan(
        label=label,
        shim_thickness_offset_mm=_r(shim_thickness_offset_mm),
        clearance_delta_mm=_r(-shim_thickness_offset_mm),
        shim_thickness_mm=s,
        remaining_clearance_nom_mm=c_nom,
        remaining_clearance_min_mm=c_min,
        remaining_clearance_max_mm=c_max,
        printable=printable,
        binding_risk=binding_risk,
        warnings=warnings,
    )


def plan_cradle_shim(
    inputs: CradleShimInput,
    profile: PrinterProfile,
    policy: dict,
) -> CradleShimClearancePlan:
    """Compute signed clearance bounds, feasibility, and claim-backed coupon plan."""
    cp = policy["templates"]["cradle_shim"]["clearance_policy"]
    target_c = (
        float(inputs.target_clearance_mm)
        if inputs.target_clearance_mm is not None
        else float(cp["target_clearance_mm"])
    )
    min_safe_c = float(cp["min_safe_clearance_mm"])
    max_play_c = float(cp["max_acceptable_play_mm"])
    side_clear = float(cp["side_clearance_per_side_mm"])
    eff_min_wall = profile.effective_min_wall_mm
    u_print = float(profile.u_print_mm)

    gap_nom = _r(inputs.usable_opening_mm - inputs.device_thickness_mm)
    gap_min = _r(
        (inputs.usable_opening_mm - inputs.opening_u_mm)
        - (inputs.device_thickness_mm + inputs.device_u_mm)
    )
    gap_max = _r(
        (inputs.usable_opening_mm + inputs.opening_u_mm)
        - (inputs.device_thickness_mm - inputs.device_u_mm)
    )

    nominal_shim = _r(gap_nom - target_c)
    nominal_eval = evaluate_shim_thickness(
        label="nominal",
        shim_thickness_mm=nominal_shim,
        shim_thickness_offset_mm=0.0,
        gap_nom_mm=gap_nom,
        gap_min_mm=gap_min,
        gap_max_mm=gap_max,
        u_print_mm=u_print,
        effective_min_wall_mm=eff_min_wall,
        min_safe_clearance_mm=min_safe_c,
        max_acceptable_play_mm=max_play_c,
    )

    shim_width = _r(inputs.slot_width_mm - 2.0 * side_clear)
    shim_height = _r(inputs.insertion_depth_mm)
    retainer_h = float(cp["retainer_lip_height_mm"]) if inputs.retainer_lip else 0.0
    retainer_d = float(cp["retainer_lip_depth_mm"]) if inputs.retainer_lip else 0.0
    lead_chamfer = _r(
        min(float(cp["lead_in_chamfer_mm"]), max(0.0, nominal_shim * 0.25))
    )

    blocking_reasons: list[str] = []
    warnings: list[str] = []

    if gap_nom <= min_safe_c:
        blocking_reasons.append(
            f"Nominal measured gap ({gap_nom:.2f} mm) does not leave room for a shim "
            f"(minimum safe clearance is {min_safe_c:.2f} mm)."
        )
    if nominal_shim <= 0:
        blocking_reasons.append(
            f"Computed nominal shim thickness ({nominal_shim:.2f} mm) is non-positive; "
            "device already fills or exceeds the cradle opening."
        )
    elif not nominal_eval.printable:
        blocking_reasons.append(
            f"Nominal shim thickness ({nominal_shim:.2f} mm) minus u_print ({u_print:.2f} mm) "
            f"is {_r(nominal_shim - u_print):.2f} mm, below printer profile minimum wall "
            f"({eff_min_wall:.2f} mm)."
        )

    coupon_min_w = float(cp["coupon_min_width_mm"])
    if shim_width < coupon_min_w:
        blocking_reasons.append(
            f"Resulting shim width ({shim_width:.2f} mm) is narrower than minimum "
            f"supported width ({coupon_min_w:.2f} mm)."
        )
    if shim_height < 2.0 * eff_min_wall + retainer_h:
        blocking_reasons.append(
            f"Insertion depth ({shim_height:.2f} mm) is too shallow to support "
            f"minimum wall ({eff_min_wall:.2f} mm) and retainer lip ({retainer_h:.2f} mm)."
        )

    cutout_w = inputs.bottom_cable_cutout_width_mm
    if cutout_w is not None:
        side_leg_each = _r((shim_width - cutout_w) / 2.0)
        if side_leg_each < 2.0 * eff_min_wall:
            blocking_reasons.append(
                f"Cable cutout width ({cutout_w:.2f} mm) leaves only {side_leg_each:.2f} mm "
                f"per side leg (minimum {_r(2.0 * eff_min_wall):.2f} mm)."
            )

    if nominal_eval.binding_risk and not blocking_reasons:
        warnings.append(
            f"Nominal shim carries worst-case binding risk (C_min = {nominal_eval.remaining_clearance_min_mm:.2f} mm). "
            "Print and test the fit-check coupon set (including thinner/looser variants) "
            "or re-measure with tighter uncertainty before committing to the full shim."
        )
    if nominal_eval.remaining_clearance_max_mm > max_play_c and not blocking_reasons:
        warnings.append(
            f"Worst-case loosest play is {nominal_eval.remaining_clearance_max_mm:.2f} mm "
            f"(exceeds {max_play_c:.2f} mm target); coupon testing will lock the real clearance."
        )

    offsets: list[float] = [float(x) for x in cp["coupon_shim_thickness_offsets_mm"]]
    coupon_variants: list[CouponVariantPlan] = []
    for off in offsets:
        cand_s = _r(nominal_shim + off)
        v = evaluate_shim_thickness(
            label=_variant_label(off),
            shim_thickness_mm=cand_s,
            shim_thickness_offset_mm=off,
            gap_nom_mm=gap_nom,
            gap_min_mm=gap_min,
            gap_max_mm=gap_max,
            u_print_mm=u_print,
            effective_min_wall_mm=eff_min_wall,
            min_safe_clearance_mm=min_safe_c,
            max_acceptable_play_mm=max_play_c,
        )
        coupon_variants.append(v)

    coupon_width = _r(min(float(cp["coupon_width_mm"]), max(coupon_min_w, shim_width)))
    coupon_claim = CouponClaim(
        template_name="cradle_shim",
        reproduced_features=[
            "full_mating_shim_thickness",
            "full_insertion_depth_contact_surface",
            "top_lead_in_chamfer",
            "top_retainer_lip_profile" if inputs.retainer_lip else "flat_top_rim",
            "identical_print_orientation_flat_front",
        ],
        non_reproduced_features=[
            "full_slot_width_lateral_fit",
            "bottom_cable_cutout_lateral_alignment",
        ],
        print_orientation="flat_front",
        insertion_length_mm=shim_height,
        coupon_width_mm=coupon_width,
        claim_statement=(
            "Tests depth-axis seating, insertion-length friction, and hand-withdrawal force "
            f"over the full {shim_height:.1f} mm insertion depth in the identical print orientation "
            "(flat_front: smooth phone-contact face on build plate, zero overhangs), at reduced width "
            f"({coupon_width:.1f} mm vs {shim_width:.1f} mm full shim). "
            "Does not test side-wall width clearance or cable-cutout alignment."
        ),
        slicer_estimate_required=True,
    )

    return CradleShimClearancePlan(
        sign_convention=cp["sign_convention"],
        gap_nom_mm=gap_nom,
        gap_min_mm=gap_min,
        gap_max_mm=gap_max,
        target_clearance_mm=_r(target_c),
        min_safe_clearance_mm=_r(min_safe_c),
        max_acceptable_play_mm=_r(max_play_c),
        effective_min_wall_mm=eff_min_wall,
        u_print_mm=u_print,
        nominal_shim_thickness_mm=nominal_shim,
        remaining_clearance_nom_mm=nominal_eval.remaining_clearance_nom_mm,
        remaining_clearance_min_mm=nominal_eval.remaining_clearance_min_mm,
        remaining_clearance_max_mm=nominal_eval.remaining_clearance_max_mm,
        worst_case_guaranteed_clear=not nominal_eval.binding_risk,
        binding_risk=nominal_eval.binding_risk,
        shim_width_mm=shim_width,
        shim_height_mm=shim_height,
        cable_cutout_width_mm=cutout_w,
        retainer_lip_height_mm=_r(retainer_h),
        retainer_lip_depth_mm=_r(retainer_d),
        lead_in_chamfer_mm=lead_chamfer,
        feasible=len(blocking_reasons) == 0,
        blocking_reasons=blocking_reasons,
        warnings=warnings,
        coupon_variants=coupon_variants,
        coupon_claim=coupon_claim,
    )
