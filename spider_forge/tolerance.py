"""Interface-specific signed clearance math. Pure functions: no I/O.

For `cradle_shim`:
  Depth axis (total basis):
    Measured gap:         G = D - T
    Smallest gap:         G_min = (D - u_D) - (T + u_T)
    Largest gap:          G_max = (D + u_D) - (T - u_T)
    Remaining clearance:  C = G - S
    Worst-case tightest:  C_min = G_min - (S + u_print)
    Worst-case loosest:   C_max = G_max - (S - u_print)

  Lateral width axis (total basis, full shim only — coupon does NOT test width):
    Slot width bounds:    W_min = W_slot - u_W,  W_max = W_slot + u_W
    Lateral clearance:    L_min = W_min - (W_shim + u_print)
                          L_max = W_max - (W_shim - u_print)

  Insertion depth axis (prevents bottoming out before top lip seats):
    Slot depth bounds:    H_min = H_slot - u_H,  H_max = H_slot + u_H
    Depth margin:         M_min = H_min - (H_shim + u_print)
                          M_max = H_max - (H_shim - u_print)

Sign convention (explicit, total basis):
  Positive clearance = free/loose gap remaining.
  Negative clearance = interference/binding.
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
    c_min = _r(gap_min_mm - (s + u_print_mm))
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
    *,
    override_shim_thickness_mm: float | None = None,
) -> CradleShimClearancePlan:
    """Compute signed clearance bounds, lateral/depth margins, and coupon plan."""
    cp = policy["templates"]["cradle_shim"]["clearance_policy"]
    target_c = (
        float(inputs.target_clearance_mm)
        if inputs.target_clearance_mm is not None
        else float(cp["target_clearance_mm"])
    )
    min_safe_c = float(cp["min_safe_clearance_mm"])
    max_play_c = float(cp["max_acceptable_play_mm"])
    side_clear = float(cp["side_clearance_per_side_mm"])
    min_safe_lat = float(cp.get("min_safe_lateral_clearance_mm", 0.2))
    max_lat_play = float(cp.get("max_acceptable_lateral_play_mm", 2.5))
    depth_clear = float(cp.get("depth_bottom_clearance_mm", 0.2))
    max_depth_shortfall = float(cp.get("max_acceptable_depth_shortfall_mm", 3.0))
    eff_min_wall = profile.effective_min_wall_mm
    u_print = float(profile.u_print_mm)

    # --- Depth axis (thickness) ---
    gap_nom = _r(inputs.usable_opening_mm - inputs.device_thickness_mm)
    gap_min = _r(
        (inputs.usable_opening_mm - inputs.opening_u_mm)
        - (inputs.device_thickness_mm + inputs.device_u_mm)
    )
    gap_max = _r(
        (inputs.usable_opening_mm + inputs.opening_u_mm)
        - (inputs.device_thickness_mm - inputs.device_u_mm)
    )

    nominal_shim = (
        _r(override_shim_thickness_mm)
        if override_shim_thickness_mm is not None
        else _r(gap_nom - target_c)
    )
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

    # --- Lateral axis (slot width + uncertainty + printer bound) ---
    slot_w_min = _r(inputs.slot_width_mm - inputs.slot_width_u_mm)
    slot_w_max = _r(inputs.slot_width_mm + inputs.slot_width_u_mm)
    # Size shim width so worst-case smallest slot clears widest printed shim by >= min_safe_lat
    shim_width_nom_target = _r(inputs.slot_width_mm - 2.0 * side_clear)
    shim_width_worst_case_cap = _r(slot_w_min - u_print - min_safe_lat)
    shim_width = _r(min(shim_width_nom_target, shim_width_worst_case_cap))
    lat_nom = _r(inputs.slot_width_mm - shim_width)
    lat_min = _r(slot_w_min - (shim_width + u_print))
    lat_max = _r(slot_w_max - (shim_width - u_print))
    lat_binding_risk = lat_min < min_safe_lat

    # --- Insertion-depth axis (slot depth + uncertainty + printer bound) ---
    depth_min_slot = _r(inputs.insertion_depth_mm - inputs.insertion_depth_u_mm)
    depth_max_slot = _r(inputs.insertion_depth_mm + inputs.insertion_depth_u_mm)
    # Prevent shim from bottoming out before the top retainer lip seats
    shim_height = _r(depth_min_slot - u_print - depth_clear)
    depth_margin_nom = _r(inputs.insertion_depth_mm - shim_height)
    depth_margin_min = _r(depth_min_slot - (shim_height + u_print))
    depth_margin_max = _r(depth_max_slot - (shim_height - u_print))
    depth_bottoming_risk = depth_margin_min < 0.0

    retainer_h = float(cp["retainer_lip_height_mm"]) if inputs.retainer_lip else 0.0
    retainer_d = float(cp["retainer_lip_depth_mm"]) if inputs.retainer_lip else 0.0
    max_chamfer_from_wall = max(0.0, nominal_shim * 0.25)
    max_chamfer_from_lip = (retainer_h * 0.5) if retainer_h > 0 else max_chamfer_from_wall
    lead_chamfer = _r(
        min(float(cp["lead_in_chamfer_mm"]), max_chamfer_from_wall, max_chamfer_from_lip)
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
            f"Uncertainty-adjusted shim width ({shim_width:.2f} mm) is narrower than minimum "
            f"supported width ({coupon_min_w:.2f} mm); re-measure slot_width_mm with tighter uncertainty."
        )
    if shim_height < 2.0 * eff_min_wall + retainer_h:
        blocking_reasons.append(
            f"Uncertainty-adjusted shim height ({shim_height:.2f} mm from insertion_depth_mm "
            f"{inputs.insertion_depth_mm:.2f} ± {inputs.insertion_depth_u_mm:.2f} mm) is too shallow "
            f"to support minimum wall ({eff_min_wall:.2f} mm) and retainer lip ({retainer_h:.2f} mm)."
        )

    cutout_w = inputs.bottom_cable_cutout_width_mm
    if cutout_w is not None:
        side_leg_each = _r((shim_width - cutout_w) / 2.0)
        if side_leg_each < 2.0 * eff_min_wall:
            blocking_reasons.append(
                f"Cable cutout width ({cutout_w:.2f} mm) leaves only {side_leg_each:.2f} mm "
                f"per side leg on adjusted shim width {shim_width:.2f} mm "
                f"(minimum {_r(2.0 * eff_min_wall):.2f} mm)."
            )

    if not blocking_reasons:
        if nominal_eval.binding_risk:
            warnings.append(
                f"Nominal shim carries worst-case depth binding risk "
                f"(C_min = {nominal_eval.remaining_clearance_min_mm:.2f} mm). "
                "Print and test the fit-check coupon set first, then run `promote-coupon` "
                "on the winning trial before printing the full shim."
            )
        if nominal_eval.remaining_clearance_max_mm > max_play_c:
            warnings.append(
                f"Worst-case loosest depth play is {nominal_eval.remaining_clearance_max_mm:.2f} mm "
                f"(exceeds {max_play_c:.2f} mm target); coupon testing will lock the real clearance."
            )
        if shim_width < shim_width_nom_target:
            warnings.append(
                f"Shim width reduced from {shim_width_nom_target:.2f} mm to {shim_width:.2f} mm "
                f"to keep worst-case lateral clearance >= {min_safe_lat:.2f} mm "
                f"(slot_width_u_mm={inputs.slot_width_u_mm:.2f}, u_print={u_print:.2f})."
            )
        if lat_max > max_lat_play:
            warnings.append(
                f"Worst-case lateral play is {lat_max:.2f} mm (exceeds {max_lat_play:.2f} mm); "
                "re-measure slot_width_mm with calipers for a tighter lateral fit."
            )
        if depth_margin_max > max_depth_shortfall:
            warnings.append(
                f"Worst-case insertion-depth shortfall is {depth_margin_max:.2f} mm "
                f"(exceeds {max_depth_shortfall:.2f} mm); re-measure insertion_depth_mm with calipers."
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
    reproduced = [
        "full_mating_shim_thickness",
        "full_insertion_depth_contact_surface",
        "top_retainer_lip_profile" if inputs.retainer_lip else "flat_top_rim",
        "identical_print_orientation_flat_front",
    ]
    if lead_chamfer > 0:
        reproduced.insert(2, "top_lead_in_chamfer")

    coupon_claim = CouponClaim(
        template_name="cradle_shim",
        reproduced_features=reproduced,
        non_reproduced_features=[
            "full_slot_width_lateral_fit",
            "bottom_cable_cutout_lateral_alignment",
        ],
        print_orientation="flat_front",
        insertion_length_mm=shim_height,
        coupon_width_mm=coupon_width,
        claim_statement=(
            "Tests depth-axis seating, insertion-length friction, and hand-withdrawal force "
            f"over the full adjusted {shim_height:.1f} mm insertion length in the identical "
            "print orientation (flat_front: smooth phone-contact face on build plate), at "
            f"reduced width ({coupon_width:.1f} mm vs {shim_width:.1f} mm full shim). "
            "Does not test side-wall width clearance or cable-cutout alignment."
        ),
        slicer_estimate_required=True,
    )

    worst_case_clear = (
        (not nominal_eval.binding_risk)
        and (not lat_binding_risk)
        and (not depth_bottoming_risk)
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
        worst_case_guaranteed_clear=worst_case_clear,
        binding_risk=nominal_eval.binding_risk,
        shim_width_mm=shim_width,
        lateral_clearance_nom_mm=lat_nom,
        lateral_clearance_min_mm=lat_min,
        lateral_clearance_max_mm=lat_max,
        lateral_binding_risk=lat_binding_risk,
        shim_height_mm=shim_height,
        depth_margin_nom_mm=depth_margin_nom,
        depth_margin_min_mm=depth_margin_min,
        depth_margin_max_mm=depth_margin_max,
        depth_bottoming_risk=depth_bottoming_risk,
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
