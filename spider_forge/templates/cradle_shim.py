"""Golden Weekend-1 template: Cradle Spacer / Adapter Shim (`cradle_shim`).

Orientation (`flat_front`, zero overhangs, zero supports):
  - X in [0, width_mm]: slot width axis
  - Y in [0, height_mm]: vertical insertion axis (Y=0 bottom ledge, Y=height top rim)
  - Z in [0, mating_thickness_mm]: shim thickness axis (Z=0 smooth phone-contact face on build plate)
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
import struct
import uuid
from datetime import datetime, timezone
from pathlib import Path

from spider_forge.cad_gate import evaluate_shim_artifact
from spider_forge.schemas import (
    ArtifactRecord,
    BuildManifest,
    CradleShimClearancePlan,
    CradleShimInput,
    PrinterProfile,
)
from spider_forge.templates.base import ShimGeometrySpec
from spider_forge.tolerance import plan_cradle_shim

TEMPLATE_NAME = "cradle_shim"
TEMPLATE_VERSION = "1.0.0"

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


def _voxel_grid_manifold_triangles(spec: ShimGeometrySpec) -> list[Tri]:
    """Generate an exact, watertight, outward-wound triangle mesh for the shim.

    Decomposes the orthogonal prism geometry into a conformant non-overlapping
    grid of cells along (X, Y, Z) and emits only exterior boundary faces so
    every shared edge has exactly two oppositely oriented half-edges.
    """
    w = spec.width_mm
    h = spec.height_mm
    s = spec.mating_thickness_mm
    lip_h = spec.retainer_lip_height_mm
    lip_d = spec.retainer_lip_depth_mm
    cw = spec.cable_cutout_width_mm or 0.0
    ch = spec.cable_cutout_height_mm if cw > 0 else 0.0

    xs = [0.0, w]
    if cw > 0:
        x_lo = round((w - cw) / 2.0, 6)
        x_hi = round((w + cw) / 2.0, 6)
        xs = sorted({0.0, x_lo, x_hi, w})

    ys_set = {0.0, h}
    if ch > 0:
        ys_set.add(round(ch, 6))
    if lip_h > 0 and lip_d > 0:
        ys_set.add(round(h - lip_h, 6))
    ys = sorted(ys_set)

    zs_set = {0.0, s}
    if lip_h > 0 and lip_d > 0:
        zs_set.add(round(s + lip_d, 6))
    zs = sorted(zs_set)

    nx, ny, nz = len(xs) - 1, len(ys) - 1, len(zs) - 1

    def occupied(ix: int, iy: int, iz: int) -> bool:
        if ix < 0 or ix >= nx or iy < 0 or iy >= ny or iz < 0 or iz >= nz:
            return False
        xm = 0.5 * (xs[ix] + xs[ix + 1])
        ym = 0.5 * (ys[iy] + ys[iy + 1])
        zm = 0.5 * (zs[iz] + zs[iz + 1])

        if zm < s:
            if cw > 0 and ym < ch:
                x_lo = (w - cw) / 2.0
                x_hi = (w + cw) / 2.0
                if x_lo < xm < x_hi:
                    return False
            return True
        # Above z = s: only occupied in the top retainer lip region.
        return lip_h > 0 and lip_d > 0 and ym > (h - lip_h)

    tris: list[Tri] = []

    def add_quad(p0: Vec3, p1: Vec3, p2: Vec3, p3: Vec3) -> None:
        tris.append((p0, p1, p2))
        tris.append((p0, p2, p3))

    for ix in range(nx):
        x0, x1 = xs[ix], xs[ix + 1]
        for iy in range(ny):
            y0, y1 = ys[iy], ys[iy + 1]
            for iz in range(nz):
                if not occupied(ix, iy, iz):
                    continue
                z0, z1 = zs[iz], zs[iz + 1]
                # -X face (normal -1, 0, 0)
                if not occupied(ix - 1, iy, iz):
                    add_quad((x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0))
                # +X face (normal +1, 0, 0)
                if not occupied(ix + 1, iy, iz):
                    add_quad((x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1))
                # -Y face (normal 0, -1, 0)
                if not occupied(ix, iy - 1, iz):
                    add_quad((x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1))
                # +Y face (normal 0, +1, 0)
                if not occupied(ix, iy + 1, iz):
                    add_quad((x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0))
                # -Z face (normal 0, 0, -1)
                if not occupied(ix, iy, iz - 1):
                    add_quad((x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0))
                # +Z face (normal 0, 0, +1)
                if not occupied(ix, iy, iz + 1):
                    add_quad((x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1))
    return tris


def _export_with_build123d(
    spec: ShimGeometrySpec,
    stl_path: Path,
    step_path: Path,
) -> dict[str, float]:
    """Compile exact OpenCASCADE B-rep solid via build123d and export STEP + STL."""
    from build123d import Align, Box, Location, export_step, export_stl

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
    tris = _voxel_grid_manifold_triangles(spec)
    _write_binary_stl(stl_path, tris, f"Spider Forge {TEMPLATE_NAME} {TEMPLATE_VERSION} {spec.label}")
    bx, by, bz = spec.expected_bbox_mm
    return {
        "solid_bbox_x": bx,
        "solid_bbox_y": by,
        "solid_bbox_z": bz,
    }


def build_shim_spec_for_full_part(plan: CradleShimClearancePlan) -> ShimGeometrySpec:
    cutout_w = plan.cable_cutout_width_mm
    cutout_h = round(min(10.0, plan.shim_height_mm * 0.35), 6) if cutout_w else 0.0
    return ShimGeometrySpec(
        label="full_shim",
        role="full_part",
        width_mm=plan.shim_width_mm,
        height_mm=plan.shim_height_mm,
        mating_thickness_mm=plan.nominal_shim_thickness_mm,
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
) -> str:
    payload = {
        "template_name": TEMPLATE_NAME,
        "template_version": TEMPLATE_VERSION,
        "inputs": inputs.model_dump(mode="json"),
        "printer_profile": profile.model_dump(mode="json"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_cradle_shim_bundle(
    inputs: CradleShimInput,
    profile: PrinterProfile,
    policy: dict,
    out_dir: str | Path,
    *,
    force_stdlib_cad: bool = False,
) -> BuildManifest:
    """Compile full shim + printable coupon variants, run cad_gate, and write manifest.json."""
    plan = plan_cradle_shim(inputs, profile, policy)
    if not plan.feasible:
        raise ValueError(
            "Cannot build cradle_shim — clearance/printability checks failed: "
            + "; ".join(plan.blocking_reasons)
        )

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    use_b123d = (not force_stdlib_cad) and has_build123d()
    backend_name = "build123d" if use_b123d else "stdlib_manifold_stl"

    specs = [*build_shim_specs_for_coupons(plan), build_shim_spec_for_full_part(plan)]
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
        all_gates_passed=all(a.gate_report.passed for a in artifacts),
    )

    manifest_path = out_path / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return manifest
