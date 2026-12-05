"""Template #2: D-Shaft Replacement Knob (`d_shaft_knob`).

Orientation (`cap_down_bore_up`, zero overhangs, zero supports):
  - Centered on XY = (0, 0), Z in [0, total_height_mm]
  - Solid closed top cap on build plate: Z in [0, top_cap_thickness_mm]
  - Blind D-shaped shaft bore opening upward: Z in [top_cap_thickness_mm, total_height_mm]
  - D-flat chord occupies X in [flat_x_mm, bore_radius_mm] where
    flat_x_mm = bore_flat_thickness_mm - bore_radius_mm.

Exports `.stl`, editable `.step` via `build123d`, and a regenerable `manifest.json`,
and enforces feature-level bore diameter, D-flat presence, and blind-depth checks
via `cad_gate.evaluate_knob_artifact`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from spider_forge.cad_gate import evaluate_knob_artifact
from spider_forge.db import get_part_build, get_print_trial, save_part_build
from spider_forge.schemas import (
    ArtifactRecord,
    BuildManifest,
    DShaftKnobClearancePlan,
    DShaftKnobInput,
    FitReadiness,
    PrinterProfile,
)
from spider_forge.templates.base import KnobGeometrySpec
from spider_forge.templates.cradle_shim import compare_print_conditions, has_build123d
from spider_forge.tolerance import plan_d_shaft_knob

TEMPLATE_NAME = "d_shaft_knob"
TEMPLATE_VERSION = "1.0.0"


def _export_knob_with_build123d(
    spec: KnobGeometrySpec,
    stl_path: Path,
    step_path: Path,
    *,
    omit_d_flat: bool = False,
) -> dict[str, float]:
    """Compile exact OpenCASCADE B-rep D-shaft knob and export STEP + STL."""
    from build123d import Align, Box, Cylinder, Location, export_step, export_stl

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

    if omit_d_flat:
        bore_cut = cyl_cut
    else:
        chord_keep = Location(
            (spec.flat_x_mm, -spec.bore_radius_mm - 1.0, spec.top_cap_thickness_mm - 0.5)
        ) * Box(
            spec.bore_diameter_mm + 2.0,
            spec.bore_diameter_mm + 2.0,
            spec.bore_depth_mm + 2.0,
            align=(Align.MIN, Align.MIN, Align.MIN),
        )
        bore_cut = cyl_cut - chord_keep

    solid = outer - bore_cut

    stl_path.parent.mkdir(parents=True, exist_ok=True)
    export_stl(solid, str(stl_path))
    export_step(solid, str(step_path))

    bb = solid.bounding_box()
    return {
        "solid_bbox_x": round(float(bb.size.X), 6),
        "solid_bbox_y": round(float(bb.size.Y), 6),
        "solid_bbox_z": round(float(bb.size.Z), 6),
        "solid_volume_mm3": round(float(solid.volume), 6),
    }


def build_knob_spec_for_full_part(
    plan: DShaftKnobClearancePlan,
    *,
    bore_diameter_override_mm: float | None = None,
    bore_flat_override_mm: float | None = None,
) -> KnobGeometrySpec:
    bore_d = (
        round(bore_diameter_override_mm, 6)
        if bore_diameter_override_mm is not None
        else plan.nominal_bore_diameter_mm
    )
    bore_f = (
        round(bore_flat_override_mm, 6)
        if bore_flat_override_mm is not None
        else plan.nominal_bore_flat_thickness_mm
    )
    return KnobGeometrySpec(
        label="full_knob",
        role="full_part",
        outer_diameter_mm=plan.knob_outer_diameter_mm,
        total_height_mm=plan.knob_height_mm,
        bore_diameter_mm=bore_d,
        bore_flat_thickness_mm=bore_f,
        bore_depth_mm=plan.bore_depth_mm,
        top_cap_thickness_mm=plan.top_cap_thickness_mm,
    )


def build_knob_specs_for_coupons(plan: DShaftKnobClearancePlan) -> list[KnobGeometrySpec]:
    specs: list[KnobGeometrySpec] = []
    for variant in plan.coupon_variants:
        if not variant.printable:
            continue
        specs.append(
            KnobGeometrySpec(
                label=f"coupon_{variant.label}",
                role="coupon",
                outer_diameter_mm=plan.coupon_outer_diameter_mm,
                total_height_mm=plan.knob_height_mm,
                bore_diameter_mm=variant.bore_diameter_mm,
                bore_flat_thickness_mm=variant.bore_flat_thickness_mm,
                bore_depth_mm=plan.bore_depth_mm,
                top_cap_thickness_mm=plan.top_cap_thickness_mm,
            )
        )
    return specs


def compute_knob_params_hash(
    inputs: DShaftKnobInput,
    profile: PrinterProfile,
    *,
    source_coupon_trial_id: str | None = None,
    bore_diameter_override_mm: float | None = None,
) -> str:
    payload = {
        "template_name": TEMPLATE_NAME,
        "template_version": TEMPLATE_VERSION,
        "inputs": inputs.model_dump(mode="json"),
        "printer_profile": profile.model_dump(mode="json"),
        "source_coupon_trial_id": source_coupon_trial_id,
        "bore_diameter_override_mm": bore_diameter_override_mm,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def compare_knob_coupon_geometry(
    *,
    source_manifest: BuildManifest,
    source_coupon: ArtifactRecord,
    full_spec: KnobGeometrySpec,
    bbox_tolerance_mm: float = 0.2,
) -> list[str]:
    """Verify source coupon gate passed and reproduced bore depth + D-flat match promoted knob."""
    mismatches: list[str] = []
    if not source_coupon.gate_report.passed:
        reasons = ", ".join(source_coupon.gate_report.failure_reasons) or "gate_report.passed=False"
        mismatches.append(f"source_coupon_gate_failed: {reasons}")

    coupon_h = float(source_coupon.gate_report.mesh_check.bbox_mm[2])
    if abs(coupon_h - full_spec.total_height_mm) > bbox_tolerance_mm:
        mismatches.append(
            f"total_height: coupon={coupon_h:.2f} mm vs full_part={full_spec.total_height_mm:.2f} mm"
        )

    d_flat_verified = any(
        fc.name == "d_flat_present" and fc.passed
        for fc in source_coupon.gate_report.feature_checks
    )
    if not d_flat_verified:
        mismatches.append("d_flat_present: not verified on source coupon")

    depth_verified = any(
        fc.name == "bore_depth_stop" and fc.passed
        for fc in source_coupon.gate_report.feature_checks
    )
    if not depth_verified:
        mismatches.append("bore_depth_stop: not verified on source coupon")

    src_plan = source_manifest.clearance_plan
    if isinstance(src_plan, DShaftKnobClearancePlan):
        if abs(src_plan.bore_depth_mm - full_spec.bore_depth_mm) > bbox_tolerance_mm:
            mismatches.append(
                f"bore_depth: coupon={src_plan.bore_depth_mm:.2f} mm vs full_part={full_spec.bore_depth_mm:.2f} mm"
            )
    return mismatches


def _compute_knob_readiness(
    *,
    all_gates_passed: bool,
    plan: DShaftKnobClearancePlan,
    source_coupon_trial_id: str | None,
    selected_coupon_variant: str | None,
    print_condition_mismatches: list[str] | None = None,
    geometry_mismatches: list[str] | None = None,
) -> tuple[FitReadiness, str]:
    cond_mismatches = print_condition_mismatches or []
    geom_mismatches = geometry_mismatches or []
    if not all_gates_passed:
        return (
            "BLOCKED",
            "One or more deterministic CAD/mesh gates failed; inspect gate_report.failure_reasons before printing.",
        )
    if source_coupon_trial_id is not None:
        all_mismatches = [*cond_mismatches, *geom_mismatches]
        if all_mismatches:
            return (
                "COUPON_REQUIRED",
                f"CAD/mesh gates passed, but source coupon trial '{source_coupon_trial_id}' "
                f"does not match promoted full_knob ({'; '.join(all_mismatches)}). "
                "Print and record a passing coupon under matching settings before awarding READY_FROM_COUPON.",
            )
        return (
            "READY_FROM_COUPON",
            f"CAD/mesh gates passed using verified coupon trial '{source_coupon_trial_id}' "
            f"({selected_coupon_variant}, bore={plan.nominal_bore_diameter_mm:.2f} mm, "
            f"flat={plan.nominal_bore_flat_thickness_mm:.2f} mm) under matching print conditions. "
            "Slice and print full_knob, then log the full_part trial in SQLite.",
        )
    if plan.binding_risk:
        return (
            "COUPON_REQUIRED",
            f"CAD/mesh gates passed, but worst-case bore/flat clearance is "
            f"bore={plan.bore_clearance_min_mm:.2f} mm, flat={plan.flat_clearance_min_mm:.2f} mm (binding risk). "
            "Print the full-depth D-bore coupon set first, record the winning trial, then run `promote-coupon`.",
        )
    return (
        "READY_WORST_CASE_CLEAR",
        f"CAD/mesh gates passed and worst-case D-bore clearances are non-negative "
        f"(bore C_min={plan.bore_clearance_min_mm:.2f} mm, flat C_min={plan.flat_clearance_min_mm:.2f} mm). "
        "Print a full-depth coupon to confirm grip feel or proceed directly to full_knob.",
    )


def _compile_knob_specs(
    specs: list[KnobGeometrySpec],
    out_path: Path,
    profile: PrinterProfile,
    policy: dict,
) -> list[ArtifactRecord]:
    if not has_build123d():
        raise RuntimeError(
            "d_shaft_knob requires `build123d` for cylindrical B-rep STEP/STL export."
        )
    out_path.mkdir(parents=True, exist_ok=True)
    artifacts: list[ArtifactRecord] = []
    for spec in specs:
        stl_path = out_path / f"{spec.label}.stl"
        step_path = out_path / f"{spec.label}.step"
        solid_metrics = _export_knob_with_build123d(spec, stl_path, step_path)
        gate = evaluate_knob_artifact(
            spec=spec,
            stl_path=stl_path,
            profile=profile,
            policy=policy,
            solid_metrics=solid_metrics,
        )
        artifacts.append(
            ArtifactRecord(
                label=spec.label,
                role=spec.role,
                bore_diameter_mm=spec.bore_diameter_mm,
                bore_flat_thickness_mm=spec.bore_flat_thickness_mm,
                stl_path=str(stl_path),
                step_path=str(step_path),
                cad_backend="build123d",
                gate_report=gate,
            )
        )
    return artifacts


def build_d_shaft_knob_bundle(
    inputs: DShaftKnobInput,
    profile: PrinterProfile,
    policy: dict,
    out_dir: str | Path,
    *,
    coupons_only: bool = False,
) -> BuildManifest:
    """Compile full-depth D-bore coupons (and optionally full knob), gate, and write manifest.json."""
    plan = plan_d_shaft_knob(inputs, profile, policy)
    if not plan.feasible:
        raise ValueError(
            "Cannot build d_shaft_knob — clearance/printability checks failed: "
            + "; ".join(plan.blocking_reasons)
        )

    specs = build_knob_specs_for_coupons(plan)
    if not coupons_only:
        specs.append(build_knob_spec_for_full_part(plan))

    out_path = Path(out_dir)
    artifacts = _compile_knob_specs(specs, out_path, profile, policy)
    all_passed = all(a.gate_report.passed for a in artifacts)
    fit_readiness, next_step = _compute_knob_readiness(
        all_gates_passed=all_passed,
        plan=plan,
        source_coupon_trial_id=None,
        selected_coupon_variant=None,
    )

    manifest = BuildManifest(
        build_id=f"bld_{uuid.uuid4().hex[:12]}",
        template_name=TEMPLATE_NAME,
        template_version=TEMPLATE_VERSION,
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        params_hash=compute_knob_params_hash(inputs, profile),
        printer_profile=profile,
        inputs=inputs,
        clearance_plan=plan,
        artifacts=artifacts,
        evidence_ids=list(inputs.evidence_ids),
        source_coupon_trial_id=None,
        selected_coupon_variant=None,
        intended_print_orientation="cap_down_bore_up",
        all_gates_passed=all_passed,
        fit_readiness=fit_readiness,
        next_step=next_step,
    )
    (out_path / "manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def build_full_knob_from_trial(
    conn: sqlite3.Connection,
    *,
    trial_id: str,
    out_dir: str | Path,
    policy: dict,
    intended_profile: PrinterProfile | None = None,
    intended_orientation: str | None = None,
) -> BuildManifest:
    """Promote a recorded PASS D-shaft coupon trial directly into the final full_knob."""
    trial = get_print_trial(conn, trial_id)
    if trial is None:
        raise ValueError(f"Print trial '{trial_id}' not found in database.")
    if trial.artifact_role != "coupon":
        raise ValueError(
            f"Trial '{trial_id}' has artifact_role='{trial.artifact_role}'; "
            "only a 'coupon' trial can be promoted to a full knob."
        )
    if trial.legacy_unvalidated or trial.consistency_issues:
        raise ValueError(
            f"Trial '{trial_id}' has contradictory legacy observations "
            f"({'; '.join(trial.consistency_issues)}) and is ineligible for promotion."
        )
    if trial.verdict != "PASS":
        raise ValueError(
            f"Trial '{trial_id}' has verdict='{trial.verdict}'; "
            "only a PASS coupon trial can be promoted to a full knob."
        )

    source_manifest = get_part_build(conn, trial.part_build_id)
    if source_manifest is None or not isinstance(source_manifest.inputs, DShaftKnobInput):
        raise ValueError(
            f"Source build '{trial.part_build_id}' is not a valid d_shaft_knob build."
        )

    matching_coupon = None
    for art in source_manifest.artifacts:
        if art.role != "coupon":
            continue
        short_name = art.label.removeprefix("coupon_")
        if trial.variant_label in (art.label, short_name):
            matching_coupon = art
            break
    if (
        matching_coupon is None
        or matching_coupon.bore_diameter_mm is None
        or matching_coupon.bore_flat_thickness_mm is None
    ):
        raise ValueError(
            f"Coupon variant '{trial.variant_label}' not found in source build '{source_manifest.build_id}'."
        )

    winning_bore_d = matching_coupon.bore_diameter_mm
    winning_bore_f = matching_coupon.bore_flat_thickness_mm
    profile = intended_profile if intended_profile is not None else source_manifest.printer_profile
    orientation = (
        intended_orientation
        if intended_orientation is not None
        else source_manifest.intended_print_orientation
    )
    inputs = source_manifest.inputs

    mismatches = compare_print_conditions(
        trial_printer_profile_id=trial.printer_profile_id,
        trial_material=trial.material,
        trial_orientation=trial.print_orientation,
        trial_slicer_profile=trial.slicer_profile,
        intended_profile=profile,
        intended_orientation=orientation,
        source_profile=source_manifest.printer_profile,
    )

    plan = plan_d_shaft_knob(
        inputs,
        profile,
        policy,
        override_bore_diameter_mm=winning_bore_d,
        override_bore_flat_thickness_mm=winning_bore_f,
    )
    if not plan.feasible:
        raise ValueError(
            f"Cannot promote coupon '{trial.variant_label}' (bore={winning_bore_d:.2f} mm): "
            + "; ".join(plan.blocking_reasons)
        )

    full_spec = build_knob_spec_for_full_part(
        plan,
        bore_diameter_override_mm=winning_bore_d,
        bore_flat_override_mm=winning_bore_f,
    )
    bbox_tol = float(
        policy["templates"]["d_shaft_knob"]["clearance_policy"]["bbox_tolerance_mm"]
    )
    geom_mismatches = compare_knob_coupon_geometry(
        source_manifest=source_manifest,
        source_coupon=matching_coupon,
        full_spec=full_spec,
        bbox_tolerance_mm=bbox_tol,
    )

    out_path = Path(out_dir)
    artifacts = _compile_knob_specs([full_spec], out_path, profile, policy)
    all_passed = all(a.gate_report.passed for a in artifacts)
    fit_readiness, next_step = _compute_knob_readiness(
        all_gates_passed=all_passed,
        plan=plan,
        source_coupon_trial_id=trial.id,
        selected_coupon_variant=trial.variant_label,
        print_condition_mismatches=mismatches,
        geometry_mismatches=geom_mismatches,
    )

    manifest = BuildManifest(
        build_id=f"bld_{uuid.uuid4().hex[:12]}",
        template_name=TEMPLATE_NAME,
        template_version=TEMPLATE_VERSION,
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        params_hash=compute_knob_params_hash(
            inputs,
            profile,
            source_coupon_trial_id=trial.id,
            bore_diameter_override_mm=winning_bore_d,
        ),
        printer_profile=profile,
        inputs=inputs,
        clearance_plan=plan,
        artifacts=artifacts,
        evidence_ids=list(inputs.evidence_ids),
        source_coupon_trial_id=trial.id,
        selected_coupon_variant=trial.variant_label,
        intended_print_orientation=orientation,
        print_condition_mismatches=mismatches,
        geometry_mismatches=geom_mismatches,
        all_gates_passed=all_passed,
        fit_readiness=fit_readiness,
        next_step=next_step,
    )
    (out_path / "manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    save_part_build(conn, manifest)
    return manifest
