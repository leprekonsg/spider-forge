"""Common geometry specification types shared between templates and cad_gate."""

from __future__ import annotations

from dataclasses import dataclass

from spider_forge.schemas import ArtifactRole


@dataclass(frozen=True)
class ShimGeometrySpec:
    """Exact deterministic geometry specification for a cradle shim or coupon."""

    label: str
    role: ArtifactRole
    width_mm: float
    height_mm: float
    mating_thickness_mm: float
    retainer_lip_height_mm: float = 0.0
    retainer_lip_depth_mm: float = 0.0
    cable_cutout_width_mm: float | None = None
    cable_cutout_height_mm: float = 0.0
    lead_in_chamfer_mm: float = 0.0

    @property
    def expected_bbox_mm(self) -> tuple[float, float, float]:
        return (
            round(self.width_mm, 6),
            round(self.height_mm, 6),
            round(self.mating_thickness_mm + self.retainer_lip_depth_mm, 6),
        )


@dataclass(frozen=True)
class KnobGeometrySpec:
    """Exact deterministic geometry specification for a D-shaft knob or full-depth coupon.

    Orientation (`cap_down_bore_up`, zero overhangs):
      - Centered in XY around (0, 0), Z in [0, total_height_mm]
      - Solid closed top cap in Z in [0, top_cap_thickness_mm]
      - Blind D-bore cavity in Z in [top_cap_thickness_mm, total_height_mm]
      - D-flat solid chord fills X in [x_flat, R_bore] where x_flat = bore_flat_thickness - R_bore
    """

    label: str
    role: ArtifactRole
    outer_diameter_mm: float
    total_height_mm: float
    bore_diameter_mm: float
    bore_flat_thickness_mm: float
    bore_depth_mm: float
    top_cap_thickness_mm: float

    @property
    def bore_radius_mm(self) -> float:
        return round(self.bore_diameter_mm / 2.0, 6)

    @property
    def flat_x_mm(self) -> float:
        return round(self.bore_flat_thickness_mm - self.bore_radius_mm, 6)

    @property
    def expected_bbox_mm(self) -> tuple[float, float, float]:
        return (
            round(self.outer_diameter_mm, 6),
            round(self.outer_diameter_mm, 6),
            round(self.total_height_mm, 6),
        )
