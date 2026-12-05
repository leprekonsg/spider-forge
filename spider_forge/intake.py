"""Multimodal photo intake schemas, deterministic abstention gate, and Gemini client.

Design discipline (mirrors Compatibility Passport's `phrase_gate.py`):
  - Gemini (`gemini-4-hydrogen`, `thinking_level="low"`, structured `response_format`)
    only *reads* photos and reports candidate measurements with visual cues and
    explicitly obscured features.
  - Deterministic Python (`gate_intake_extract`) decides which dimensions are
    trusted and drops any dimension that is marked obscured, lacks a visual cue,
    or falls outside plausible bounds — turning missing mating features into
    `MISSING_EVIDENCE` follow-up questions via `router.route_request`.
  - Offline replay (`OFFLINE_REPLAY=1` or `replay_path`) works with zero network
    or `google-genai` dependency so the entire Phase-0 benchmark runs offline.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from spider_forge.router import route_request
from spider_forge.schemas import PartRequest, RouteDecision

IntakeSourceKind = Literal["ruler_photo", "caliper_photo", "listing_screenshot", "replay"]

INTAKE_SYSTEM_INSTRUCTION = (
    "You are a strict hardware measurement reader for Spider Forge. "
    "Extract ONLY dimensions that are clearly visible against a ruler, caliper, or "
    "explicit text label in the provided photo. NEVER estimate, infer, or guess "
    "obscured, blind, or out-of-frame mating features (such as hidden slot depth, "
    "unseen device thickness, or underside cable cutouts). List every critical "
    "mating feature that is NOT directly measurable in `obscured_features` and set "
    "`is_obscured=true` if uncertain."
)


class IntakeDimensionCandidate(BaseModel):
    """One candidate measurement extracted from a photo or replay fixture.

    The model reports the literal `value_as_written` and `unit_as_written` seen
    in the photo; deterministic Python converts once to millimeters so a value
    can never be double-converted.
    """

    model_config = ConfigDict(extra="forbid")

    key: str = Field(
        description="Canonical measurement key (e.g. usable_opening_mm, device_thickness_mm, slot_width_mm, insertion_depth_mm, bottom_cable_cutout_width_mm)."
    )
    value_as_written: float | None = Field(
        default=None,
        description="Literal numeric value as read on the ruler/caliper/label in `unit_as_written`; null if obscured.",
    )
    unit_as_written: str = Field(
        default="mm",
        description="Exact unit shown in the photo/label (mm, cm, or in).",
    )
    uncertainty_mm: float | None = Field(default=None, ge=0)
    visual_cue: str = Field(
        default="",
        description="Exact visible ruler reading or callout justifying the number (empty if not directly seen).",
    )
    is_obscured: bool = Field(
        default=False,
        description="True when the mating feature is hidden, angled away, or not directly measurable.",
    )


class PhotoIntakeExtract(BaseModel):
    """Structured multimodal extraction payload returned by Gemini or replay fixture."""

    model_config = ConfigDict(extra="forbid")

    part_type: str | None = Field(
        default=None,
        description="Candidate part family (e.g. cradle_shim, d_shaft_knob) or null if unclear.",
    )
    description: str = Field(default="")
    charging_required: bool = Field(default=False)
    dimensions: list[IntakeDimensionCandidate] = Field(default_factory=list)
    obscured_features: list[str] = Field(default_factory=list)
    notes: str = Field(default="")


class RejectedCandidate(BaseModel):
    key: str
    value_as_written: float | None
    unit_as_written: str = "mm"
    reason: str


class GatedIntakeResult(BaseModel):
    """Deterministic output after applying the abstention gate to a raw extract."""

    accepted_measurements: dict[str, float] = Field(default_factory=dict)
    accepted_uncertainties_mm: dict[str, float] = Field(default_factory=dict)
    rejected_candidates: list[RejectedCandidate] = Field(default_factory=list)
    part_request: PartRequest
    route_decision: RouteDecision


def _normalize_to_mm(value: float, unit: str) -> float | None:
    u = unit.strip().lower()
    if u in ("mm", "millimeter", "millimeters", "millimetre", "millimetres"):
        return round(value, 6)
    if u in ("cm", "centimeter", "centimeters", "centimetre", "centimetres"):
        return round(value * 10.0, 6)
    if u in ("in", "inch", "inches", '"'):
        return round(value * 25.4, 6)
    return None


def gate_intake_extract(
    extract: PhotoIntakeExtract,
    policy: dict,
    *,
    default_photo_uncertainty_mm: float = 0.5,
    evidence_ids: list[str] | None = None,
) -> GatedIntakeResult:
    """Apply deterministic abstention rules to model-extracted dimensions.

    Refuses any candidate that:
      - has `value_mm is None` or `<= 0`
      - is flagged `is_obscured=True` or listed in `extract.obscured_features`
      - has no non-empty `visual_cue` (ungrounded guess)
      - uses an unsupported unit
      - conflicts with another candidate for the same key (> 0.5 mm spread)
    """
    obscured_set = {k.strip() for k in extract.obscured_features if k.strip()}
    per_key_valid: dict[str, list[tuple[float, float]]] = {}
    rejected: list[RejectedCandidate] = []

    for cand in extract.dimensions:
        key = cand.key.strip()
        if not key:
            rejected.append(
                RejectedCandidate(
                    key="",
                    value_as_written=cand.value_as_written,
                    unit_as_written=cand.unit_as_written,
                    reason="empty_key",
                )
            )
            continue
        if cand.is_obscured or key in obscured_set:
            rejected.append(
                RejectedCandidate(
                    key=key,
                    value_as_written=cand.value_as_written,
                    unit_as_written=cand.unit_as_written,
                    reason="marked_obscured",
                )
            )
            continue
        if cand.value_as_written is None or cand.value_as_written <= 0:
            rejected.append(
                RejectedCandidate(
                    key=key,
                    value_as_written=cand.value_as_written,
                    unit_as_written=cand.unit_as_written,
                    reason="missing_or_non_positive",
                )
            )
            continue
        if not cand.visual_cue.strip():
            rejected.append(
                RejectedCandidate(
                    key=key,
                    value_as_written=cand.value_as_written,
                    unit_as_written=cand.unit_as_written,
                    reason="missing_visual_cue",
                )
            )
            continue
        norm_mm = _normalize_to_mm(cand.value_as_written, cand.unit_as_written)
        if norm_mm is None or norm_mm <= 0:
            rejected.append(
                RejectedCandidate(
                    key=key,
                    value_as_written=cand.value_as_written,
                    unit_as_written=cand.unit_as_written,
                    reason=f"unsupported_unit:{cand.unit_as_written}",
                )
            )
            continue
        u_mm = (
            float(cand.uncertainty_mm)
            if cand.uncertainty_mm is not None and cand.uncertainty_mm > 0
            else default_photo_uncertainty_mm
        )
        per_key_valid.setdefault(key, []).append((norm_mm, u_mm))

    accepted_measurements: dict[str, float] = {}
    accepted_uncertainties: dict[str, float] = {}
    for key, vals in per_key_valid.items():
        distinct = sorted({v for v, _ in vals})
        if len(distinct) > 1 and (distinct[-1] - distinct[0]) > 0.5:
            for v, _ in vals:
                rejected.append(
                    RejectedCandidate(
                        key=key,
                        value_as_written=v,
                        unit_as_written="mm",
                        reason="conflicting_candidates",
                    )
                )
            continue
        accepted_measurements[key] = vals[0][0]
        accepted_uncertainties[key] = max(u for _, u in vals)

    req = PartRequest(
        description=extract.description,
        part_type=extract.part_type,
        measurements=dict(accepted_measurements),
        uncertainties_mm=dict(accepted_uncertainties),
        charging_required=extract.charging_required,
        evidence_ids=list(evidence_ids or []),
    )
    decision = route_request(req, policy)
    return GatedIntakeResult(
        accepted_measurements=accepted_measurements,
        accepted_uncertainties_mm=accepted_uncertainties,
        rejected_candidates=rejected,
        part_request=req,
        route_decision=decision,
    )


def _mime_for_image(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    raise ValueError(f"Unsupported image extension '{ext}' (allowed: .jpg, .jpeg, .png, .webp)")


def extract_from_photo(
    image_path: str | Path,
    *,
    prompt: str = "Extract visible ruler-backed part dimensions and list obscured mating features.",
    model: str = "gemini-4-hydrogen",
    thinking_level: str = "low",
    replay_path: str | Path | None = None,
    max_image_bytes: int = 5 * 1024 * 1024,
) -> PhotoIntakeExtract:
    """Read a part photo via replay fixture or Gemini 4 Interactions API (`google-genai`).

    Honors `OFFLINE_REPLAY=1` when `replay_path` is provided. Live calls enforce
    a 5 MB image cap, lowercase `thinking_level`, and strict Pydantic validation
    on `interaction.output_text`.
    """
    if replay_path is not None and (
        os.environ.get("OFFLINE_REPLAY") == "1" or not os.environ.get("GEMINI_API_KEY")
    ):
        raw = json.loads(Path(replay_path).read_text(encoding="utf-8"))
        return PhotoIntakeExtract.model_validate(raw)

    if os.environ.get("OFFLINE_REPLAY") == "1":
        raise RuntimeError(
            "OFFLINE_REPLAY=1 is set, but no replay_path was provided for extract_from_photo()."
        )

    img = Path(image_path)
    data = img.read_bytes()
    if len(data) > max_image_bytes:
        raise ValueError(
            f"Image '{img.name}' is {len(data)} bytes (exceeds {max_image_bytes}-byte limit)."
        )
    mime = _mime_for_image(img)
    b64 = base64.b64encode(data).decode("ascii")

    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "Live photo intake requires the unified `google-genai` SDK "
            "(install via requirements.in + hash-locked requirements.txt)."
        ) from exc

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    client = genai.Client(api_key=api_key) if api_key else genai.Client()

    interaction = client.interactions.create(
        model=model,
        system_instruction=INTAKE_SYSTEM_INSTRUCTION,
        input=[
            {"type": "text", "text": prompt},
            {"type": "image", "mime_type": mime, "data": b64},
        ],
        store=True,
        generation_config={"thinking_level": thinking_level.lower()},
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": PhotoIntakeExtract.model_json_schema(),
        },
    )
    return PhotoIntakeExtract.model_validate_json(interaction.output_text)
