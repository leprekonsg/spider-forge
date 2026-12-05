"""Golden Weekend-1 template: Cradle Spacer / Adapter Shim (`cradle_shim`).

Orientation (`flat_front`, zero overhangs except optional small 0.6 mm lead-in chamfer):
  - X in [0, width_mm]: slot width axis
  - Y in [0, height_mm]: vertical insertion axis (Y=0 bottom ledge, Y=height top rim)
  - Z in [0, mating_thickness_mm]: shim thickness axis (Z=0 smooth phone-contact face on build plate)
  - Optional 45-degree top lead-in chamfer along edge (Y=height, Z=0) for smooth device insertion
  - Optional top retainer lip: Y in [height - lip_h, height], Z in [S, S + lip_d]
  - Optional bottom cable cutout (full part only): centered X notch at Y in [0, cutout_h]

Exports both `.stl` and `.step` when `build123d` is installed, with an exact
closed-manifold binary-STL fallback when running in a lightweight environment.
Every build also writes a regenerable `manifest.json` alongside the CAD files.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import struct
import uuid
from datetime import datetime, timezone
from pathlib import Path

from spider_forge.cad_gate import evaluate_shim_artifact
from spider_forge.db import get_part_build, get_print_trial, save_part_build
from spider_forge.schemas import (
    ArtifactRecord,
    BuildManifest,
    CradleShimClearancePlan,
    CradleShimInput,
    FitReadiness,
    PrinterProfile,
)
from spider_forge.templates.base import ShimGeometrySpec
from spider_forge.tolerance import plan_cradle_shim

TEMPLATE_NAME = "cradle_shim"
TEMPLATE_VERSION = "1.1.0"

Vec2 = tuple[float, float]
Vec3 = tuple[float, float, float]
Tri = tuple[Vec3, Vec3, Vec3]


def has_build123d() -> bool:
    try:
        import build123d  # noqa: F401
        return True
    except ImportError:
        return False


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _unit_normal(v0: Vec3, v1: Vec3, v2: Vec3) -> Vec3:
    n = _cross(_sub(v1, v0), _sub(v2, v0))
    mag = math.sqrt(n[0] * n[0] + n[1] * n[1] + n[2] * n[2])
    if mag <= 1e-12:
        return (0.0, 0.0, 0.0)
    return (n[0] / mag, n[1] / mag, n[2] / mag)


def _write_binary_stl(path: Path, triangles: list[Tri], header_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = header_text.encode("ascii", errors="ignore")[:80].ljust(80, b"\0")
    buf = bytearray(header)
    buf.extend(struct.pack("<I", len(triangles)))
    for v0, v1, v2 in triangles:
        n = _unit_normal(v0, v1, v2)
        buf.extend(
            struct.pack(
                "<12fH",
                n[0], n[1], n[2],
                v0[0], v0[1], v0[2],
                v1[0], v1[1], v1[2],
                v2[0], v2[1], v2[2],
                0,
            )
        )
    path.write_bytes(bytes(buf))


def _cross2(o: Vec2, a: Vec2, b: Vec2) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _point_in_tri2(p: Vec2, a: Vec2, b: Vec2, c: Vec2) -> bool:
    eps = 1e-9
    return (
        _cross2(a, b, p) >= -eps
        and _cross2(b, c, p) >= -eps
        and _cross2(c, a, p) >= -eps
    )


def _triangulate_ccw_polygon(poly: list[Vec2]) -> list[tuple[Vec2, Vec2, Vec2]]:
    """Ear-clipping triangulation for a simple CCW 2D polygon."""
    pts = list(poly)
    tris: list[tuple[Vec2, Vec2, Vec2]] = []
    guard = 0
    while len(pts) > 3 and guard < 1000:
        guard += 1
        n = len(pts)
        clipped = False
        for i in range(n):
            a = pts[(i - 1) % n]
            b = pts[i]
            c = pts[(i + 1) % n]
            if _cross2(a, b, c) <= 1e-9:
                continue
            if any(
                _point_in_tri2(pts[j], a, b, c)
                for j in range(n)
                if j not in ((i - 1) % n, i, (i + 1) % n)
            ):
                continue
            tris.append((a, b, c))
            del pts[i]
            clipped = True
            break
        if not clipped:
            raise ValueError("Failed to triangulate shim 2D profile polygon")
    if len(pts) == 3:
        tris.append((pts[0], pts[1], pts[2]))
    return tris


def _profile_yz_ccw(
    *,
    y_start: float,
    height_mm: float,
    mating_thickness_mm: float,
    retainer_lip_height_mm: float,
    retainer_lip_depth_mm: float,
    lead_in_chamfer_mm: float,
) -> list[Vec2]:
    """Build CCW 2D cross-section polygon in (Y, Z) for the shim extrusion."""
    pts: list[Vec2] = [(y_start, 0.0)]
    if lead_in_chamfer_mm > 0:
        pts.append((round(height_mm - lead_in_chamfer_mm, 6), 0.0))
        pts.append((height_mm, lead_in_chamfer_mm))
    else:
        pts.append((height_mm, 0.0))

    if retainer_lip_height_mm > 0 and retainer_lip_depth_mm > 0:
        z_top = round(mating_thickness_mm + retainer_lip_depth_mm, 6)
        y_lip = round(height_mm - retainer_lip_height_mm, 6)
        pts.append((height_mm, z_top))
        pts.append((y_lip, z_top))
        pts.append((y_lip, mating_thickness_mm))
    else:
        pts.append((height_mm, mating_thickness_mm))

    pts.append((y_start, mating_thickness_mm))
    return pts


def _extrude_yz_segment(
    poly: list[Vec2],
    x0: float,
    x1: float,
    *,
    cap_minus_x: bool,
    cap_plus_x: bool,
    skip_edges: set[tuple[Vec2, Vec2]] | None = None,
) -> list[Tri]:
    """Extrude a CCW (Y, Z) polygon from x0 to x1 with outward-facing normals."""
    tris: list[Tri] = []
    skip = skip_edges or set()

    if cap_minus_x or cap_plus_x:
        cap_tris = _triangulate_ccw_polygon(poly)
        for a, b, c in cap_tris:
            if cap_plus_x:
                tris.append(((x1, a[0], a[1]), (x1, b[0], b[1]), (x1, c[0], c[1])))
            if cap_minus_x:
                tris.append(((x0, a[0], a[1]), (x0, c[0], c[1]), (x0, b[0], b[1])))

    n = len(poly)
    for i in range(n):
        p0 = poly[i]
        p1 = poly[(i + 1) % n]
        if (p0, p1) in skip:
            continue
        tris.append(((x0, p0[0], p0[1]), (x0, p1[0], p1[1]), (x1, p1[0], p1[1])))
        tris.append(((x0, p0[0], p0[1]), (x1, p1[0], p1[1]), (x1, p0[0], p0[1])))
    return tris


def _shim_manifold_triangles(spec: ShimGeometrySpec) -> list[Tri]:
    """Generate an exact, watertight, outward-wound triangle mesh matching build123d."""
    w = spec.width_mm
    h = spec.height_mm
    s = spec.mating_thickness_mm
    lip_h = spec.retainer_lip_height_mm
    lip_d = spec.retainer_lip_depth_mm
    chf = spec.lead_in_chamfer_mm
    cw = spec.cable_cutout_width_mm or 0.0
    ch = spec.cable_cutout_height_mm if cw > 0 else 0.0

    if cw <= 0 or ch <= 0:
        poly = _profile_yz_ccw(
            y_start=0.0,
            height_mm=h,
            mating_thickness_mm=s,
            retainer_lip_height_mm=lip_h,
            retainer_lip_depth_mm=lip_d,
            lead_in_chamfer_mm=chf,
        )
        return _extrude_yz_segment(poly, 0.0, w, cap_minus_x=True, cap_plus_x=True)

    # Conformant split at Y = ch across X = [0, x_lo, x_hi, w]: zero T-junctions.
    x_lo = round((w - cw) / 2.0, 6)
    x_hi = round((w + cw) / 2.0, 6)
    tris: list[Tri] = []

    upper_poly = _profile_yz_ccw(
        y_start=ch,
        height_mm=h,
        mating_thickness_mm=s,
        retainer_lip_height_mm=lip_h,
        retainer_lip_depth_mm=lip_d,
        lead_in_chamfer_mm=chf,
    )
    upper_bottom_edge = ((ch, s), (ch, 0.0))
    # Left, middle (cable roof), right upper segments
    tris.extend(
        _extrude_yz_segment(
            upper_poly, 0.0, x_lo, cap_minus_x=True, cap_plus_x=False, skip_edges={upper_bottom_edge}
        )
    )
    tris.extend(
        _extrude_yz_segment(
            upper_poly, x_lo, x_hi, cap_minus_x=False, cap_plus_x=False, skip_edges=set()
        )
    )
    tris.extend(
        _extrude_yz_segment(
            upper_poly, x_hi, w, cap_minus_x=False, cap_plus_x=True, skip_edges={upper_bottom_edge}
        )
    )

    # Left and right lower legs (glued to upper segments along Y = ch)
    leg_poly: list[Vec2] = [(0.0, 0.0), (ch, 0.0), (ch, s), (0.0, s)]
    leg_top_edge = ((ch, 0.0), (ch, s))
    tris.extend(
        _extrude_yz_segment(
            leg_poly, 0.0, x_lo, cap_minus_x=True, cap_plus_x=True, skip_edges={leg_top_edge}
        )
    )
    tris.extend(
        _extrude_yz_segment(
            leg_poly, x_hi, w, cap_minus_x=True, cap_plus_x=True, skip_edges={leg_top_edge}
        )
    )
    return tris


def _export_with_build123d(
    spec: ShimGeometrySpec,
    stl_path: Path,
    step_path: Path,
) -> dict[str, float]:
    """Compile exact OpenCASCADE B-rep solid via build123d and export STEP + STL."""
    from build123d import Align, Axis, Box, Location, chamfer, export_step, export_stl

    align = (Align.MIN, Align.MIN, Align.MIN)
    solid = Box(spec.width_mm, spec.height_mm, spec.mating_thickness_mm, align=align)

    if spec.retainer_lip_height_mm > 0 and spec.retainer_lip_depth_mm > 0:
        lip = Location(
            (0.0, spec.height_mm - spec.retainer_lip_height_mm, spec.mating_thickness_mm)
        ) * Box(
            spec.width_mm,
            spec.retainer_lip_height_mm,
            spec.retainer_lip_depth_mm,
            align=align,
        )
        solid = solid + lip

    if spec.cable_cutout_width_mm and spec.cable_cutout_height_mm > 0:
        x_lo = (spec.width_mm - spec.cable_cutout_width_mm) / 2.0
        cutout = Location((x_lo, 0.0, 0.0)) * Box(
            spec.cable_cutout_width_mm,
            spec.cable_cutout_height_mm,
            spec.mating_thickness_mm + spec.retainer_lip_depth_mm + 1.0,
            align=align,
        )
        solid = solid - cutout

    if spec.lead_in_chamfer_mm > 0:
        front_top_edges = [
            e
            for e in solid.edges().filter_by(Axis.X)
            if abs(float(e.center().Y) - spec.height_mm) < 1e-4
            and abs(float(e.center().Z)) < 1e-4
        ]
        if not front_top_edges:
            raise RuntimeError("Could not locate front-top lead-in edge for chamfer")
        solid = chamfer(front_top_edges, length=spec.lead_in_chamfer_mm)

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


def _export_with_stdlib_stl(spec: ShimGeometrySpec, stl_path: Path) -> dict[str, float]:
    tris = _shim_manifold_triangles(spec)
    _write_binary_stl(stl_path, tris, f"Spider Forge {TEMPLATE_NAME} {TEMPLATE_VERSION} {spec.label}")
    bx, by, bz = spec.expected_bbox_mm
    return {
        "solid_bbox_x": bx,
        "solid_bbox_y": by,
        "solid_bbox_z": bz,
    }


def build_shim_spec_for_full_part(
    plan: CradleShimClearancePlan,
    *,
    thickness_override_mm: float | None = None,
) -> ShimGeometrySpec:
    cutout_w = plan.cable_cutout_width_mm
    cutout_h = round(min(10.0, plan.shim_height_mm * 0.35), 6) if cutout_w else 0.0
    mating_s = (
        round(thickness_override_mm, 6)
        if thickness_override_mm is not None
        else plan.nominal_shim_thickness_mm
    )
    return ShimGeometrySpec(
        label="full_shim",
        role="full_part",
        width_mm=plan.shim_width_mm,
        height_mm=plan.shim_height_mm,
        mating_thickness_mm=mating_s,
        retainer_lip_height_mm=plan.retainer_lip_height_mm,
        retainer_lip_depth_mm=plan.retainer_lip_depth_mm,
        cable_cutout_width_mm=cutout_w,
        cable_cutout_height_mm=cutout_h,
        lead_in_chamfer_mm=plan.lead_in_chamfer_mm,
    )


def build_shim_specs_for_coupons(plan: CradleShimClearancePlan) -> list[ShimGeometrySpec]:
    specs: list[ShimGeometrySpec] = []
    for variant in plan.coupon_variants:
        if not variant.printable:
            continue
        specs.append(
            ShimGeometrySpec(
                label=f"coupon_{variant.label}",
                role="coupon",
                width_mm=plan.coupon_claim.coupon_width_mm,
                height_mm=plan.coupon_claim.insertion_length_mm,
                mating_thickness_mm=variant.shim_thickness_mm,
                retainer_lip_height_mm=plan.retainer_lip_height_mm,
                retainer_lip_depth_mm=plan.retainer_lip_depth_mm,
                cable_cutout_width_mm=None,
                cable_cutout_height_mm=0.0,
                lead_in_chamfer_mm=plan.lead_in_chamfer_mm,
            )
        )
    return specs


def compute_params_hash(
    inputs: CradleShimInput,
    profile: PrinterProfile,
    *,
    source_coupon_trial_id: str | None = None,
    thickness_override_mm: float | None = None,
) -> str:
    payload = {
        "template_name": TEMPLATE_NAME,
        "template_version": TEMPLATE_VERSION,
        "inputs": inputs.model_dump(mode="json"),
        "printer_profile": profile.model_dump(mode="json"),
        "source_coupon_trial_id": source_coupon_trial_id,
        "thickness_override_mm": thickness_override_mm,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _compute_readiness(
    *,
    all_gates_passed: bool,
    plan: CradleShimClearancePlan,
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
                f"does not match the promoted full_shim ({'; '.join(all_mismatches)}). "
                "Print and record a passing current coupon under matching settings and geometry "
                "before awarding READY_FROM_COUPON.",
            )
        return (
            "READY_FROM_COUPON",
            f"CAD/mesh gates passed using verified coupon trial '{source_coupon_trial_id}' "
            f"({selected_coupon_variant}, {plan.nominal_shim_thickness_mm:.2f} mm) "
            "under matching print conditions and tested coupon geometry. "
            "Slice and print full_shim, then log the full_part trial in SQLite.",
        )
    if plan.binding_risk or plan.lateral_binding_risk or plan.depth_bottoming_risk:
        return (
            "COUPON_REQUIRED",
            f"CAD/mesh gates passed, but worst-case remaining clearance is "
            f"{plan.remaining_clearance_min_mm:.2f} mm (binding risk). "
            "Print the fit-check coupon set first, record the winning coupon trial, "
            "then run `promote-coupon` to generate the final full_shim.",
        )
    return (
        "READY_WORST_CASE_CLEAR",
        f"CAD/mesh gates passed and worst-case margins are positive "
        f"(depth C_min={plan.remaining_clearance_min_mm:.2f} mm, "
        f"lateral L_min={plan.lateral_clearance_min_mm:.2f} mm, "
        f"depth margin M_min={plan.depth_margin_min_mm:.2f} mm). "
        "Print a coupon to confirm feel or proceed directly to full_shim.",
    )


def compare_coupon_geometry(
    *,
    source_manifest: BuildManifest,
    source_coupon: ArtifactRecord,
    full_spec: ShimGeometrySpec,
    bbox_tolerance_mm: float = 0.15,
) -> list[str]:
    """Compare tested geometry features and CAD gate status on the source coupon vs. promoted full shim."""
    mismatches: list[str] = []

    # 0. Source coupon's own deterministic CAD/mesh gate must have passed
    if not source_coupon.gate_report.passed:
        reasons = ", ".join(source_coupon.gate_report.failure_reasons) or "gate_report.passed=False"
        mismatches.append(f"source_coupon_gate_failed: {reasons}")

    # 1. Insertion length reproduced on the source coupon vs. promoted full shim
    coupon_height = float(source_coupon.gate_report.mesh_check.bbox_mm[1])
    if abs(coupon_height - full_spec.height_mm) > bbox_tolerance_mm:
        mismatches.append(
            f"insertion_length: coupon={coupon_height:.2f} mm vs full_part={full_spec.height_mm:.2f} mm"
        )

    # 2. Front-top lead-in chamfer: must have been genuinely verified on the source coupon
    coupon_chamfer_verified = any(
        fc.name == "lead_in_chamfer" and fc.passed
        for fc in source_coupon.gate_report.feature_checks
    )
    source_chamfer_mm = (
        float(source_manifest.clearance_plan.lead_in_chamfer_mm)
        if coupon_chamfer_verified
        else 0.0
    )
    if abs(source_chamfer_mm - full_spec.lead_in_chamfer_mm) > 0.05:
        coupon_desc = (
            f"{source_chamfer_mm:.2f} mm (verified)"
            if coupon_chamfer_verified
            else "0.00 mm (square/unverified)"
        )
        mismatches.append(
            f"lead_in_chamfer: coupon={coupon_desc} vs full_part={full_spec.lead_in_chamfer_mm:.2f} mm"
        )

    # 3. Retainer lip profile parity
    src_lip_h = float(source_manifest.clearance_plan.retainer_lip_height_mm)
    src_lip_d = float(source_manifest.clearance_plan.retainer_lip_depth_mm)
    if (
        abs(src_lip_h - full_spec.retainer_lip_height_mm) > 0.05
        or abs(src_lip_d - full_spec.retainer_lip_depth_mm) > 0.05
    ):
        mismatches.append(
            f"retainer_lip: coupon=({src_lip_h:.2f}x{src_lip_d:.2f} mm) "
            f"vs full_part=({full_spec.retainer_lip_height_mm:.2f}x{full_spec.retainer_lip_depth_mm:.2f} mm)"
        )

    return mismatches


def compare_print_conditions(
    *,
    trial_printer_profile_id: str,
    trial_material: str,
    trial_orientation: str,
    trial_slicer_profile: str,
    intended_profile: PrinterProfile,
    intended_orientation: str,
    source_profile: PrinterProfile | None = None,
) -> list[str]:
    """Compare recorded coupon trial print conditions against intended full-part settings."""
    mismatches: list[str] = []
    if trial_printer_profile_id.strip() != intended_profile.id.strip():
        mismatches.append(
            f"printer_profile_id: trial='{trial_printer_profile_id}' vs full_part='{intended_profile.id}'"
        )
    if trial_material.strip().lower() != intended_profile.material.strip().lower():
        mismatches.append(
            f"material: trial='{trial_material}' vs full_part='{intended_profile.material}'"
        )
    if trial_orientation.strip().lower() != intended_orientation.strip().lower():
        mismatches.append(
            f"print_orientation: trial='{trial_orientation}' vs full_part='{intended_orientation}'"
        )
    if trial_slicer_profile.strip().lower() != intended_profile.slicer_profile.strip().lower():
        mismatches.append(
            f"slicer_profile: trial='{trial_slicer_profile}' vs full_part='{intended_profile.slicer_profile}'"
        )
    if source_profile is not None:
        numeric_fields = (
            ("nozzle_diameter_mm", " mm"),
            ("min_wall_perimeters", ""),
            ("min_wall_mm", " mm"),
            ("u_print_mm", " mm"),
            ("layer_height_mm", " mm"),
        )
        for field_name, unit in numeric_fields:
            src_val = float(getattr(source_profile, field_name))
            dst_val = float(getattr(intended_profile, field_name))
            if abs(src_val - dst_val) > 1e-6:
                mismatches.append(
                    f"{field_name}: coupon={src_val:g}{unit} vs full_part={dst_val:g}{unit}"
                )
    return mismatches


def _compile_specs(
    specs: list[ShimGeometrySpec],
    out_path: Path,
    profile: PrinterProfile,
    policy: dict,
    *,
    force_stdlib_cad: bool = False,
) -> list[ArtifactRecord]:
    out_path.mkdir(parents=True, exist_ok=True)
    use_b123d = (not force_stdlib_cad) and has_build123d()
    backend_name = "build123d" if use_b123d else "stdlib_manifold_stl"
    artifacts: list[ArtifactRecord] = []

    for spec in specs:
        stl_path = out_path / f"{spec.label}.stl"
        step_path = (out_path / f"{spec.label}.step") if use_b123d else None
        if use_b123d and step_path is not None:
            solid_metrics = _export_with_build123d(spec, stl_path, step_path)
        else:
            solid_metrics = _export_with_stdlib_stl(spec, stl_path)

        gate = evaluate_shim_artifact(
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
                shim_thickness_mm=spec.mating_thickness_mm,
                stl_path=str(stl_path),
                step_path=str(step_path) if step_path is not None else None,
                cad_backend=backend_name,
                gate_report=gate,
            )
        )
    return artifacts


def build_cradle_shim_bundle(
    inputs: CradleShimInput,
    profile: PrinterProfile,
    policy: dict,
    out_dir: str | Path,
    *,
    coupons_only: bool = False,
    force_stdlib_cad: bool = False,
) -> BuildManifest:
    """Compile coupon variants (and optionally full shim), run cad_gate, write manifest.json."""
    plan = plan_cradle_shim(inputs, profile, policy)
    if not plan.feasible:
        raise ValueError(
            "Cannot build cradle_shim — clearance/printability checks failed: "
            + "; ".join(plan.blocking_reasons)
        )

    specs = build_shim_specs_for_coupons(plan)
    if not coupons_only:
        specs.append(build_shim_spec_for_full_part(plan))

    out_path = Path(out_dir)
    artifacts = _compile_specs(
        specs, out_path, profile, policy, force_stdlib_cad=force_stdlib_cad
    )
    all_passed = all(a.gate_report.passed for a in artifacts)
    fit_readiness, next_step = _compute_readiness(
        all_gates_passed=all_passed,
        plan=plan,
        source_coupon_trial_id=None,
        selected_coupon_variant=None,
    )

    build_id = f"bld_{uuid.uuid4().hex[:12]}"
    manifest = BuildManifest(
        build_id=build_id,
        template_name=TEMPLATE_NAME,
        template_version=TEMPLATE_VERSION,
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        params_hash=compute_params_hash(inputs, profile),
        printer_profile=profile,
        inputs=inputs,
        clearance_plan=plan,
        artifacts=artifacts,
        evidence_ids=list(inputs.evidence_ids),
        source_coupon_trial_id=None,
        selected_coupon_variant=None,
        all_gates_passed=all_passed,
        fit_readiness=fit_readiness,
        next_step=next_step,
    )
    (out_path / "manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def build_full_shim_from_trial(
    conn: sqlite3.Connection,
    *,
    trial_id: str,
    out_dir: str | Path,
    policy: dict,
    intended_profile: PrinterProfile | None = None,
    intended_orientation: str | None = None,
    force_stdlib_cad: bool = False,
) -> BuildManifest:
    """Generate a final full shim directly from a recorded PASS coupon trial.

    Carries over the winning coupon's exact shim thickness, compares the trial's
    printer profile, material, orientation, and slicer profile against the
    intended full-part settings, and withholds `READY_FROM_COUPON` (requiring a
    matching coupon) whenever any print condition differs.
    """
    trial = get_print_trial(conn, trial_id)
    if trial is None:
        raise ValueError(f"Print trial '{trial_id}' not found in database.")
    if trial.artifact_role != "coupon":
        raise ValueError(
            f"Trial '{trial_id}' has artifact_role='{trial.artifact_role}'; "
            "only a 'coupon' trial can be promoted to a full shim."
        )
    if trial.legacy_unvalidated or trial.consistency_issues:
        raise ValueError(
            f"Trial '{trial_id}' has contradictory legacy observations "
            f"({'; '.join(trial.consistency_issues)}) and is ineligible for promotion."
        )
    if trial.verdict != "PASS":
        raise ValueError(
            f"Trial '{trial_id}' has verdict='{trial.verdict}'; "
            "only a PASS coupon trial can be promoted to a full shim."
        )

    source_manifest = get_part_build(conn, trial.part_build_id)
    if source_manifest is None or not isinstance(source_manifest.inputs, CradleShimInput):
        raise ValueError(
            f"Source build '{trial.part_build_id}' for trial '{trial_id}' is not a valid cradle_shim build."
        )

    # Match the exact winning coupon artifact from the source manifest
    matching_coupon = None
    for art in source_manifest.artifacts:
        if art.role != "coupon":
            continue
        short_name = art.label.removeprefix("coupon_")
        if trial.variant_label in (art.label, short_name):
            matching_coupon = art
            break
    if matching_coupon is None or matching_coupon.shim_thickness_mm is None:
        raise ValueError(
            f"Coupon variant '{trial.variant_label}' not found in source build "
            f"'{source_manifest.build_id}'."
        )

    winning_thickness = matching_coupon.shim_thickness_mm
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

    plan = plan_cradle_shim(
        inputs,
        profile,
        policy,
        override_shim_thickness_mm=winning_thickness,
    )
    if not plan.feasible:
        raise ValueError(
            f"Cannot promote coupon '{trial.variant_label}' ({winning_thickness:.2f} mm): "
            + "; ".join(plan.blocking_reasons)
        )

    full_spec = build_shim_spec_for_full_part(
        plan, thickness_override_mm=winning_thickness
    )
    bbox_tol = float(
        policy["templates"]["cradle_shim"]["clearance_policy"]["bbox_tolerance_mm"]
    )
    geom_mismatches = compare_coupon_geometry(
        source_manifest=source_manifest,
        source_coupon=matching_coupon,
        full_spec=full_spec,
        bbox_tolerance_mm=bbox_tol,
    )

    out_path = Path(out_dir)
    artifacts = _compile_specs(
        [full_spec], out_path, profile, policy, force_stdlib_cad=force_stdlib_cad
    )
    all_passed = all(a.gate_report.passed for a in artifacts)
    fit_readiness, next_step = _compute_readiness(
        all_gates_passed=all_passed,
        plan=plan,
        source_coupon_trial_id=trial.id,
        selected_coupon_variant=trial.variant_label,
        print_condition_mismatches=mismatches,
        geometry_mismatches=geom_mismatches,
    )

    build_id = f"bld_{uuid.uuid4().hex[:12]}"
    manifest = BuildManifest(
        build_id=build_id,
        template_name=TEMPLATE_NAME,
        template_version=TEMPLATE_VERSION,
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        params_hash=compute_params_hash(
            inputs,
            profile,
            source_coupon_trial_id=trial.id,
            thickness_override_mm=winning_thickness,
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
