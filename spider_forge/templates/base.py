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
