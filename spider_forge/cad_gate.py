"""Deterministic pre-print CAD & mesh gate.

Verifies three layers in order:
  1. Template-specific functional feature checks (mating thickness, full
     insertion length, cable cutout clearance, retainer lip geometry).
  2. Reconciled wall-thickness check from the active PrinterProfile
     (`effective_min_wall_mm = max(2 * nozzle, perimeters * nozzle, min_wall)`).
  3. Exported STL mesh integrity (`trimesh` when installed, with a strict
     half-edge manifold & signed-volume stdlib fallback).

Visual render critiques may be attached as `VisualCritiqueNote`, but they are
strictly advisory and never override deterministic feature or mesh failures.
"""

from __future__ import annotations

import struct
from collections import Counter
from pathlib import Path

from spider_forge.schemas import (
    FeatureCheckResult,
    GateReport,
    MeshCheckResult,
    PrinterProfile,
    VisualCritiqueNote,
)
from spider_forge.templates.base import KnobGeometrySpec, ShimGeometrySpec


def _quantize(v: tuple[float, float, float]) -> tuple[int, int, int]:
    return (round(v[0] * 10000), round(v[1] * 10000), round(v[2] * 10000))


def _check_stl_stdlib(
    stl_path: Path,
    expected_bbox_mm: tuple[float, float, float],
    bbox_tolerance_mm: float,
) -> MeshCheckResult:
    data = stl_path.read_bytes()
    if len(data) < 84:
        raise ValueError(f"STL file too small ({len(data)} bytes): {stl_path}")
    tri_count = struct.unpack_from("<I", data, 80)[0]
    expected_size = 84 + tri_count * 50
    if len(data) < expected_size:
        raise ValueError(
            f"Truncated binary STL: header declares {tri_count} triangles, "
            f"need {expected_size} bytes, got {len(data)}"
        )

    directed_edges: Counter[tuple[tuple[int, int, int], tuple[int, int, int]]] = Counter()
    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    signed_vol_6 = 0.0

    offset = 84
    for _ in range(tri_count):
        vals = struct.unpack_from("<12fH", data, offset)
        offset += 50
        v0 = (vals[3], vals[4], vals[5])
        v1 = (vals[6], vals[7], vals[8])
        v2 = (vals[9], vals[10], vals[11])
        for vx, vy, vz in (v0, v1, v2):
            if vx < min_x:
                min_x = vx
            if vy < min_y:
                min_y = vy
            if vz < min_z:
                min_z = vz
            if vx > max_x:
                max_x = vx
            if vy > max_y:
                max_y = vy
            if vz > max_z:
                max_z = vz

        # Divergence theorem: 6 * signed_volume = sum v0 . (v1 x v2)
        cx = v1[1] * v2[2] - v1[2] * v2[1]
        cy = v1[2] * v2[0] - v1[0] * v2[2]
        cz = v1[0] * v2[1] - v1[1] * v2[0]
        signed_vol_6 += v0[0] * cx + v0[1] * cy + v0[2] * cz

        q0, q1, q2 = _quantize(v0), _quantize(v1), _quantize(v2)
        directed_edges[(q0, q1)] += 1
        directed_edges[(q1, q2)] += 1
        directed_edges[(q2, q0)] += 1

    # Closed oriented 2-manifold: every directed edge appears once and its reverse appears once.
    is_watertight = tri_count >= 4 and all(
        count == 1 and directed_edges.get((b, a), 0) == 1
        for (a, b), count in directed_edges.items()
    )
    is_winding_consistent = is_watertight
    volume = round(signed_vol_6 / 6.0, 6)
    is_volume = is_watertight and volume > 0.0

    if tri_count == 0:
        bbox = (0.0, 0.0, 0.0)
    else:
        bbox = (
            round(max_x - min_x, 6),
            round(max_y - min_y, 6),
            round(max_z - min_z, 6),
        )
    bbox_ok = all(
        abs(actual - exp) <= bbox_tolerance_mm
        for actual, exp in zip(bbox, expected_bbox_mm)
    )
    return MeshCheckResult(
        engine="stl_stdlib",
        is_watertight=is_watertight,
        is_winding_consistent=is_winding_consistent,
        is_volume=is_volume,
        volume_mm3=volume,
        bbox_mm=bbox,
        expected_bbox_mm=expected_bbox_mm,
        bbox_within_tolerance=bbox_ok,
        triangle_count=tri_count,
    )


def check_stl_mesh(
    stl_path: str | Path,
    expected_bbox_mm: tuple[float, float, float],
    bbox_tolerance_mm: float = 0.15,
    *,
    force_stdlib: bool = False,
) -> MeshCheckResult:
    """Validate an exported STL mesh using `trimesh` when available."""
    path = Path(stl_path)
    if not force_stdlib:
        try:
            import trimesh

            mesh = trimesh.load(str(path), force="mesh")
            extents = tuple(round(float(x), 6) for x in mesh.extents)
            bbox_ok = all(
                abs(actual - exp) <= bbox_tolerance_mm
                for actual, exp in zip(extents, expected_bbox_mm)
            )
            return MeshCheckResult(
                engine="trimesh",
                is_watertight=bool(mesh.is_watertight),
                is_winding_consistent=bool(mesh.is_winding_consistent),
                is_volume=bool(mesh.is_volume and mesh.volume > 0),
                volume_mm3=round(float(mesh.volume), 6),
                bbox_mm=(extents[0], extents[1], extents[2]),
                expected_bbox_mm=expected_bbox_mm,
                bbox_within_tolerance=bbox_ok,
                triangle_count=int(len(mesh.faces)),
            )
        except ImportError:
            pass
    return _check_stl_stdlib(path, expected_bbox_mm, bbox_tolerance_mm)


def _ray_hits_triangle_plus_z(
    px: float,
    py: float,
    pz: float,
    v0: tuple[float, float, float],
    v1: tuple[float, float, float],
    v2: tuple[float, float, float],
) -> bool:
    """2D XY barycentric test + Z intersection > pz for a +Z ray from (px, py, pz)."""
    x0, y0, z0 = v0
    x1, y1, z1 = v1
    x2, y2, z2 = v2
    denom = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
    if abs(denom) < 1e-12:
        return False
    a = ((y1 - y2) * (px - x2) + (x2 - x1) * (py - y2)) / denom
    b = ((y2 - y0) * (px - x2) + (x0 - x2) * (py - y2)) / denom
    c = 1.0 - a - b
    if a < 0.0 or b < 0.0 or c < 0.0:
        return False
    z_hit = a * z0 + b * z1 + c * z2
    return z_hit > pz


def _point_inside_stl_stdlib(
    stl_path: Path,
    point: tuple[float, float, float],
) -> bool:
    """Parity ray-cast (+Z with tiny irrational XY jitter) against a closed binary STL."""
    px = point[0] + 1.37e-4
    py = point[1] + 2.71e-4
    pz = point[2]
    data = stl_path.read_bytes()
    tri_count = struct.unpack_from("<I", data, 80)[0]
    offset = 84
    hits = 0
    for _ in range(tri_count):
        vals = struct.unpack_from("<12fH", data, offset)
        offset += 50
        v0 = (vals[3], vals[4], vals[5])
        v1 = (vals[6], vals[7], vals[8])
        v2 = (vals[9], vals[10], vals[11])
        if _ray_hits_triangle_plus_z(px, py, pz, v0, v1, v2):
            hits += 1
    return (hits % 2) == 1


def _points_inside_stl(
    stl_path: Path,
    points: list[tuple[float, float, float]],
    *,
    force_stdlib: bool = False,
) -> list[bool]:
    if not force_stdlib:
        try:
            import trimesh

            mesh = trimesh.load(str(stl_path), force="mesh")
            return [bool(flag) for flag in mesh.contains(points)]
        except ImportError:
            pass
    return [_point_inside_stl_stdlib(stl_path, pt) for pt in points]


def _check_cutout_unobstructed_in_stl(
    stl_path: Path,
    spec: ShimGeometrySpec,
    margin_mm: float = 0.5,
    *,
    force_stdlib: bool = False,
) -> bool:
    """Verify interior probe points of the cable cutout volume are OUTSIDE the solid."""
    if not spec.cable_cutout_width_mm or spec.cable_cutout_height_mm <= 0:
        return True
    cx = spec.width_mm / 2.0
    half_span = max(0.0, spec.cable_cutout_width_mm / 2.0 - margin_mm)
    py = spec.cable_cutout_height_mm / 2.0
    pz = spec.mating_thickness_mm / 2.0
    probes = [
        (cx, py, pz),
        (cx - half_span * 0.5, py, pz),
        (cx + half_span * 0.5, py, pz),
    ]
    return not any(_points_inside_stl(stl_path, probes, force_stdlib=force_stdlib))


def _check_lead_in_chamfer_in_stl(
    stl_path: Path,
    spec: ShimGeometrySpec,
    *,
    force_stdlib: bool = False,
) -> bool:
    """Verify the 45-degree front-top lead-in chamfer was actually removed from the solid.

    Chamfer plane along edge (Y=H, Z=0) removes (H - y) + z < c:
      - Outside probe at (W/2, H - 0.25*c, 0.25*c): (H - y) + z = 0.5*c < c -> MUST be outside
      - Inside probe at  (W/2, H - 0.75*c, 0.75*c): (H - y) + z = 1.5*c > c -> MUST be inside
    """
    c = spec.lead_in_chamfer_mm
    if c <= 0:
        return True
    cx = spec.width_mm / 2.0
    outside_probe = (cx, spec.height_mm - 0.25 * c, 0.25 * c)
    inside_probe = (cx, spec.height_mm - 0.75 * c, min(spec.mating_thickness_mm * 0.5, 0.75 * c))
    outside_hit, inside_hit = _points_inside_stl(
        stl_path, [outside_probe, inside_probe], force_stdlib=force_stdlib
    )
    return (not outside_hit) and inside_hit


def evaluate_shim_artifact(
    *,
    spec: ShimGeometrySpec,
    stl_path: str | Path,
    profile: PrinterProfile,
    policy: dict,
    solid_metrics: dict[str, float] | None = None,
    visual_critique: VisualCritiqueNote | None = None,
    force_stdlib_mesh: bool = False,
) -> GateReport:
    """Run feature-level + wall-thickness + mesh validation on one shim/coupon artifact."""
    cp = policy["templates"]["cradle_shim"]["clearance_policy"]
    bbox_tol = float(cp["bbox_tolerance_mm"])
    feat_tol = float(cp["feature_tolerance_mm"])
    eff_min_wall = profile.effective_min_wall_mm
    path = Path(stl_path)

    mesh_check = check_stl_mesh(
        path,
        spec.expected_bbox_mm,
        bbox_tolerance_mm=bbox_tol,
        force_stdlib=force_stdlib_mesh,
    )

    feature_checks: list[FeatureCheckResult] = []

    # 1. Reconciled minimum wall thickness on the actual mating shim body.
    min_printed_s = round(spec.mating_thickness_mm - profile.u_print_mm, 6)
    wall_ok = min_printed_s >= eff_min_wall
    feature_checks.append(
        FeatureCheckResult(
            name="reconciled_min_wall_thickness",
            passed=wall_ok,
            expected=f">= {eff_min_wall:.2f} mm (after -u_print {profile.u_print_mm:.2f} mm)",
            actual=f"{min_printed_s:.2f} mm (nominal {spec.mating_thickness_mm:.2f} mm)",
            detail=f"Profile '{profile.id}': nozzle={profile.nozzle_diameter_mm} mm, perimeters={profile.min_wall_perimeters}",
        )
    )

    # 2. Mating shim thickness matches plan (measured separately from retainer lip depth).
    actual_z = (
        solid_metrics["solid_bbox_z"]
        if solid_metrics and "solid_bbox_z" in solid_metrics
        else mesh_check.bbox_mm[2]
    )
    inferred_mating_z = round(actual_z - spec.retainer_lip_depth_mm, 6)
    mating_ok = abs(inferred_mating_z - spec.mating_thickness_mm) <= max(feat_tol, bbox_tol)
    feature_checks.append(
        FeatureCheckResult(
            name="mating_shim_thickness",
            passed=mating_ok,
            expected=f"{spec.mating_thickness_mm:.2f} mm ± {max(feat_tol, bbox_tol):.2f} mm",
            actual=f"{inferred_mating_z:.2f} mm (total Z={actual_z:.2f} mm, lip={spec.retainer_lip_depth_mm:.2f} mm)",
        )
    )

    # 3. Full insertion length reproduced (prevents arbitrary shallow coupons).
    actual_y = (
        solid_metrics["solid_bbox_y"]
        if solid_metrics and "solid_bbox_y" in solid_metrics
        else mesh_check.bbox_mm[1]
    )
    ins_ok = abs(actual_y - spec.height_mm) <= bbox_tol
    feature_checks.append(
        FeatureCheckResult(
            name="insertion_length",
            passed=ins_ok,
            expected=f"{spec.height_mm:.2f} mm ± {bbox_tol:.2f} mm",
            actual=f"{actual_y:.2f} mm",
        )
    )

    # 4. Retainer lip structural wall check (when enabled).
    if spec.retainer_lip_height_mm > 0 and spec.retainer_lip_depth_mm > 0:
        lip_ok = (
            spec.retainer_lip_height_mm >= eff_min_wall
            and spec.retainer_lip_depth_mm >= eff_min_wall
        )
        feature_checks.append(
            FeatureCheckResult(
                name="retainer_lip_profile",
                passed=lip_ok,
                expected=f"height >= {eff_min_wall:.2f} mm and depth >= {eff_min_wall:.2f} mm",
                actual=f"height={spec.retainer_lip_height_mm:.2f} mm, depth={spec.retainer_lip_depth_mm:.2f} mm",
            )
        )

    # 5. Front-top lead-in chamfer verification (when enabled).
    if spec.lead_in_chamfer_mm > 0:
        chamfer_ok = _check_lead_in_chamfer_in_stl(
            path, spec, force_stdlib=force_stdlib_mesh
        )
        feature_checks.append(
            FeatureCheckResult(
                name="lead_in_chamfer",
                passed=chamfer_ok,
                expected=f"45-deg front-top bevel ({spec.lead_in_chamfer_mm:.2f} mm) removed at Y={spec.height_mm:.2f}, Z=0",
                actual="bevel_present=True" if chamfer_ok else "bevel_present=False (square edge)",
            )
        )

    # 6. Bottom cable cutout clearance + side legs (when requested on full part).
    if spec.cable_cutout_width_mm is not None and spec.role == "full_part":
        side_leg = round((spec.width_mm - spec.cable_cutout_width_mm) / 2.0, 6)
        legs_ok = side_leg >= 2.0 * eff_min_wall
        cutout_open = _check_cutout_unobstructed_in_stl(
            path, spec, force_stdlib=force_stdlib_mesh
        )
        feature_checks.append(
            FeatureCheckResult(
                name="cable_cutout_clearance",
                passed=legs_ok and cutout_open,
                expected=f"open {spec.cable_cutout_width_mm:.2f} mm notch, side legs >= {2.0 * eff_min_wall:.2f} mm",
                actual=f"open={cutout_open}, side_leg={side_leg:.2f} mm",
            )
        )

    failure_reasons: list[str] = []
    for fc in feature_checks:
        if not fc.passed:
            failure_reasons.append(f"feature:{fc.name} ({fc.actual}; expected {fc.expected})")
    if not mesh_check.is_watertight:
        failure_reasons.append("mesh:not_watertight")
    if not mesh_check.is_winding_consistent:
        failure_reasons.append("mesh:inconsistent_winding")
    if not mesh_check.is_volume:
        failure_reasons.append(f"mesh:non_positive_volume ({mesh_check.volume_mm3})")
    if not mesh_check.bbox_within_tolerance:
        failure_reasons.append(
            f"mesh:bbox_mismatch (actual={mesh_check.bbox_mm}, expected={mesh_check.expected_bbox_mm})"
        )

    return GateReport(
        artifact_label=spec.label,
        artifact_role=spec.role,
        passed=len(failure_reasons) == 0,
        effective_min_wall_mm=eff_min_wall,
        feature_checks=feature_checks,
        mesh_check=mesh_check,
        visual_critique=visual_critique,
        failure_reasons=failure_reasons,
    )


def _iter_stl_triangles(stl_path: Path):
    """Yield `(v0, v1, v2)` vertex tuples from a binary STL."""
    data = stl_path.read_bytes()
    tri_count = struct.unpack_from("<I", data, 80)[0]
    offset = 84
    for _ in range(tri_count):
        vals = struct.unpack_from("<12fH", data, offset)
        offset += 50
        yield (
            (vals[3], vals[4], vals[5]),
            (vals[6], vals[7], vals[8]),
            (vals[9], vals[10], vals[11]),
        )


def _horizontal_section_points(
    stl_path: Path,
    z_plane: float,
) -> list[tuple[float, float]]:
    """Compute exact (x, y) intersection points of an STL mesh with plane Z = z_plane."""
    pts: list[tuple[float, float]] = []
    eps = 1e-7
    for v0, v1, v2 in _iter_stl_triangles(stl_path):
        verts = (v0, v1, v2)
        for i in range(3):
            a = verts[i]
            b = verts[(i + 1) % 3]
            za = a[2] - z_plane
            zb = b[2] - z_plane
            if abs(za) <= eps:
                pts.append((a[0], a[1]))
            elif (za < 0.0 < zb) or (zb < 0.0 < za):
                t = -za / (zb - za)
                pts.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
    return pts


def _measure_knob_inner_bore_geometry(
    stl_path: Path,
    spec: KnobGeometrySpec,
) -> dict[str, float | None]:
    """Measure actual exported D-bore diameter, flat position, and blind depth from the STL."""
    z_mid = spec.top_cap_thickness_mm + spec.bore_depth_mm * 0.5
    sec_pts = _horizontal_section_points(stl_path, z_mid)
    # Partition inner bore vs outer cylinder halfway between expected bore and outer radii
    r_split = 0.5 * (spec.bore_radius_mm + spec.outer_diameter_mm / 2.0)
    r_split_sq = r_split * r_split

    inner_pts = [p for p in sec_pts if (p[0] * p[0] + p[1] * p[1]) < r_split_sq]
    if not inner_pts:
        return {
            "bore_diameter_mm": None,
            "bore_back_x_mm": None,
            "flat_x_mm": None,
            "bore_flat_thickness_mm": None,
            "bore_depth_mm": None,
        }

    min_y = min(p[1] for p in inner_pts)
    max_y = max(p[1] for p in inner_pts)
    min_x = min(p[0] for p in inner_pts)
    max_x = max(p[0] for p in inner_pts)

    # Measure blind bore floor Z from inner-cavity vertices strictly above the bottom bed face (z > 0.05)
    inner_zs: list[float] = []
    max_z = 0.0
    for v0, v1, v2 in _iter_stl_triangles(stl_path):
        for vx, vy, vz in (v0, v1, v2):
            if vz > max_z:
                max_z = vz
            if (vx * vx + vy * vy) < r_split_sq and vz > 0.05:
                inner_zs.append(vz)

    bore_depth = round(max_z - min(inner_zs), 6) if inner_zs else None
    return {
        "bore_diameter_mm": round(max_y - min_y, 6),
        "bore_back_x_mm": round(min_x, 6),
        "flat_x_mm": round(max_x, 6),
        "bore_flat_thickness_mm": round(max_x - min_x, 6),
        "bore_depth_mm": bore_depth,
    }


def _ray_z_hit_triangle(
    px: float,
    py: float,
    v0: tuple[float, float, float],
    v1: tuple[float, float, float],
    v2: tuple[float, float, float],
) -> float | None:
    """Return Z intersection of vertical line (px, py, z) with triangle, or None."""
    x0, y0, z0 = v0
    x1, y1, z1 = v1
    x2, y2, z2 = v2
    denom = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
    if abs(denom) < 1e-12:
        return None
    a = ((y1 - y2) * (px - x2) + (x2 - x1) * (py - y2)) / denom
    b = ((y2 - y0) * (px - x2) + (x0 - x2) * (py - y2)) / denom
    c = 1.0 - a - b
    if a < 0.0 or b < 0.0 or c < 0.0:
        return None
    return a * z0 + b * z1 + c * z2


def _check_knob_insertion_path_clear(
    stl_path: Path,
    spec: KnobGeometrySpec,
    feat_tol: float,
) -> tuple[bool, float | None, tuple[float, float] | None]:
    """Verify the entire D-bore cross-section is unobstructed from mouth (Z=H) to bore floor.

    Casts downward vertical rays across a dense 0.4 mm grid strictly inside the
    D-bore profile (`r <= R_bore - margin` and `x <= flat_x - margin`). Every ray
    entering from above the mouth must pass unobstructed all the way to the bore
    floor (`z <= top_cap_thickness_mm + feat_tol`) and hit the solid floor
    (`z >= top_cap_thickness_mm - feat_tol`).
    """
    margin = max(0.15, feat_tol * 1.5)
    r_inner = spec.bore_radius_mm - margin
    x_max = spec.flat_x_mm - margin
    if r_inner <= 0.0 or x_max <= -r_inner:
        return False, None, None

    step = 0.4
    samples: list[tuple[float, float]] = [(0.0, 0.0)]
    nx = int((2.0 * r_inner) / step) + 1
    for ix in range(nx + 1):
        px = -r_inner + ix * step
        if px > x_max:
            continue
        for iy in range(nx + 1):
            py = -r_inner + iy * step
            if px * px + py * py <= r_inner * r_inner:
                # Tiny irrational offset avoids exact shared-edge degeneracies
                samples.append((px + 1.37e-4, py + 2.71e-4))

    triangles = list(_iter_stl_triangles(stl_path))
    # Precompute 2D XY bounding boxes of triangles for fast rejection
    tri_boxes = [
        (
            min(v0[0], v1[0], v2[0]),
            max(v0[0], v1[0], v2[0]),
            min(v0[1], v1[1], v2[1]),
            max(v0[1], v1[1], v2[1]),
            v0,
            v1,
            v2,
        )
        for v0, v1, v2 in triangles
    ]

    worst_z = spec.top_cap_thickness_mm
    worst_pt: tuple[float, float] | None = None
    max_allowed_floor_z = spec.top_cap_thickness_mm + feat_tol
    min_allowed_floor_z = spec.top_cap_thickness_mm - feat_tol

    for px, py in samples:
        highest_z: float | None = None
        for xmin, xmax, ymin, ymax, v0, v1, v2 in tri_boxes:
            if px < xmin or px > xmax or py < ymin or py > ymax:
                continue
            z_hit = _ray_z_hit_triangle(px, py, v0, v1, v2)
            if z_hit is not None and (highest_z is None or z_hit > highest_z):
                highest_z = z_hit
        if highest_z is None or highest_z > max_allowed_floor_z or highest_z < min_allowed_floor_z:
            if highest_z is None:
                return False, None, (round(px, 3), round(py, 3))
            if highest_z > worst_z or worst_pt is None:
                worst_z = round(highest_z, 4)
                worst_pt = (round(px, 3), round(py, 3))

    return (worst_pt is None), worst_z, worst_pt


def evaluate_knob_artifact(
    *,
    spec: KnobGeometrySpec,
    stl_path: str | Path,
    profile: PrinterProfile,
    policy: dict,
    solid_metrics: dict[str, float] | None = None,
    visual_critique: VisualCritiqueNote | None = None,
    force_stdlib_mesh: bool = False,
) -> GateReport:
    """Run exact cross-section D-bore measurements (diameter, flat, depth, wall) + mesh gate.

    Measures the exported bore directly on a horizontal cross-section with tight
    tolerance (`feature_tolerance_mm`, default 0.08 mm < half of the 0.20 mm
    coupon spacing) so adjacent coupons or undersized bores cannot slip through.
    """
    cp = policy["templates"]["d_shaft_knob"]["clearance_policy"]
    bbox_tol = float(cp["bbox_tolerance_mm"])
    feat_tol = float(cp.get("feature_tolerance_mm", 0.08))
    eff_min_wall = profile.effective_min_wall_mm
    path = Path(stl_path)

    mesh_check = check_stl_mesh(
        path,
        spec.expected_bbox_mm,
        bbox_tolerance_mm=bbox_tol,
        force_stdlib=force_stdlib_mesh,
    )

    feature_checks: list[FeatureCheckResult] = []
    measured = _measure_knob_inner_bore_geometry(path, spec)
    z_mid = round(spec.top_cap_thickness_mm + spec.bore_depth_mm * 0.5, 6)

    # 1. Reconciled minimum wall thickness (both radial outer wall and top cap)
    radial_wall_min = round(
        (spec.outer_diameter_mm - spec.bore_diameter_mm) / 2.0 - profile.u_print_mm, 6
    )
    cap_wall_min = round(spec.top_cap_thickness_mm - profile.u_print_mm, 6)
    wall_ok = (radial_wall_min >= eff_min_wall) and (cap_wall_min >= eff_min_wall)
    feature_checks.append(
        FeatureCheckResult(
            name="reconciled_min_wall_thickness",
            passed=wall_ok,
            expected=f"radial >= {eff_min_wall:.2f} mm and top_cap >= {eff_min_wall:.2f} mm (after -u_print)",
            actual=f"radial_min={radial_wall_min:.2f} mm, top_cap_min={cap_wall_min:.2f} mm",
        )
    )

    # 2. Exact cross-section bore diameter + center-open check
    center_solid = _points_inside_stl(
        path, [(0.0, 0.0, z_mid)], force_stdlib=force_stdlib_mesh
    )[0]
    meas_d = measured["bore_diameter_mm"]
    bore_diam_ok = (
        (not center_solid)
        and (meas_d is not None)
        and abs(meas_d - spec.bore_diameter_mm) <= feat_tol
    )
    feature_checks.append(
        FeatureCheckResult(
            name="bore_diameter_opening",
            passed=bore_diam_ok,
            expected=f"{spec.bore_diameter_mm:.2f} mm ± {feat_tol:.2f} mm (center open)",
            actual=(
                f"{meas_d:.3f} mm (center_empty={not center_solid})"
                if meas_d is not None
                else f"no inner bore contour detected (center_empty={not center_solid})"
            ),
        )
    )

    # 3. Exact cross-section D-flat position and across-flat thickness
    meas_flat_x = measured["flat_x_mm"]
    meas_flat_t = measured["bore_flat_thickness_mm"]
    d_flat_ok = (
        meas_flat_x is not None
        and meas_flat_t is not None
        and abs(meas_flat_x - spec.flat_x_mm) <= feat_tol
        and abs(meas_flat_t - spec.bore_flat_thickness_mm) <= feat_tol
    )
    feature_checks.append(
        FeatureCheckResult(
            name="d_flat_present",
            passed=d_flat_ok,
            expected=(
                f"flat_x={spec.flat_x_mm:.2f} mm ± {feat_tol:.2f} mm, "
                f"across_flat={spec.bore_flat_thickness_mm:.2f} mm ± {feat_tol:.2f} mm"
            ),
            actual=(
                f"flat_x={meas_flat_x:.3f} mm, across_flat={meas_flat_t:.3f} mm"
                if meas_flat_x is not None and meas_flat_t is not None
                else "no inner bore contour detected"
            ),
        )
    )

    # 4. Blind bore depth & closed top cap (catches shallow bore or through-hole)
    meas_depth = measured["bore_depth_mm"]
    z_cap_mid = round(spec.top_cap_thickness_mm * 0.5, 6)
    cap_solid = _points_inside_stl(
        path, [(0.0, 0.0, z_cap_mid)], force_stdlib=force_stdlib_mesh
    )[0]
    depth_ok = (
        cap_solid
        and (meas_depth is not None)
        and abs(meas_depth - spec.bore_depth_mm) <= feat_tol
    )
    feature_checks.append(
        FeatureCheckResult(
            name="bore_depth_stop",
            passed=depth_ok,
            expected=(
                f"blind bore depth {spec.bore_depth_mm:.2f} mm ± {feat_tol:.2f} mm "
                f"with solid {spec.top_cap_thickness_mm:.2f} mm top cap"
            ),
            actual=(
                f"measured_depth={meas_depth:.3f} mm, top_cap_solid={cap_solid}"
                if meas_depth is not None
                else f"no bore depth detected, top_cap_solid={cap_solid}"
            ),
        )
    )

    # 5. Full mouth-to-floor D-shaft insertion path clearance (catches bars/lips blocking mouth or bore)
    path_clear, hit_z, hit_xy = _check_knob_insertion_path_clear(path, spec, feat_tol)
    feature_checks.append(
        FeatureCheckResult(
            name="bore_insertion_path_clear",
            passed=path_clear,
            expected=(
                f"unobstructed D-bore insertion path from mouth Z={spec.total_height_mm:.2f} mm "
                f"down to floor Z={spec.top_cap_thickness_mm:.2f} mm ± {feat_tol:.2f} mm"
            ),
            actual=(
                f"clear_to_floor_z={hit_z:.3f} mm"
                if path_clear and hit_z is not None
                else (
                    f"obstructed at xy={hit_xy}, z={hit_z:.3f} mm"
                    if hit_z is not None
                    else f"no bore floor hit at xy={hit_xy}"
                )
            ),
        )
    )

    failure_reasons: list[str] = []
    for fc in feature_checks:
        if not fc.passed:
            failure_reasons.append(f"feature:{fc.name} ({fc.actual}; expected {fc.expected})")
    if not mesh_check.is_watertight:
        failure_reasons.append("mesh:not_watertight")
    if not mesh_check.is_winding_consistent:
        failure_reasons.append("mesh:inconsistent_winding")
    if not mesh_check.is_volume:
        failure_reasons.append(f"mesh:non_positive_volume ({mesh_check.volume_mm3})")
    if not mesh_check.bbox_within_tolerance:
        failure_reasons.append(
            f"mesh:bbox_mismatch (actual={mesh_check.bbox_mm}, expected={mesh_check.expected_bbox_mm})"
        )

    return GateReport(
        artifact_label=spec.label,
        artifact_role=spec.role,
        passed=len(failure_reasons) == 0,
        effective_min_wall_mm=eff_min_wall,
        feature_checks=feature_checks,
        mesh_check=mesh_check,
        visual_critique=visual_critique,
        failure_reasons=failure_reasons,
    )
