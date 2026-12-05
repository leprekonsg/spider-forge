"""Frozen data schemas for Spider Forge (v0.1).

Change deliberately and in one place; every other module depends on these seams.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

RouteOutcome = Literal[
    "TEMPLATE_MATCH",
    "MISSING_EVIDENCE",
    "OUT_OF_SCOPE",
    "UNSUPPORTED_GEOMETRY",
]
ArtifactRole = Literal["coupon", "full_part"]
TrialVerdict = Literal["PASS", "FAIL", "NEEDS_ADJUSTMENT"]
ClearanceBasis = Literal["total", "per_side"]
FitReadiness = Literal[
    "COUPON_REQUIRED",
    "READY_FROM_COUPON",
    "READY_WORST_CASE_CLEAR",
    "BLOCKED",
]


class PrinterProfile(BaseModel):
    """Calibrated FDM printer & slicer profile.

    Reconciles the two wall-thickness rules (`2 * nozzle_diameter_mm` vs
    profile `min_wall_mm`) in one single field: `effective_min_wall_mm`.
    """

    id: str
    name: str
    nozzle_diameter_mm: float = Field(gt=0)
    min_wall_perimeters: int = Field(default=3, ge=2)
    min_wall_mm: float = Field(default=1.2, gt=0)
    u_print_mm: float = Field(default=0.2, ge=0)
    material: str = "PLA"
    slicer_profile: str = "0.20mm_standard"
    layer_height_mm: float = Field(default=0.2, gt=0)

    @property
    def effective_min_wall_mm(self) -> float:
        return round(
            max(
                2.0 * self.nozzle_diameter_mm,
                self.min_wall_perimeters * self.nozzle_diameter_mm,
                self.min_wall_mm,
            ),
            6,
        )


class PartRequest(BaseModel):
    """Structured part request fed into the 4-way deterministic router."""

    description: str = ""
    part_type: str | None = None
    measurements: dict[str, float | None] = Field(default_factory=dict)
    uncertainties_mm: dict[str, float] = Field(default_factory=dict)
    charging_required: bool = False
    evidence_ids: list[str] = Field(default_factory=list)


class FollowUpQuestion(BaseModel):
    key: str
    text: str


class RouteDecision(BaseModel):
    """Explicit 4-way routing decision (never collapses misses into codegen)."""

    outcome: RouteOutcome
    template_name: str | None = None
    template_version: str | None = None
    reason: str
    out_of_scope_category: str | None = None
    missing_keys: list[str] = Field(default_factory=list)
    questions: list[FollowUpQuestion] = Field(default_factory=list)
    should_log_unsupported: bool = False


class CradleShimInput(BaseModel):
    """Measured inputs for the Weekend-1 golden template (`cradle_shim`)."""

    usable_opening_mm: float = Field(gt=0)
    opening_u_mm: float = Field(default=0.5, ge=0)
    device_thickness_mm: float = Field(gt=0)
    device_u_mm: float = Field(default=0.3, ge=0)
    slot_width_mm: float = Field(gt=0)
    slot_width_u_mm: float = Field(default=0.5, ge=0)
    insertion_depth_mm: float = Field(gt=0)
    insertion_depth_u_mm: float = Field(default=0.5, ge=0)
    charging_required: bool = False
    bottom_cable_cutout_width_mm: float | None = Field(default=None, gt=0)
    retainer_lip: bool = True
    target_clearance_mm: float | None = Field(default=None, gt=0)
    evidence_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_charging_cutout(self) -> CradleShimInput:
        if self.charging_required and self.bottom_cable_cutout_width_mm is None:
            raise ValueError(
                "bottom_cable_cutout_width_mm is required when charging_required is True"
            )
        return self


class CouponClaim(BaseModel):
    """Explicit physical claim stating what a template's coupon actually tests."""

    template_name: str
    reproduced_features: list[str]
    non_reproduced_features: list[str]
    print_orientation: str
    insertion_length_mm: float
    coupon_width_mm: float
    claim_statement: str
    slicer_estimate_required: bool = True


class CouponVariantPlan(BaseModel):
    """One test-coupon variant with explicit signed thickness & clearance offsets."""

    label: str
    shim_thickness_offset_mm: float
    clearance_delta_mm: float
    shim_thickness_mm: float
    remaining_clearance_nom_mm: float
    remaining_clearance_min_mm: float
    remaining_clearance_max_mm: float
    printable: bool
    binding_risk: bool
    warnings: list[str] = Field(default_factory=list)


class CradleShimClearancePlan(BaseModel):
    """Deterministic signed clearance analysis for a cradle spacer shim.

    Sign convention:
      remaining_clearance_mm = measured_gap_mm - printed_shim_thickness_mm
      Increasing shim thickness tightens the fit (reduces remaining clearance).
    """

    interface_name: str = "cradle_depth_shim"
    basis: ClearanceBasis = "total"
    sign_convention: str
    gap_nom_mm: float
    gap_min_mm: float
    gap_max_mm: float
    target_clearance_mm: float
    min_safe_clearance_mm: float
    max_acceptable_play_mm: float
    effective_min_wall_mm: float
    u_print_mm: float
    nominal_shim_thickness_mm: float
    remaining_clearance_nom_mm: float
    remaining_clearance_min_mm: float
    remaining_clearance_max_mm: float
    worst_case_guaranteed_clear: bool
    binding_risk: bool
    shim_width_mm: float
    lateral_clearance_nom_mm: float
    lateral_clearance_min_mm: float
    lateral_clearance_max_mm: float
    lateral_binding_risk: bool
    shim_height_mm: float
    depth_margin_nom_mm: float
    depth_margin_min_mm: float
    depth_margin_max_mm: float
    depth_bottoming_risk: bool
    cable_cutout_width_mm: float | None = None
    retainer_lip_height_mm: float = 0.0
    retainer_lip_depth_mm: float = 0.0
    lead_in_chamfer_mm: float = 0.0
    feasible: bool
    blocking_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    coupon_variants: list[CouponVariantPlan] = Field(default_factory=list)
    coupon_claim: CouponClaim


class DShaftKnobInput(BaseModel):
    """Measured inputs for Template #2 (`d_shaft_knob` — internal D-bore interface)."""

    shaft_diameter_mm: float = Field(gt=0)
    shaft_diameter_u_mm: float = Field(default=0.1, ge=0)
    shaft_flat_thickness_mm: float = Field(gt=0)
    shaft_flat_u_mm: float = Field(default=0.1, ge=0)
    shaft_length_mm: float = Field(gt=0)
    shaft_length_u_mm: float = Field(default=0.3, ge=0)
    knob_outer_diameter_mm: float = Field(gt=0)
    knob_height_mm: float = Field(gt=0)
    target_bore_clearance_mm: float | None = Field(default=None, ge=0)
    evidence_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_d_profile(self) -> DShaftKnobInput:
        if self.shaft_flat_thickness_mm >= self.shaft_diameter_mm:
            raise ValueError(
                f"shaft_flat_thickness_mm ({self.shaft_flat_thickness_mm}) must be strictly "
                f"less than shaft_diameter_mm ({self.shaft_diameter_mm}) for a D-shaft."
            )
        return self


class KnobCouponVariantPlan(BaseModel):
    """One D-shaft coupon variant with explicit positive bore-diameter offsets."""

    label: str
    bore_diameter_offset_mm: float
    clearance_delta_mm: float
    bore_diameter_mm: float
    bore_flat_thickness_mm: float
    bore_clearance_nom_mm: float
    bore_clearance_min_mm: float
    bore_clearance_max_mm: float
    flat_clearance_min_mm: float
    outer_wall_min_mm: float
    printable: bool
    binding_risk: bool
    warnings: list[str] = Field(default_factory=list)


class DShaftKnobClearancePlan(BaseModel):
    """Deterministic signed clearance analysis for an internal D-shaft bore.

    Sign convention (opposite of cradle_shim):
      bore_clearance_mm = printed_bore_mm - measured_shaft_mm
      Increasing bore diameter loosens the fit (increases clearance).
    """

    interface_name: str = "d_shaft_internal_bore"
    basis: ClearanceBasis = "total"
    sign_convention: str
    target_bore_clearance_mm: float
    min_safe_bore_clearance_mm: float
    max_acceptable_bore_play_mm: float
    effective_min_wall_mm: float
    u_print_mm: float
    nominal_bore_diameter_mm: float
    nominal_bore_flat_thickness_mm: float
    bore_clearance_nom_mm: float
    bore_clearance_min_mm: float
    bore_clearance_max_mm: float
    flat_clearance_nom_mm: float
    flat_clearance_min_mm: float
    flat_clearance_max_mm: float
    bore_depth_mm: float
    top_cap_thickness_mm: float
    outer_wall_nom_mm: float
    outer_wall_min_mm: float
    knob_outer_diameter_mm: float
    knob_height_mm: float
    coupon_outer_diameter_mm: float
    worst_case_guaranteed_clear: bool
    binding_risk: bool
    feasible: bool
    blocking_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    coupon_variants: list[KnobCouponVariantPlan] = Field(default_factory=list)
    coupon_claim: CouponClaim


class FeatureCheckResult(BaseModel):
    name: str
    passed: bool
    expected: str
    actual: str
    detail: str = ""


class MeshCheckResult(BaseModel):
    engine: str
    is_watertight: bool
    is_winding_consistent: bool
    is_volume: bool
    volume_mm3: float
    bbox_mm: tuple[float, float, float]
    expected_bbox_mm: tuple[float, float, float]
    bbox_within_tolerance: bool
    triangle_count: int


class VisualCritiqueNote(BaseModel):
    """Advisory-only virtual judge & render critique (never overrides deterministic gates)."""

    advisory_only: bool = True
    model: str | None = None
    verdict: Literal["PASS", "WARN", "FAIL"] | None = None
    assembly_passed: bool | None = None
    assembly_checks: list[FeatureCheckResult] = Field(default_factory=list)
    rubric: dict[str, str] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    cannot_verify_without_printer: list[str] = Field(default_factory=list)
    render_plate_path: str | None = None
    summary: str = ""


class GateReport(BaseModel):
    artifact_label: str
    artifact_role: ArtifactRole
    passed: bool
    effective_min_wall_mm: float
    feature_checks: list[FeatureCheckResult]
    mesh_check: MeshCheckResult
    visual_critique: VisualCritiqueNote | None = None
    failure_reasons: list[str] = Field(default_factory=list)


class ArtifactRecord(BaseModel):
    label: str
    role: ArtifactRole
    shim_thickness_mm: float | None = None
    bore_diameter_mm: float | None = None
    bore_flat_thickness_mm: float | None = None
    stl_path: str
    step_path: str | None = None
    cad_backend: str
    gate_report: GateReport


class BuildManifest(BaseModel):
    """Regenerable build manifest written alongside STL and STEP exports."""

    schema_version: str = "0.2.0"
    build_id: str
    template_name: str
    template_version: str
    created_at_utc: str
    params_hash: str
    printer_profile: PrinterProfile
    inputs: CradleShimInput | DShaftKnobInput
    clearance_plan: CradleShimClearancePlan | DShaftKnobClearancePlan
    artifacts: list[ArtifactRecord]
    evidence_ids: list[str] = Field(default_factory=list)
    source_coupon_trial_id: str | None = None
    selected_coupon_variant: str | None = None
    intended_print_orientation: str = "flat_front"
    print_condition_mismatches: list[str] = Field(default_factory=list)
    geometry_mismatches: list[str] = Field(default_factory=list)
    all_gates_passed: bool
    fit_readiness: FitReadiness
    next_step: str


def upgrade_manifest_dict(raw: dict) -> dict:
    """Upgrade a pre-v0.2.0 manifest JSON dict (e.g. from commit 3684f61) to current schema."""
    data = dict(raw)
    plan = dict(data.get("clearance_plan") or {})
    inputs = data.get("inputs") or {}
    profile = data.get("printer_profile") or {}
    u_print = float(profile.get("u_print_mm", 0.2))

    # Backfill v0.1.0 lateral clearance fields from stored inputs + shim_width_mm
    if "lateral_clearance_nom_mm" not in plan and "shim_width_mm" in plan:
        slot_w = float(inputs.get("slot_width_mm", plan["shim_width_mm"]))
        slot_w_u = float(inputs.get("slot_width_u_mm", 0.5))
        shim_w = float(plan["shim_width_mm"])
        lat_nom = round(slot_w - shim_w, 6)
        lat_min = round((slot_w - slot_w_u) - (shim_w + u_print), 6)
        lat_max = round((slot_w + slot_w_u) - (shim_w - u_print), 6)
        plan["lateral_clearance_nom_mm"] = lat_nom
        plan["lateral_clearance_min_mm"] = lat_min
        plan["lateral_clearance_max_mm"] = lat_max
        plan["lateral_binding_risk"] = lat_min < 0.2

    # Backfill v0.1.0 insertion-depth margin fields from stored inputs + shim_height_mm
    if "depth_margin_nom_mm" not in plan and "shim_height_mm" in plan:
        ins_d = float(inputs.get("insertion_depth_mm", plan["shim_height_mm"]))
        ins_d_u = float(inputs.get("insertion_depth_u_mm", 0.5))
        shim_h = float(plan["shim_height_mm"])
        dm_nom = round(ins_d - shim_h, 6)
        dm_min = round((ins_d - ins_d_u) - (shim_h + u_print), 6)
        dm_max = round((ins_d + ins_d_u) - (shim_h - u_print), 6)
        plan["depth_margin_nom_mm"] = dm_nom
        plan["depth_margin_min_mm"] = dm_min
        plan["depth_margin_max_mm"] = dm_max
        plan["depth_bottoming_risk"] = dm_min < 0.0

    data["clearance_plan"] = plan

    if "intended_print_orientation" not in data:
        claim = plan.get("coupon_claim") or {}
        data["intended_print_orientation"] = claim.get("print_orientation", "flat_front")

    if "fit_readiness" not in data:
        all_passed = bool(data.get("all_gates_passed", False))
        any_risk = bool(
            plan.get("binding_risk", False)
            or plan.get("lateral_binding_risk", False)
            or plan.get("depth_bottoming_risk", False)
        )
        if not all_passed:
            data["fit_readiness"] = "BLOCKED"
        elif any_risk:
            data["fit_readiness"] = "COUPON_REQUIRED"
        else:
            data["fit_readiness"] = "READY_WORST_CASE_CLEAR"

    if "next_step" not in data:
        data["next_step"] = (
            "Loaded pre-upgrade manifest (v0.1.0); verify coupon fit before printing full_shim."
            if data["fit_readiness"] == "COUPON_REQUIRED"
            else "Loaded pre-upgrade manifest (v0.1.0)."
        )

    return data


def derive_trial_verdict(
    *,
    seats_fully: bool,
    play_removed: bool,
    removable_by_hand: bool,
) -> TrialVerdict:
    """Derive canonical physical-fit verdict from structured observations."""
    if seats_fully and play_removed and removable_by_hand:
        return "PASS"
    if seats_fully:
        return "NEEDS_ADJUSTMENT"
    return "FAIL"


def check_trial_consistency(
    *,
    seats_fully: bool,
    play_removed: bool,
    removable_by_hand: bool,
    verdict: TrialVerdict,
    verdict_override_reason: str = "",
) -> list[str]:
    """Return consistency error messages for a trial's observations vs. verdict."""
    issues: list[str] = []
    derived = derive_trial_verdict(
        seats_fully=seats_fully,
        play_removed=play_removed,
        removable_by_hand=removable_by_hand,
    )
    if verdict != derived:
        if not verdict_override_reason.strip():
            issues.append(
                f"Contradictory trial verdict '{verdict}' for observations "
                f"(seats_fully={seats_fully}, play_removed={play_removed}, "
                f"removable_by_hand={removable_by_hand}); expected '{derived}'. "
                "Omit --verdict to derive automatically or supply a non-empty override reason."
            )
        if verdict == "PASS" and not seats_fully:
            issues.append("Cannot override verdict to PASS when seats_fully is False.")
    return issues


class PrintTrialRecord(BaseModel):
    """Physical print trial logged separately for coupon vs. full part."""

    id: str
    part_build_id: str
    artifact_role: ArtifactRole
    variant_label: str
    printer_profile_id: str
    material: str
    print_orientation: str
    slicer_profile: str
    slicer_estimate_seconds: int | None = Field(default=None, ge=0)
    seats_fully: bool
    play_removed: bool
    removable_by_hand: bool
    verdict: TrialVerdict
    verdict_override_reason: str = ""
    notes: str = ""
    legacy_unvalidated: bool = False
    consistency_issues: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_verdict_consistency(self) -> PrintTrialRecord:
        issues = check_trial_consistency(
            seats_fully=self.seats_fully,
            play_removed=self.play_removed,
            removable_by_hand=self.removable_by_hand,
            verdict=self.verdict,
            verdict_override_reason=self.verdict_override_reason,
        )
        if self.legacy_unvalidated:
            self.consistency_issues = issues
            return self
        if issues:
            raise ValueError(" ".join(issues))
        self.consistency_issues = []
        return self
