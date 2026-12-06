"""Printer-free Virtual Judge: 4-view STL plate renderer, deterministic mating
assembly check, and advisory Gemini VLM rubric critique.

Architectural boundary (honest provenance):
  - Deterministic Python (`trimesh` + `numpy` + `PIL`) generates the 4-panel
    engineering plate (Iso, Front, Side, Mating Cross-Section with ghost
    envelope) and runs synthetic mating-part interference checks directly on
    the compiled STL mesh.
  - Gemini multimodal judge critiques the rendered plate (and optional user
    source photo) against a structured 5-point rubric and populates
    `VisualCritiqueNote` (`advisory_only=True`).
  - Virtual Judge NEVER overrides deterministic CAD gate failures and NEVER
    grants `READY_FROM_COUPON` (physical coupon verification remains required
    for real FDM tolerance proof).
"""

from __future__ import annotations

import base64
import io
import json
import math
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Literal

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field

from spider_forge.config import (
    gemini_api_key,
    judge_model,
    offline_replay,
    thinking_judge,
)
from spider_forge.intake import (
    MAX_PHOTO_UPLOAD_BYTES,
    REQUEST_TIMEOUT_S,
    _mime_for_image,
    _redact_secrets,
    validate_photo_bytes,
)
from spider_forge.schemas import (
    ArtifactRecord,
    BuildManifest,
    CradleShimInput,
    DShaftKnobInput,
    FeatureCheckResult,
    VisualCritiqueNote,
)

JudgeVerdict = Literal["PASS", "WARN", "FAIL"]

DEFAULT_PHYSICAL_LIMITATIONS = [
    "FDM horizontal bore shrinkage, elephant's foot, and Z-seam bulge on a specific printer/filament",
    "Actual insertion friction feel and hand-removability force",
    "Unmodeled real-world draft angles, internal fillets, or burrs on the physical mating part",
]

VIRTUAL_JUDGE_SYSTEM_INSTRUCTION = (
    "You are a strict, advisory Virtual CAD Judge for Spider Forge. "
    "You inspect a 4-panel orthographic + mating cross-section engineering plate rendered "
    "from a compiled STL mesh (plus an optional user photo) alongside deterministic CAD gate "
    "and virtual assembly check metrics.\n"
    "Evaluate five rubric dimensions:\n"
    "  1. intent_alignment: Does the geometry visually match the requested part family and user intent?\n"
    "  2. feature_placement: Are key features (chamfer entry side, retainer lip, bottom cable cutout, "
    "or blind D-bore + flat chord) placed on the right faces and proportioned sensibly?\n"
    "  3. visual_clearance: In the cross-section panel, does the printed solid leave clean, visible "
    "clearance against the dashed amber ghost mating envelope without visual overlap?\n"
    "  4. printability_orientation: Does the geometry appear self-supporting in its stated print "
    "orientation without obvious floating overhangs or fragile slivers?\n"
    "  5. ergonomics_safety: Are there obvious sharp/awkward protrusions or impractical proportions?\n"
    "Rules:\n"
    "  - NEVER claim physical fit or FDM print tolerances are verified without printing.\n"
    "  - Always list concrete physical uncertainties in `cannot_verify_without_printer`.\n"
    "  - If deterministic CAD gates or virtual assembly checks failed, your verdict MUST be FAIL."
)


class RubricItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: JudgeVerdict
    note: str = Field(description="Concise 1-sentence justification grounded in the rendered views.")


class VirtualJudgeOutput(BaseModel):
    """Structured multimodal verdict returned by Gemini Virtual Judge."""

    model_config = ConfigDict(extra="forbid")

    verdict: JudgeVerdict
    intent_alignment: RubricItem
    feature_placement: RubricItem
    visual_clearance: RubricItem
    printability_orientation: RubricItem
    ergonomics_safety: RubricItem
    flags: list[str] = Field(default_factory=list)
    summary: str = Field(description="1-2 sentence concise advisory summary.")
    cannot_verify_without_printer: list[str] = Field(default_factory=list)


class VirtualAssemblyReport(BaseModel):
    """Deterministic synthetic mating-part collision and bed-contact check on an STL mesh."""

    passed: bool
    checks: list[FeatureCheckResult] = Field(default_factory=list)
    summary: str = ""


class VirtualJudgeResult(BaseModel):
    """Combined deterministic + advisory VLM virtual judge output."""

    build_id: str
    artifact_label: str
    render_plate_path: str
    assembly_report: VirtualAssemblyReport
    critique: VisualCritiqueNote
    interaction_id: str | None = None


# ---------------------------------------------------------------- helpers (fonts & palette)

_BG_PAPER = (247, 245, 240)
_PANEL_BG = (255, 255, 255)
_BORDER = (203, 208, 214)
_INK = (26, 32, 40)
_MUTED = (98, 108, 120)
_ACCENT_SOLID = np.array([74.0, 114.0, 152.0])
_EDGE_STROKE = (34, 52, 72)
_SECTION_STROKE = (28, 78, 128)
_GHOST_AMBER = (217, 107, 39)
_GHOST_GREEN = (34, 134, 82)
_DIM_COLOR = (70, 82, 96)
_PASS_BG = (224, 245, 233)
_PASS_FG = (21, 105, 58)
_FAIL_BG = (252, 230, 230)
_FAIL_FG = (168, 32, 32)
_WARN_BG = (254, 243, 219)
_WARN_FG = (154, 92, 12)


def _font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    color: tuple[int, int, int],
    width: int = 2,
    dash: float = 8.0,
    gap: float = 5.0,
) -> None:
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    dist = math.hypot(dx, dy)
    if dist < 1e-3:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(pos + dash, dist)
        draw.line(
            [
                (p0[0] + ux * pos, p0[1] + uy * pos),
                (p0[0] + ux * end, p0[1] + uy * end),
            ],
            fill=color,
            width=width,
        )
        pos += dash + gap


def _draw_dashed_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[float, float, float, float],
    color: tuple[int, int, int],
    width: int = 2,
) -> None:
    x0, y0, x1, y1 = box
    _draw_dashed_line(draw, (x0, y0), (x1, y0), color, width=width)
    _draw_dashed_line(draw, (x1, y0), (x1, y1), color, width=width)
    _draw_dashed_line(draw, (x1, y1), (x0, y1), color, width=width)
    _draw_dashed_line(draw, (x0, y1), (x0, y0), color, width=width)


def _render_projected_mesh(
    draw: ImageDraw.ImageDraw,
    mesh: trimesh.Trimesh,
    rot: np.ndarray,
    rect: tuple[int, int, int, int],
    *,
    show_dim_bars: bool = False,
    dim_labels: tuple[str, str] | None = None,
) -> None:
    """Orthographically project and flat-shade a triangle mesh into `rect`."""
    verts = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    normals = np.asarray(mesh.face_normals, dtype=np.float64)

    x0, y0, x1, y1 = rect
    pad_l = 28
    pad_r = 92 if show_dim_bars else 28
    pad_t = 24
    pad_b = 44 if show_dim_bars else 24
    w = max(1, (x1 - x0) - pad_l - pad_r)
    h = max(1, (y1 - y0) - pad_t - pad_b)

    center = 0.5 * (verts.min(axis=0) + verts.max(axis=0))
    v_rot = (verts - center) @ rot.T
    n_rot = normals @ rot.T

    xmin, ymin = float(v_rot[:, 0].min()), float(v_rot[:, 1].min())
    xmax, ymax = float(v_rot[:, 0].max()), float(v_rot[:, 1].max())
    span_x = max(xmax - xmin, 1e-3)
    span_y = max(ymax - ymin, 1e-3)
    scale = min(w / span_x, h / span_y)

    cx = x0 + pad_l + 0.5 * w
    cy = y0 + pad_t + 0.5 * h
    mid_x = 0.5 * (xmin + xmax)
    mid_y = 0.5 * (ymin + ymax)

    px = cx + (v_rot[:, 0] - mid_x) * scale
    py = cy - (v_rot[:, 1] - mid_y) * scale

    tri_v = v_rot[faces]  # (F, 3, 3)
    depths = tri_v[:, :, 2].mean(axis=1)
    order = np.argsort(depths)  # back-to-front painter's algorithm

    light_dir = np.array([0.38, 0.55, 0.74])
    light_dir /= np.linalg.norm(light_dir)
    ndotl = np.abs(n_rot @ light_dir)
    intensity = np.clip(0.40 + 0.58 * ndotl, 0.34, 1.0)

    # Precompute sharp feature edges (dihedral > 28 deg) so smooth cylinders have no facet stripes
    sharp_edges: list[tuple[int, int, float]] = []
    try:
        adj_angles = mesh.face_adjacency_angles
        adj_edges = mesh.face_adjacency_edges
        adj_faces = mesh.face_adjacency
        sharp_mask = adj_angles > math.radians(28.0)
        for edge, (f1, f2) in zip(adj_edges[sharp_mask], adj_faces[sharp_mask]):
            # Only draw edges belonging to at least one front-facing triangle
            if n_rot[f1, 2] >= -0.05 or n_rot[f2, 2] >= -0.05:
                ez = 0.5 * float(v_rot[edge[0], 2] + v_rot[edge[1], 2])
                sharp_edges.append((int(edge[0]), int(edge[1]), ez))
    except Exception:  # noqa: BLE001
        sharp_edges = []

    for idx in order:
        f = faces[idx]
        poly = [
            (float(px[f[0]]), float(py[f[0]])),
            (float(px[f[1]]), float(py[f[1]])),
            (float(px[f[2]]), float(py[f[2]])),
        ]
        rgb = tuple(int(c) for c in np.clip(_ACCENT_SOLID * intensity[idx] + 32.0, 0, 245))
        draw.polygon(poly, fill=rgb, outline=rgb)

    for a, b, _ez in sorted(sharp_edges, key=lambda item: item[2]):
        draw.line([(float(px[a]), float(py[a])), (float(px[b]), float(py[b]))], fill=_EDGE_STROKE, width=1)

    if show_dim_bars:
        bx0 = cx + (xmin - mid_x) * scale
        bx1 = cx + (xmax - mid_x) * scale
        by0 = cy - (ymax - mid_y) * scale
        by1 = cy - (ymin - mid_y) * scale
        f_small = _font(12)
        h_label = dim_labels[0] if dim_labels else f"{span_x:.2f} mm"
        v_label = dim_labels[1] if dim_labels else f"{span_y:.2f} mm"
        # Bottom horizontal dimension bar
        bar_y = min(y1 - 14, by1 + 18)
        draw.line([(bx0, bar_y), (bx1, bar_y)], fill=_DIM_COLOR, width=1)
        draw.line([(bx0, bar_y - 4), (bx0, bar_y + 4)], fill=_DIM_COLOR, width=1)
        draw.line([(bx1, bar_y - 4), (bx1, bar_y + 4)], fill=_DIM_COLOR, width=1)
        draw.text((0.5 * (bx0 + bx1) - 34, bar_y - 16), h_label, fill=_INK, font=f_small)
        # Right vertical dimension bar
        bar_x = min(x1 - 78, bx1 + 14)
        draw.line([(bar_x, by0), (bar_x, by1)], fill=_DIM_COLOR, width=1)
        draw.line([(bar_x - 4, by0), (bar_x + 4, by0)], fill=_DIM_COLOR, width=1)
        draw.line([(bar_x - 4, by1), (bar_x + 4, by1)], fill=_DIM_COLOR, width=1)
        draw.text((bar_x + 6, 0.5 * (by0 + by1) - 7), v_label, fill=_INK, font=f_small)


def _render_cross_section_panel(
    draw: ImageDraw.ImageDraw,
    mesh: trimesh.Trimesh,
    rect: tuple[int, int, int, int],
    manifest: BuildManifest | None,
    artifact: ArtifactRecord | None,
) -> str:
    """Render Panel 4: exact CAD cross-section slice with ghost mating envelope."""
    x0, y0, x1, y1 = rect
    pad = 44
    w = max(1, (x1 - x0) - 2 * pad)
    h = max(1, (y1 - y0) - 2 * pad)
    bmin, bmax = mesh.bounds[0], mesh.bounds[1]
    mid = 0.5 * (bmin + bmax)
    f_small = _font(12)

    if manifest is not None and isinstance(manifest.inputs, CradleShimInput):
        # Slice at quarter-width (clears centered cable cutout so full leg height & chamfer show)
        slice_x = float(bmin[0]) + 0.22 * float(bmax[0] - bmin[0])
        plane_origin = np.array([slice_x, mid[1], mid[2]])
        plane_normal = np.array([1.0, 0.0, 0.0])
        segs = trimesh.intersections.mesh_plane(
            mesh, plane_normal=plane_normal, plane_origin=plane_origin
        )
        inp = manifest.inputs
        shim_t = (
            artifact.shim_thickness_mm
            if (artifact is not None and artifact.shim_thickness_mm is not None)
            else float(bmax[2] - bmin[2])
        )
        z_min = float(bmin[2])  # Z=0 is chamfered device-facing front; Z=shim_t seats against cradle back wall
        y_min = float(bmin[1])
        slot_z_back = z_min + shim_t
        slot_z_front = slot_z_back - inp.usable_opening_mm
        dev_z_front = slot_z_front
        dev_z_back = slot_z_front + inp.device_thickness_mm

        u_vals = [slot_z_front, float(bmax[2]), slot_z_back]
        v_vals = [y_min, float(bmax[1]), y_min + inp.insertion_depth_mm]
        if len(segs) > 0:
            u_vals.extend([float(segs[:, :, 2].min()), float(segs[:, :, 2].max())])
            v_vals.extend([float(segs[:, :, 1].min()), float(segs[:, :, 1].max())])

        umin, umax = min(u_vals), max(u_vals)
        vmin, vmax = min(v_vals), max(v_vals)
        scale = min(w / max(umax - umin, 1e-3), h / max(vmax - vmin, 1e-3))
        cx = x0 + pad + 0.5 * w
        cy = y0 + pad + 0.5 * h
        um, vm = 0.5 * (umin + umax), 0.5 * (vmin + vmax)

        def to_px(u: float, v: float) -> tuple[float, float]:
            return (cx + (u - um) * scale, cy - (v - vm) * scale)

        # 1. Ghost cradle slot opening envelope [slot_z_front, slot_z_back] x [y_min, y_min + insertion_depth_mm]
        p_tl = to_px(slot_z_front, y_min + inp.insertion_depth_mm)
        p_br = to_px(slot_z_back, y_min)
        _draw_dashed_rect(draw, (p_tl[0], p_tl[1], p_br[0], p_br[1]), _GHOST_AMBER, width=2)

        # 2. Ghost device seated on the chamfered front side (Z < 0) leaving clearance before shim Z=0
        d_tl = to_px(dev_z_front, y_min + inp.insertion_depth_mm)
        d_br = to_px(dev_z_back, y_min)
        _draw_dashed_rect(draw, (d_tl[0], d_tl[1], d_br[0], d_br[1]), _GHOST_GREEN, width=2)

        # 3. Actual STL cross-section segments (retainer lip hooks right over cradle back wall at Z > shim_t)
        for seg in segs:
            draw.line(
                [to_px(float(seg[0, 2]), float(seg[0, 1])), to_px(float(seg[1, 2]), float(seg[1, 1]))],
                fill=_SECTION_STROKE,
                width=3,
            )

        rem_c = inp.usable_opening_mm - inp.device_thickness_mm - shim_t
        draw.text(
            (x0 + 14, y1 - 22),
            f"Blue=Shim ({shim_t:.2f}mm)  Amber=Slot ({inp.usable_opening_mm:.1f}mm)  "
            f"Green=Device ({inp.device_thickness_mm:.1f}mm)  Gap={rem_c:+.2f}mm",
            fill=_INK,
            font=f_small,
        )
        return "Section X=22% (Device · Gap · Shim · Retainer Lip)"

    if manifest is not None and isinstance(manifest.inputs, DShaftKnobInput):
        # Slice through bore mid-height Z -> 2D coords (u = X, v = Y)
        inp = manifest.inputs
        plan = manifest.clearance_plan
        cap_t = float(getattr(plan, "top_cap_thickness_mm", 3.0))
        bore_d = float(getattr(plan, "bore_depth_mm", max(2.0, float(bmax[2] - bmin[2]) - cap_t)))
        slice_z = float(bmin[2]) + cap_t + 0.5 * bore_d
        plane_origin = np.array([mid[0], mid[1], slice_z])
        plane_normal = np.array([0.0, 0.0, 1.0])
        segs = trimesh.intersections.mesh_plane(
            mesh, plane_normal=plane_normal, plane_origin=plane_origin
        )
        umin, umax = float(bmin[0]), float(bmax[0])
        vmin, vmax = float(bmin[1]), float(bmax[1])
        scale = min(w / max(umax - umin, 1e-3), h / max(vmax - vmin, 1e-3))
        cx = x0 + pad + 0.5 * w
        cy = y0 + pad + 0.5 * h
        um, vm = 0.5 * (umin + umax), 0.5 * (vmin + vmax)

        def to_px(u: float, v: float) -> tuple[float, float]:
            return (cx + (u - um) * scale, cy - (v - vm) * scale)

        # 1. Ghost mating D-shaft centered at (0, 0)
        r_shaft = 0.5 * inp.shaft_diameter_mm
        flat_x = inp.shaft_flat_thickness_mm - r_shaft
        shaft_pts: list[tuple[float, float]] = []
        n_arc = 72
        for i in range(n_arc):
            ang = 2.0 * math.pi * i / n_arc
            sx = r_shaft * math.cos(ang)
            sy = r_shaft * math.sin(ang)
            if sx > flat_x:
                sx = flat_x
            shaft_pts.append(to_px(sx, sy))
        for i in range(len(shaft_pts)):
            _draw_dashed_line(
                draw,
                shaft_pts[i],
                shaft_pts[(i + 1) % len(shaft_pts)],
                _GHOST_AMBER,
                width=2,
                dash=6.0,
                gap=4.0,
            )

        # 2. Actual STL cross-section segments
        for seg in segs:
            draw.line(
                [to_px(float(seg[0, 0]), float(seg[0, 1])), to_px(float(seg[1, 0]), float(seg[1, 1]))],
                fill=_SECTION_STROKE,
                width=3,
            )

        bore_od = (
            artifact.bore_diameter_mm
            if (artifact is not None and artifact.bore_diameter_mm is not None)
            else float(getattr(plan, "nominal_bore_diameter_mm", inp.shaft_diameter_mm))
        )
        c_nom = bore_od - inp.shaft_diameter_mm
        draw.text(
            (x0 + 14, y1 - 22),
            f"Blue=Knob Bore (D={bore_od:.2f}mm)  Amber=Mating D-Shaft "
            f"(D={inp.shaft_diameter_mm:.2f}, F={inp.shaft_flat_thickness_mm:.2f})  C={c_nom:+.2f}mm",
            fill=_INK,
            font=f_small,
        )
        return f"Section Z={slice_z:.1f}mm (Blind D-Bore X-Y)"

    # Generic fallback: mid-Z slice
    segs = trimesh.intersections.mesh_plane(
        mesh, plane_normal=np.array([0.0, 0.0, 1.0]), plane_origin=mid
    )
    umin, umax = float(bmin[0]), float(bmax[0])
    vmin, vmax = float(bmin[1]), float(bmax[1])
    scale = min(w / max(umax - umin, 1e-3), h / max(vmax - vmin, 1e-3))
    cx = x0 + pad + 0.5 * w
    cy = y0 + pad + 0.5 * h
    um, vm = 0.5 * (umin + umax), 0.5 * (vmin + vmax)
    for seg in segs:
        p0 = (cx + (float(seg[0, 0]) - um) * scale, cy - (float(seg[0, 1]) - vm) * scale)
        p1 = (cx + (float(seg[1, 0]) - um) * scale, cy - (float(seg[1, 1]) - vm) * scale)
        draw.line([p0, p1], fill=_SECTION_STROKE, width=3)
    return "Section Z=mid (X-Y)"


def render_stl_plate(
    stl_path: str | Path,
    manifest: BuildManifest | None = None,
    artifact: ArtifactRecord | None = None,
    *,
    width: int = 1200,
    height: int = 900,
) -> bytes:
    """Render a deterministic 2x2 Swiss Metrology PNG plate from a compiled binary STL."""
    mesh = trimesh.load(str(stl_path), force="mesh")
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        raise ValueError(f"STL file has no renderable mesh faces: {stl_path}")

    verts = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    ext = mesh.extents

    img = Image.new("RGB", (width, height), _BG_PAPER)
    draw = ImageDraw.Draw(img)

    # Header bar
    header_h = 64
    draw.rectangle([0, 0, width, header_h], fill=(240, 237, 230))
    draw.line([(0, header_h), (width, header_h)], fill=_BORDER, width=1)

    label = artifact.label if artifact is not None else Path(stl_path).stem
    tpl = manifest.template_name if manifest is not None else "stl_part"
    orient = manifest.intended_print_orientation if manifest is not None else "unknown"
    draw.text(
        (20, 12),
        f"SPIDER FORGE VIRTUAL INSPECTION PLATE  ·  {tpl} / {label}",
        fill=_INK,
        font=_font(18),
    )
    draw.text(
        (20, 38),
        f"BBox {ext[0]:.2f} x {ext[1]:.2f} x {ext[2]:.2f} mm  |  "
        f"Print orientation: {orient}  |  Watertight: {bool(mesh.is_watertight)}  |  "
        f"Advisory Virtual Review (not physical proof)",
        fill=_MUTED,
        font=_font(13),
    )

    if artifact is not None:
        gate_ok = artifact.gate_report.passed
        pill_bg = _PASS_BG if gate_ok else _FAIL_BG
        pill_fg = _PASS_FG if gate_ok else _FAIL_FG
        pill_text = "CAD GATE: PASS" if gate_ok else "CAD GATE: FAIL"
        draw.rounded_rectangle([width - 178, 16, width - 20, 48], radius=4, fill=pill_bg, outline=pill_fg)
        draw.text((width - 162, 24), pill_text, fill=pill_fg, font=_font(14))

    # 2x2 Panel grid
    margin = 16
    gutter = 14
    top_y = header_h + margin
    pw = (width - 2 * margin - gutter) // 2
    ph = (height - top_y - margin - gutter) // 2

    panels = [
        (margin, top_y, margin + pw, top_y + ph),
        (margin + pw + gutter, top_y, margin + 2 * pw + gutter, top_y + ph),
        (margin, top_y + ph + gutter, margin + pw, top_y + 2 * ph + gutter),
        (margin + pw + gutter, top_y + ph + gutter, margin + 2 * pw + gutter, top_y + 2 * ph + gutter),
    ]
    for p in panels:
        draw.rectangle(p, fill=_PANEL_BG, outline=_BORDER, width=1)

    # Rotation matrices: columns map world (x, y, z) -> view (right, up, depth)
    # 1. Isometric view (yaw 38 deg, pitch 28 deg)
    az = math.radians(38.0)
    el = math.radians(28.0)
    rz = np.array([
        [math.cos(az), -math.sin(az), 0.0],
        [math.sin(az), math.cos(az), 0.0],
        [0.0, 0.0, 1.0],
    ])
    rx = np.array([
        [1.0, 0.0, 0.0],
        [0.0, math.cos(el), -math.sin(el)],
        [0.0, math.sin(el), math.cos(el)],
    ])
    # Map world Z up in screen Y: first swap Y/Z cleanly via base matrix
    base_z_up = np.array([
        [1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0],
        [0.0, -1.0, 0.0],
    ])
    rot_iso = rx @ base_z_up @ rz

    # 2. Front orthographic view: X right, Y up (for cradle_shim) or X right, Z up (for knob)
    if manifest is not None and isinstance(manifest.inputs, CradleShimInput):
        rot_front = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
        front_title = "Front Orthographic (Width X vs Height Y)"
        front_dims = (f"X={ext[0]:.2f} mm", f"Y={ext[1]:.2f} mm")
        rot_side = np.array([[0.0, 0.0, 1.0], [0.0, 1.0, 0.0], [-1.0, 0.0, 0.0]])
        side_title = "Side Orthographic (Depth Z vs Height Y)"
        side_dims = (f"Z={ext[2]:.2f} mm", f"Y={ext[1]:.2f} mm")
    else:
        rot_front = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]])
        front_title = "Front Orthographic (Width X vs Height Z)"
        front_dims = (f"X={ext[0]:.2f} mm", f"Z={ext[2]:.2f} mm")
        rot_side = np.array([[0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]])
        side_title = "Side Orthographic (Depth Y vs Height Z)"
        side_dims = (f"Y={ext[1]:.2f} mm", f"Z={ext[2]:.2f} mm")

    title_h = 26
    sub_rects = [(p[0], p[1] + title_h, p[2], p[3]) for p in panels]

    _render_projected_mesh(draw, mesh, rot_iso, sub_rects[0], show_dim_bars=False)
    _render_projected_mesh(
        draw, mesh, rot_front, sub_rects[1], show_dim_bars=True, dim_labels=front_dims
    )
    _render_projected_mesh(
        draw, mesh, rot_side, sub_rects[2], show_dim_bars=True, dim_labels=side_dims
    )
    sec_title = _render_cross_section_panel(draw, mesh, sub_rects[3], manifest, artifact)

    panel_titles = [
        "1. Isometric Shaded View",
        f"2. {front_title}",
        f"3. {side_title}",
        f"4. {sec_title}",
    ]
    f_title = _font(13)
    for p, title in zip(panels, panel_titles):
        draw.rectangle([p[0] + 1, p[1] + 1, p[2] - 1, p[1] + title_h], fill=(246, 247, 249))
        draw.line([(p[0], p[1] + title_h), (p[2], p[1] + title_h)], fill=_BORDER, width=1)
        draw.text((p[0] + 10, p[1] + 6), title, fill=_INK, font=f_title)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- deterministic assembly check

def _mesh_contains_points(mesh: trimesh.Trimesh, points: np.ndarray) -> np.ndarray:
    """Pure-numpy vectorized ray-casting point-in-watertight-mesh test (no rtree needed)."""
    pts = np.asarray(points, dtype=np.float64)
    if len(pts) == 0:
        return np.zeros((0,), dtype=bool)
    tris = np.asarray(mesh.triangles, dtype=np.float64)  # (T, 3, 3)
    v0 = tris[:, 0, :]
    e1 = tris[:, 1, :] - v0
    e2 = tris[:, 2, :] - v0
    # Irrational ray direction avoids grazing coplanar edges/vertices
    ray_dir = np.array([0.713142, 0.521739, 0.468311], dtype=np.float64)
    ray_dir /= np.linalg.norm(ray_dir)

    h = np.cross(np.broadcast_to(ray_dir, e2.shape), e2)  # (T, 3)
    a = np.einsum("ij,ij->i", e1, h)  # (T,)
    valid = np.abs(a) > 1e-10
    v0 = v0[valid]
    e1 = e1[valid]
    e2 = e2[valid]
    h = h[valid]
    f = 1.0 / a[valid]

    inside = np.zeros(len(pts), dtype=bool)
    for i, orig in enumerate(pts):
        s = orig - v0  # (T, 3)
        u = f * np.einsum("ij,ij->i", s, h)
        m1 = (u >= 0.0) & (u <= 1.0)
        if not np.any(m1):
            continue
        q = np.cross(s[m1], e1[m1])
        v = f[m1] * (q @ ray_dir)
        m2 = (v >= 0.0) & (u[m1] + v <= 1.0)
        if not np.any(m2):
            continue
        t = f[m1][m2] * np.einsum("ij,ij->i", e2[m1][m2], q[m2])
        hits = int(np.sum(t > 1e-7))
        inside[i] = (hits % 2) == 1
    return inside


def _bed_contact_area_ratio(mesh: trimesh.Trimesh, tol_mm: float = 0.05) -> float:
    """Fraction of mesh XY footprint area resting flush on Z = z_min."""
    z_min = float(mesh.bounds[0][2])
    tris = mesh.triangles
    on_bed = np.all(np.abs(tris[:, :, 2] - z_min) <= tol_mm, axis=1)
    if not np.any(on_bed):
        return 0.0
    bed_area = float(mesh.area_faces[on_bed].sum())
    bbox_xy = max(float(mesh.extents[0] * mesh.extents[1]), 1e-6)
    return round(min(bed_area / bbox_xy, 1.0), 4)


def run_virtual_assembly_check(
    stl_path: str | Path,
    manifest: BuildManifest,
    artifact: ArtifactRecord,
) -> VirtualAssemblyReport:
    """Deterministic synthetic mating-part interference & bed-contact check on an STL mesh."""
    mesh = trimesh.load(str(stl_path), force="mesh")
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        return VirtualAssemblyReport(
            passed=False,
            checks=[
                FeatureCheckResult(
                    name="virtual_mesh_loaded",
                    passed=False,
                    expected="non-empty solid mesh",
                    actual="empty",
                    detail=f"Could not load triangles from {stl_path}",
                )
            ],
            summary="Virtual assembly check failed: STL mesh could not be loaded.",
        )

    checks: list[FeatureCheckResult] = []
    bmin, bmax = mesh.bounds[0], mesh.bounds[1]
    ext = mesh.extents

    if isinstance(manifest.inputs, CradleShimInput):
        inp = manifest.inputs
        # 1. Envelope fit inside cradle slot width and insertion height
        w_ok = float(ext[0]) <= inp.slot_width_mm - 0.1
        h_ok = float(ext[1]) <= inp.insertion_depth_mm + 0.05
        checks.append(
            FeatureCheckResult(
                name="virtual_slot_envelope_fit",
                passed=w_ok and h_ok,
                expected=f"X <= {inp.slot_width_mm - 0.1:.2f} mm, Y <= {inp.insertion_depth_mm + 0.05:.2f} mm",
                actual=f"X = {ext[0]:.2f} mm, Y = {ext[1]:.2f} mm",
                detail="Printed shim envelope clears nominal cradle slot width and insertion height.",
            )
        )

        # 2. Mating depth clearance against ghost device (exclude top retainer lip zone)
        lip_h = 2.0 if inp.retainer_lip else 0.0
        y_mating_max = float(bmax[1]) - lip_h - 0.5
        mating_verts = mesh.vertices[mesh.vertices[:, 1] <= y_mating_max]
        z_mating_thickness = (
            float(mating_verts[:, 2].max() - bmin[2])
            if len(mating_verts) > 0
            else float(ext[2])
        )
        nom_gap = round(inp.usable_opening_mm - inp.device_thickness_mm - z_mating_thickness, 4)
        checks.append(
            FeatureCheckResult(
                name="virtual_device_depth_clearance",
                passed=nom_gap > 0.0,
                expected="> 0.00 mm nominal clearance between shim and ghost device",
                actual=f"{nom_gap:+.2f} mm (measured mesh shim thickness {z_mating_thickness:.2f} mm)",
                detail="Ghost device fits without intersecting the printed shim mating face.",
            )
        )

        # 3. Cable cutout clearance zone for full parts when charging_required
        if inp.charging_required and inp.bottom_cable_cutout_width_mm and artifact.role == "full_part":
            mid_x = 0.5 * (float(bmin[0]) + float(bmax[0]))
            half_cut = 0.5 * inp.bottom_cable_cutout_width_mm - 0.4
            xs = np.linspace(mid_x - max(half_cut, 0.2), mid_x + max(half_cut, 0.2), 7)
            ys = np.linspace(float(bmin[1]) + 0.4, min(float(bmin[1]) + 4.0, float(bmax[1]) - 0.5), 5)
            zs = np.linspace(float(bmin[2]) + 0.2, float(bmin[2]) + max(z_mating_thickness - 0.2, 0.3), 4)
            gx, gy, gz = np.meshgrid(xs, ys, zs)
            pts = np.column_stack([gx.ravel(), gy.ravel(), gz.ravel()])
            hits = int(np.sum(_mesh_contains_points(mesh, pts)))
            checks.append(
                FeatureCheckResult(
                    name="virtual_cable_cutout_clear",
                    passed=(hits == 0),
                    expected="0 solid collisions in bottom-center cable zone",
                    actual=f"{hits} / {len(pts)} sample points hit solid",
                    detail="Verifies the bottom charging cable cutout opens cleanly through the shim base.",
                )
            )

        # 4. Bed adhesion contact on flat_front (Z = z_min)
        bed_ratio = _bed_contact_area_ratio(mesh)
        checks.append(
            FeatureCheckResult(
                name="virtual_bed_contact_flat_front",
                passed=bed_ratio >= 0.35,
                expected=">= 35% XY footprint flat on Z=0 print bed",
                actual=f"{bed_ratio * 100:.1f}%",
                detail="Confirms self-supporting flat_front print orientation without floating base.",
            )
        )

    elif isinstance(manifest.inputs, DShaftKnobInput):
        inp = manifest.inputs
        plan = manifest.clearance_plan
        bore_depth = float(getattr(plan, "bore_depth_mm", inp.shaft_length_mm))
        cap_t = float(getattr(plan, "top_cap_thickness_mm", 3.0))

        # 1. Synthetic nominal D-shaft seated inside bore mouth -> must have 0 collisions
        r_shaft = 0.5 * inp.shaft_diameter_mm - 0.05
        flat_x = inp.shaft_flat_thickness_mm - 0.5 * inp.shaft_diameter_mm - 0.05
        z_start = float(bmin[2]) + cap_t + 0.4
        z_end = float(bmax[2]) - 0.2
        shaft_pts: list[list[float]] = []
        for z_val in np.linspace(z_start, z_end, 6):
            for rad in (0.3 * r_shaft, 0.7 * r_shaft, r_shaft):
                for i in range(24):
                    ang = 2.0 * math.pi * i / 24.0
                    px = rad * math.cos(ang)
                    py = rad * math.sin(ang)
                    if px <= flat_x:
                        shaft_pts.append([px, py, float(z_val)])
        pts_arr = np.asarray(shaft_pts, dtype=np.float64)
        hits = int(np.sum(_mesh_contains_points(mesh, pts_arr))) if len(pts_arr) else 0
        checks.append(
            FeatureCheckResult(
                name="virtual_d_shaft_no_collision",
                passed=(hits == 0),
                expected="0 solid collisions for nominal mating D-shaft inside bore",
                actual=f"{hits} / {len(pts_arr)} sample points collided",
                detail="Tests synthetic D-shaft insertion across the full blind bore depth.",
            )
        )

        # 2. Anti-rotation D-flat engagement: probe chord keeper just past bore flat
        bore_od = artifact.bore_diameter_mm or float(getattr(plan, "nominal_bore_diameter_mm", inp.shaft_diameter_mm + 0.25))
        bore_flat = artifact.bore_flat_thickness_mm or float(getattr(plan, "nominal_bore_flat_thickness_mm", inp.shaft_flat_thickness_mm + 0.25))
        bore_r = 0.5 * bore_od
        bore_flat_x = bore_flat - bore_r
        chord_probe_x = 0.5 * (bore_flat_x + bore_r)
        z_mid = 0.5 * (z_start + z_end)
        chord_probes = np.array([
            [chord_probe_x, 0.0, z_mid],
            [chord_probe_x, 0.25 * bore_r, z_mid],
            [chord_probe_x, -0.25 * bore_r, z_mid],
        ])
        chord_hits = int(np.sum(_mesh_contains_points(mesh, chord_probes)))
        checks.append(
            FeatureCheckResult(
                name="virtual_d_flat_engagement",
                passed=(chord_hits == len(chord_probes)),
                expected=f"{len(chord_probes)} / {len(chord_probes)} chord-keeper probes inside solid",
                actual=f"{chord_hits} / {len(chord_probes)} inside solid",
                detail="Confirms the anti-rotation D-flat chord exists inside the bore wall.",
            )
        )

        # 3. Closed top cap sitting flat on Z=0 (cap_down_bore_up)
        bed_ratio = _bed_contact_area_ratio(mesh)
        checks.append(
            FeatureCheckResult(
                name="virtual_bed_contact_cap_down",
                passed=bed_ratio >= 0.50,
                expected=">= 50% XY footprint flat on Z=0 closed cap",
                actual=f"{bed_ratio * 100:.1f}%",
                detail="Confirms cap_down_bore_up orientation needs zero internal bore supports.",
            )
        )

    all_ok = all(c.passed for c in checks)
    failed_names = [c.name for c in checks if not c.passed]
    summary = (
        f"All {len(checks)} deterministic virtual assembly checks passed."
        if all_ok
        else f"Virtual assembly check failed ({len(failed_names)}/{len(checks)}): {', '.join(failed_names)}."
    )
    return VirtualAssemblyReport(passed=all_ok, checks=checks, summary=summary)


# ---------------------------------------------------------------- Gemini VLM judge


def _field(obj: object, name: str, default: object = None) -> object:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _extract_thought_text(delta: object) -> str | None:
    text = _field(delta, "text")
    if isinstance(text, str) and text:
        return text
    content = _field(delta, "content")
    if content is not None:
        c_text = _field(content, "text")
        if isinstance(c_text, str) and c_text:
            return c_text
        if isinstance(content, str) and content:
            return content
    return None


def _extract_interaction_output_text(interaction: object) -> str | None:
    if interaction is None:
        return None
    out = _field(interaction, "output_text")
    if isinstance(out, str) and out.strip():
        return out
    steps = _field(interaction, "steps")
    if isinstance(steps, list):
        parts: list[str] = []
        for step in steps:
            if _field(step, "type") == "model_output":
                content = _field(step, "content")
                if isinstance(content, list):
                    for item in content:
                        if _field(item, "type") == "text":
                            t = _field(item, "text")
                            if isinstance(t, str) and t:
                                parts.append(t)
        joined = "".join(parts)
        if joined.strip():
            return joined
    return None


def _build_judge_input_blocks(
    plate_png: bytes,
    manifest: BuildManifest,
    artifact: ArtifactRecord,
    assembly: VirtualAssemblyReport,
    *,
    source_photo_bytes: bytes | None = None,
    source_photo_mime: str | None = None,
) -> list[dict]:
    brief = {
        "template_name": manifest.template_name,
        "artifact_label": artifact.label,
        "artifact_role": artifact.role,
        "intended_print_orientation": manifest.intended_print_orientation,
        "inputs": manifest.inputs.model_dump(mode="json"),
        "cad_gate_passed": artifact.gate_report.passed,
        "cad_gate_failures": artifact.gate_report.failure_reasons,
        "mesh_bbox_mm": list(artifact.gate_report.mesh_check.bbox_mm),
        "virtual_assembly_passed": assembly.passed,
        "virtual_assembly_checks": [
            {"name": c.name, "passed": c.passed, "actual": c.actual, "expected": c.expected}
            for c in assembly.checks
        ],
    }

    blocks: list[dict] = [
        {
            "type": "text",
            "text": (
                "Inspect this 4-panel orthographic + mating cross-section STL inspection plate "
                "against the following build specification and deterministic check summary:\n"
                + json.dumps(brief, indent=2)
            ),
        },
        {
            "type": "image",
            "mime_type": "image/png",
            "data": base64.b64encode(plate_png).decode("ascii"),
        },
    ]
    if source_photo_bytes is not None and source_photo_mime is not None:
        norm_mime = validate_photo_bytes(
            source_photo_bytes, source_photo_mime, max_image_bytes=MAX_PHOTO_UPLOAD_BYTES
        )
        blocks.append({"type": "text", "text": "Reference user photograph of the target object:"})
        blocks.append({
            "type": "image",
            "mime_type": norm_mime,
            "data": base64.b64encode(source_photo_bytes).decode("ascii"),
        })
    return blocks


def _classify_judge_error(exc: Exception) -> RuntimeError:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    if status == 429:
        return RuntimeError("Gemini Virtual Judge rate-limited (HTTP 429). Try again shortly.")
    if isinstance(exc, TimeoutError) or any("Timeout" in c.__name__ for c in type(exc).__mro__):
        return RuntimeError(f"Gemini Virtual Judge timed out after {int(REQUEST_TIMEOUT_S)}s.")
    detail = _redact_secrets(f"{type(exc).__name__}: {exc}")
    return RuntimeError(f"Gemini Virtual Judge failed ({detail}).")


def _assemble_judge_result(
    *,
    manifest: BuildManifest,
    artifact: ArtifactRecord,
    target_plate: Path,
    assembly: VirtualAssemblyReport,
    vlm_out: VirtualJudgeOutput | None,
    used_model: str | None,
    interaction_id: str | None = None,
) -> VirtualJudgeResult:
    deterministic_ok = artifact.gate_report.passed and assembly.passed

    if vlm_out is not None:
        rubric = {
            "intent_alignment": f"{vlm_out.intent_alignment.status}: {vlm_out.intent_alignment.note}",
            "feature_placement": f"{vlm_out.feature_placement.status}: {vlm_out.feature_placement.note}",
            "visual_clearance": f"{vlm_out.visual_clearance.status}: {vlm_out.visual_clearance.note}",
            "printability_orientation": f"{vlm_out.printability_orientation.status}: {vlm_out.printability_orientation.note}",
            "ergonomics_safety": f"{vlm_out.ergonomics_safety.status}: {vlm_out.ergonomics_safety.note}",
        }
        flags = list(vlm_out.flags)
        verdict: JudgeVerdict = vlm_out.verdict
        summary = vlm_out.summary
        limitations = list(vlm_out.cannot_verify_without_printer) or list(DEFAULT_PHYSICAL_LIMITATIONS)
    else:
        used_model = "deterministic_virtual_judge"
        rubric = {
            c.name: f"{'PASS' if c.passed else 'FAIL'}: {c.actual}"
            for c in assembly.checks
        }
        flags = [f"{c.name}: {c.actual}" for c in assembly.checks if not c.passed]
        verdict = "PASS" if deterministic_ok else "FAIL"
        summary = (
            f"Deterministic virtual plate & assembly check {'passed' if deterministic_ok else 'failed'} "
            f"(offline mode; VLM critique skipped). Physical coupon print still required for FDM tolerance proof."
        )
        limitations = list(DEFAULT_PHYSICAL_LIMITATIONS)

    # Hard invariant: advisory virtual judge MUST return FAIL whenever deterministic checks failed
    if not deterministic_ok and verdict != "FAIL":
        orig_verdict = verdict
        verdict = "FAIL"
        flags.insert(
            0,
            f"Downgraded from {orig_verdict} because deterministic CAD gate or virtual assembly check failed.",
        )

    critique = VisualCritiqueNote(
        advisory_only=True,
        model=used_model,
        verdict=verdict,
        assembly_passed=assembly.passed,
        assembly_checks=assembly.checks,
        rubric=rubric,
        flags=flags,
        cannot_verify_without_printer=limitations,
        render_plate_path=str(target_plate),
        summary=summary,
    )
    return VirtualJudgeResult(
        build_id=manifest.build_id,
        artifact_label=artifact.label,
        render_plate_path=str(target_plate),
        assembly_report=assembly,
        critique=critique,
        interaction_id=interaction_id,
    )


def _call_gemini_judge(
    plate_png: bytes,
    manifest: BuildManifest,
    artifact: ArtifactRecord,
    assembly: VirtualAssemblyReport,
    *,
    source_photo_bytes: bytes | None = None,
    source_photo_mime: str | None = None,
    model: str | None = None,
    thinking_level: str | None = None,
) -> tuple[VirtualJudgeOutput, str, str | None]:
    resolved_model = (model or "").strip() or judge_model()
    resolved_thinking = (thinking_level or "").strip().lower() or thinking_judge()

    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "Live Virtual Judge requires the unified `google-genai` SDK."
        ) from exc

    api_key = gemini_api_key()
    if not api_key:
        raise RuntimeError(
            "Live Virtual Judge requires GEMINI_API_KEY (or run with --offline for deterministic checks only)."
        )

    blocks = _build_judge_input_blocks(
        plate_png,
        manifest,
        artifact,
        assembly,
        source_photo_bytes=source_photo_bytes,
        source_photo_mime=source_photo_mime,
    )

    client = genai.Client(api_key=api_key)
    try:
        interaction = client.interactions.create(
            model=resolved_model,
            system_instruction=VIRTUAL_JUDGE_SYSTEM_INSTRUCTION,
            input=blocks,
            store=True,
            generation_config={"thinking_level": resolved_thinking},
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": VirtualJudgeOutput.model_json_schema(),
            },
            timeout=REQUEST_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 - redact any key-shaped token
        raise _classify_judge_error(exc) from None

    status = getattr(interaction, "status", None)
    if status not in (None, "completed"):
        raise RuntimeError(f"Gemini Virtual Judge returned non-completed status={status!r}.")
    output_text = _extract_interaction_output_text(interaction)
    if not isinstance(output_text, str) or not output_text.strip():
        raise RuntimeError("Gemini Virtual Judge returned empty output.")
    interaction_id = getattr(interaction, "id", None)
    if not isinstance(interaction_id, str) or not interaction_id.strip():
        interaction_id = None
    return VirtualJudgeOutput.model_validate_json(output_text), resolved_model, interaction_id


def judge_artifact(
    manifest: BuildManifest,
    artifact: ArtifactRecord,
    *,
    source_photo_path: str | Path | None = None,
    source_photo_bytes: bytes | None = None,
    source_photo_mime: str | None = None,
    offline: bool = False,
    model: str | None = None,
    thinking_level: str | None = None,
    replay_verdict: VirtualJudgeOutput | None = None,
    plate_out_path: str | Path | None = None,
) -> VirtualJudgeResult:
    """Run full printer-free Virtual Judge (render plate + assembly check + advisory VLM critique)."""
    stl_path = Path(artifact.stl_path)
    if not stl_path.is_file():
        raise FileNotFoundError(f"Artifact STL file not found: {stl_path}")

    plate_png = render_stl_plate(stl_path, manifest=manifest, artifact=artifact)
    target_plate = (
        Path(plate_out_path)
        if plate_out_path is not None
        else stl_path.with_name(f"{stl_path.stem}_plate.png")
    )
    target_plate.parent.mkdir(parents=True, exist_ok=True)
    target_plate.write_bytes(plate_png)

    assembly = run_virtual_assembly_check(stl_path, manifest, artifact)

    if source_photo_path is not None and source_photo_bytes is None:
        p = Path(source_photo_path)
        source_photo_bytes = p.read_bytes()
        source_photo_mime = _mime_for_image(p)

    vlm_out: VirtualJudgeOutput | None = replay_verdict
    used_model: str | None = "replay_judge" if replay_verdict is not None else None
    interaction_id: str | None = None

    if vlm_out is None and not offline and not offline_replay():
        call_res = _call_gemini_judge(
            plate_png,
            manifest,
            artifact,
            assembly,
            source_photo_bytes=source_photo_bytes,
            source_photo_mime=source_photo_mime,
            model=model,
            thinking_level=thinking_level,
        )
        if len(call_res) == 3:
            vlm_out, used_model, interaction_id = call_res
        else:
            vlm_out, used_model = call_res  # type: ignore[misc]

    return _assemble_judge_result(
        manifest=manifest,
        artifact=artifact,
        target_plate=target_plate,
        assembly=assembly,
        vlm_out=vlm_out,
        used_model=used_model,
        interaction_id=interaction_id,
    )


def stream_judge_artifact(
    manifest: BuildManifest,
    artifact: ArtifactRecord,
    *,
    source_photo_path: str | Path | None = None,
    source_photo_bytes: bytes | None = None,
    source_photo_mime: str | None = None,
    offline: bool = False,
    model: str | None = None,
    thinking_level: str | None = None,
    replay_verdict: VirtualJudgeOutput | None = None,
    replay_events: Iterable | None = None,
    plate_out_path: str | Path | None = None,
) -> Iterator[dict]:
    """Stream printer-free Virtual Judge events: plate_ready -> live VLM deltas -> completed."""
    stl_path = Path(artifact.stl_path)
    if not stl_path.is_file():
        raise FileNotFoundError(f"Artifact STL file not found: {stl_path}")

    # Step A (~100 ms): render 4-view plate + deterministic virtual assembly check
    plate_png = render_stl_plate(stl_path, manifest=manifest, artifact=artifact)
    target_plate = (
        Path(plate_out_path)
        if plate_out_path is not None
        else stl_path.with_name(f"{stl_path.stem}_plate.png")
    )
    target_plate.parent.mkdir(parents=True, exist_ok=True)
    target_plate.write_bytes(plate_png)

    assembly = run_virtual_assembly_check(stl_path, manifest, artifact)
    yield {
        "event": "plate_ready",
        "build_id": manifest.build_id,
        "artifact_label": artifact.label,
        "render_plate_path": str(target_plate),
        "assembly_report": assembly.model_dump(mode="json"),
    }

    if source_photo_path is not None and source_photo_bytes is None:
        p = Path(source_photo_path)
        source_photo_bytes = p.read_bytes()
        source_photo_mime = _mime_for_image(p)

    resolved_model = (model or "").strip() or judge_model()
    resolved_thinking = (thinking_level or "").strip().lower() or thinking_judge()

    vlm_out: VirtualJudgeOutput | None = None
    used_model: str | None = None
    interaction_id: str | None = None

    # Step B: stream Gemini Interactions SSE events (or iterate replay_events in tests)
    event_stream: Iterable | None = None
    if replay_events is not None and not offline:
        event_stream = replay_events
        used_model = resolved_model
        yield {
            "event": "status",
            "message": f"Streaming {resolved_model} ({resolved_thinking}) visual rubric…",
        }
    elif replay_verdict is not None:
        vlm_out = replay_verdict
        used_model = "replay_judge"
    elif not offline and not offline_replay():
        try:
            from google import genai
        except ImportError as exc:
            raise RuntimeError(
                "Live Virtual Judge requires the unified `google-genai` SDK."
            ) from exc

        api_key = gemini_api_key()
        if not api_key:
            raise RuntimeError(
                "Live Virtual Judge requires GEMINI_API_KEY (or run with --offline for deterministic checks only)."
            )

        blocks = _build_judge_input_blocks(
            plate_png,
            manifest,
            artifact,
            assembly,
            source_photo_bytes=source_photo_bytes,
            source_photo_mime=source_photo_mime,
        )
        yield {
            "event": "status",
            "message": f"Streaming {resolved_model} ({resolved_thinking}) visual rubric…",
        }
        client = genai.Client(api_key=api_key)
        try:
            event_stream = client.interactions.create(
                model=resolved_model,
                system_instruction=VIRTUAL_JUDGE_SYSTEM_INSTRUCTION,
                input=blocks,
                store=True,
                stream=True,
                generation_config={"thinking_level": resolved_thinking},
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": VirtualJudgeOutput.model_json_schema(),
                },
                timeout=REQUEST_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 - redact any key-shaped token
            raise _classify_judge_error(exc) from None
        used_model = resolved_model

    if event_stream is not None:
        text_chunks: list[str] = []
        completed_status: object = None
        saw_completed_event = False
        stream_iter = iter(event_stream)
        while True:
            try:
                event = next(stream_iter)
            except StopIteration:
                break
            except Exception as exc:  # noqa: BLE001 - redact any key-shaped token
                raise _classify_judge_error(exc) from None

            event_type = _field(event, "event_type")
            if event_type == "interaction.created":
                ix_obj = _field(event, "interaction")
                ix_id = _field(ix_obj, "id")
                if isinstance(ix_id, str) and ix_id.strip():
                    interaction_id = ix_id.strip()
            elif event_type == "step.delta":
                delta = _field(event, "delta")
                delta_type = _field(delta, "type")
                if delta_type == "thought_summary":
                    thought_text = _extract_thought_text(delta)
                    if thought_text:
                        yield {
                            "event": "thought_delta",
                            "text": _redact_secrets(thought_text),
                        }
                elif delta_type == "text":
                    chunk = _field(delta, "text")
                    if isinstance(chunk, str) and chunk:
                        text_chunks.append(chunk)
                        yield {
                            "event": "text_delta",
                            "chars": sum(len(c) for c in text_chunks),
                        }
            elif event_type == "interaction.completed":
                saw_completed_event = True
                ix_obj = _field(event, "interaction")
                ix_id = _field(ix_obj, "id")
                if isinstance(ix_id, str) and ix_id.strip():
                    interaction_id = ix_id.strip()
                completed_status = _field(ix_obj, "status")
                if not text_chunks:
                    fallback_text = _extract_interaction_output_text(ix_obj)
                    if fallback_text:
                        text_chunks.append(fallback_text)
            elif event_type == "error":
                err = _field(event, "error")
                err_code = _field(err, "code")
                err_msg = _field(err, "message")
                if err_code == 429 or str(err_code) == "429":
                    raise RuntimeError(
                        "Gemini Virtual Judge rate-limited (HTTP 429). Try again shortly."
                    )
                detail = _redact_secrets(
                    f"{err_code}: {err_msg}" if err_code else str(err_msg or "stream error")
                )
                raise RuntimeError(f"Gemini Virtual Judge failed ({detail}).")

        if not saw_completed_event:
            raise RuntimeError(
                "Gemini Virtual Judge stream interrupted before interaction.completed (premature EOF; retry)."
            )
        if completed_status not in (None, "completed"):
            raise RuntimeError(
                f"Gemini Virtual Judge returned non-completed status={completed_status!r}."
            )
        output_text = "".join(text_chunks)
        if not output_text.strip():
            raise RuntimeError("Gemini Virtual Judge returned empty output.")
        vlm_out = VirtualJudgeOutput.model_validate_json(output_text)

    # Step C: assemble final VisualCritiqueNote + VirtualJudgeResult with deterministic hard invariant
    final_result = _assemble_judge_result(
        manifest=manifest,
        artifact=artifact,
        target_plate=target_plate,
        assembly=assembly,
        vlm_out=vlm_out,
        used_model=used_model,
        interaction_id=interaction_id,
    )
    yield {
        "event": "completed",
        "interaction_id": interaction_id,
        "offline_used": bool(
            offline or offline_replay() or (replay_verdict is not None and replay_events is None)
        ),
        "result": final_result.model_dump(mode="json"),
    }
