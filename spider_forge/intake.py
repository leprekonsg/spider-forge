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
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from spider_forge.config import (
    extract_model,
    gemini_api_key,
    offline_replay,
    thinking_extract,
)
from spider_forge.db import (
    get_intake_session,
    log_unsupported_request,
    record_measurement_evidence,
    save_intake_session,
)
from spider_forge.router import route_request
from spider_forge.schemas import PartRequest, RouteDecision

REQUEST_TIMEOUT_S = 60.0
_API_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{10,}")


def _redact_secrets(text: str) -> str:
    """Ensure API keys never leak into error messages or HTTP responses."""
    return _API_KEY_RE.sub("[redacted]", text)[:400]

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

CODE_EXECUTION_RULER_HINT = (
    " When a physical ruler, scale bar, or reference object is visible in the photo, "
    "use Python code execution to measure pixel spans between ruler ticks and the part "
    "edges, compute exact pixel-to-mm ratios (including perspective/homography correction "
    "if needed), and cite the visible ruler ticks in `visual_cue`. "
    "Never guess or extrapolate obscured mating features."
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


ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_PHOTO_UPLOAD_BYTES: int = 5 * 1024 * 1024


class PhotoUploadError(ValueError):
    """Raised when an uploaded image fails server-side MIME, signature, or size checks."""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _mime_for_image(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    raise PhotoUploadError(
        f"Unsupported image extension '{ext}' (allowed: .jpg, .jpeg, .png, .webp)",
        status_code=415,
    )


def validate_photo_bytes(
    data: bytes,
    mime_type: str,
    *,
    max_image_bytes: int = MAX_PHOTO_UPLOAD_BYTES,
) -> str:
    """Validate uploaded photo bytes strictly in memory (size, MIME allowlist, magic bytes)."""
    norm_mime = mime_type.split(";", 1)[0].strip().lower()
    if norm_mime not in ALLOWED_IMAGE_MIMES:
        raise PhotoUploadError(
            f"Unsupported image MIME type '{mime_type}' (allowed: image/jpeg, image/png, image/webp).",
            status_code=415,
        )
    if not data:
        raise PhotoUploadError("Uploaded image is empty.", status_code=400)
    if len(data) > max_image_bytes:
        raise PhotoUploadError(
            f"Image is {len(data)} bytes (exceeds {max_image_bytes}-byte limit).",
            status_code=413,
        )
    if norm_mime == "image/jpeg" and not data.startswith(b"\xff\xd8\xff"):
        raise PhotoUploadError(
            "Image bytes do not match JPEG file signature.",
            status_code=415,
        )
    if norm_mime == "image/png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PhotoUploadError(
            "Image bytes do not match PNG file signature.",
            status_code=415,
        )
    if norm_mime == "image/webp" and not (
        len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    ):
        raise PhotoUploadError(
            "Image bytes do not match WebP file signature.",
            status_code=415,
        )
    return norm_mime


def _photo_extract_response_format() -> dict[str, Any]:
    """Return byte-identical TextResponseFormat dict for PhotoIntakeExtract."""
    return {
        "type": "text",
        "mime_type": "application/json",
        "schema": PhotoIntakeExtract.model_json_schema(),
    }


def _parse_photo_extract_json(output_text: str) -> PhotoIntakeExtract:
    """Validate PhotoIntakeExtract JSON cleanly, tolerating optional markdown code fences."""
    cleaned = output_text.strip()
    try:
        return PhotoIntakeExtract.model_validate_json(cleaned)
    except Exception:
        pass
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        return PhotoIntakeExtract.model_validate_json(fence_match.group(1).strip())
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return PhotoIntakeExtract.model_validate_json(cleaned[start : end + 1])
    return PhotoIntakeExtract.model_validate_json(cleaned)


def extract_intake_turn(
    *,
    image_bytes: bytes | None = None,
    mime_type: str | None = None,
    prompt: str = "Extract visible ruler-backed part dimensions and list obscured mating features.",
    previous_interaction_id: str | None = None,
    enable_code_execution: bool = False,
    model: str | None = None,
    thinking_level: str | None = None,
    max_image_bytes: int = MAX_PHOTO_UPLOAD_BYTES,
) -> tuple[PhotoIntakeExtract, str | None]:
    """Execute one stateful photo or text follow-up turn via Gemini 4 Interactions API.

    Resends byte-identical `INTAKE_SYSTEM_INSTRUCTION` and `response_format` on
    every turn of a same-model `previous_interaction_id` chain to preserve
    implicit prefix caching. Supports optional Python `code_execution` for
    analog ruler tick-to-pixel homography math.
    """
    norm_mime: str | None = None
    if image_bytes is not None:
        norm_mime = validate_photo_bytes(
            image_bytes, mime_type or "", max_image_bytes=max_image_bytes
        )
    elif not prompt.strip():
        raise ValueError("extract_intake_turn requires either image_bytes or a non-empty prompt.")

    if offline_replay():
        raise RuntimeError(
            "OFFLINE_REPLAY=1 is set; supply a replay extract instead of calling live Gemini intake."
        )

    resolved_model = (model or "").strip() or extract_model()
    resolved_thinking = (thinking_level or "").strip().lower() or thinking_extract()

    effective_prompt = prompt.strip()
    if enable_code_execution:
        effective_prompt = f"{effective_prompt}{CODE_EXECUTION_RULER_HINT}"

    if image_bytes is not None and norm_mime is not None:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        input_payload: Any = [
            {"type": "text", "text": effective_prompt},
            {"type": "image", "mime_type": norm_mime, "data": b64},
        ]
    else:
        input_payload = effective_prompt

    try:
        # Unified google-genai SDK only (legacy google-cloud-aiplatform / google-generativeai unsupported).
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "Live photo intake requires the unified `google-genai` SDK "
            "(install via requirements.in + hash-locked requirements.txt)."
        ) from exc

    api_key = gemini_api_key()
    if not api_key:
        raise RuntimeError(
            "Live photo intake requires GEMINI_API_KEY (or use the built-in offline replay fixture)."
        )
    client = genai.Client(api_key=api_key)

    create_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "system_instruction": INTAKE_SYSTEM_INSTRUCTION,
        "input": input_payload,
        "store": True,
        "generation_config": {"thinking_level": resolved_thinking},
        "response_format": _photo_extract_response_format(),
        "timeout": REQUEST_TIMEOUT_S,
    }
    if previous_interaction_id and previous_interaction_id.strip():
        create_kwargs["previous_interaction_id"] = previous_interaction_id.strip()
    if enable_code_execution:
        create_kwargs["tools"] = [{"type": "code_execution"}]

    try:
        interaction = client.interactions.create(**create_kwargs)
    except Exception as exc:  # noqa: BLE001 - redact secrets before surfacing
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(exc, "code", None)
        if status == 429:
            raise RuntimeError("Gemini intake rate-limited (HTTP 429). Try again shortly.") from None
        if isinstance(exc, TimeoutError) or any("Timeout" in c.__name__ for c in type(exc).__mro__):
            raise RuntimeError(f"Gemini intake timed out after {int(REQUEST_TIMEOUT_S)}s.") from None
        detail = _redact_secrets(f"{type(exc).__name__}: {exc}")
        raise RuntimeError(f"Gemini intake failed ({detail}).") from None

    status = getattr(interaction, "status", None)
    if status not in (None, "completed"):
        raise RuntimeError(f"Gemini intake returned non-completed status={status!r}.")
    output_text = getattr(interaction, "output_text", None)
    if not isinstance(output_text, str) or not output_text.strip():
        raise RuntimeError("Gemini intake returned empty output.")

    parsed = _parse_photo_extract_json(output_text)
    raw_id = getattr(interaction, "id", None)
    interaction_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
    return parsed, interaction_id


def extract_from_photo_bytes(
    data: bytes,
    mime_type: str,
    *,
    prompt: str = "Extract visible ruler-backed part dimensions and list obscured mating features.",
    model: str | None = None,
    thinking_level: str | None = None,
    max_image_bytes: int = MAX_PHOTO_UPLOAD_BYTES,
) -> PhotoIntakeExtract:
    """Read an in-memory image via Gemini 4 Interactions API (`google-genai`).

    Enforces MIME allowlist, magic-byte signature, and byte-size cap strictly in
    memory before encoding. Never writes uploaded bytes to disk.
    """
    extract, _ = extract_intake_turn(
        image_bytes=data,
        mime_type=mime_type,
        prompt=prompt,
        model=model,
        thinking_level=thinking_level,
        max_image_bytes=max_image_bytes,
    )
    return extract


class IntakeSessionTurnResult(BaseModel):
    """Result of advancing a persisted multi-turn photo intake session."""

    session_id: str
    turn_count: int
    last_interaction_id: str | None = None
    extract: PhotoIntakeExtract
    gated: GatedIntakeResult
    merged_measurements: dict[str, float] = Field(default_factory=dict)
    merged_uncertainties_mm: dict[str, float] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_by_key: dict[str, str] = Field(default_factory=dict)
    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    route_decision: RouteDecision
    unsupported_request_id: str | None = None


def advance_intake_session(
    conn: sqlite3.Connection,
    policy: dict,
    *,
    session_id: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str | None = None,
    description: str = "",
    part_type: str | None = None,
    charging_required: bool | None = None,
    followup_answers: dict[str, float] | None = None,
    replay_extract: PhotoIntakeExtract | None = None,
    enable_code_execution: bool = False,
    model: str | None = None,
    thinking_level: str | None = None,
) -> IntakeSessionTurnResult:
    """Advance or create a stateful multi-turn intake session in SQLite.

    Chains `previous_interaction_id` on live Gemini photo turns, accumulates
    gated measurements and user follow-up answers with evidence provenance,
    routes the merged request, and persists updated session state.
    """
    if session_id is not None:
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id must be a non-empty string when provided.")
        prev = get_intake_session(conn, sid)
        if prev is None:
            raise ValueError(f"Intake session '{sid}' not found.")
    else:
        sid = f"ses_{uuid.uuid4().hex[:12]}"
        prev = None

    clean_answers: dict[str, float] = {}
    for raw_k, raw_v in (followup_answers or {}).items():
        key = str(raw_k).strip()
        val = float(raw_v)
        if not key or val <= 0:
            raise ValueError(
                f"Follow-up measurement '{raw_k}' must be a positive number in mm."
            )
        clean_answers[key] = val

    prev_turn_count = int(prev["turn_count"]) if prev is not None else 0
    prev_interaction_id = prev["last_interaction_id"] if prev is not None else None
    prev_model = prev["model"] if prev is not None else None
    prev_part_type = prev["part_type"] if prev is not None else None
    prev_description = prev["description"] if prev is not None else ""
    prev_charging = bool(prev["charging_required"]) if prev is not None else False

    merged_measurements: dict[str, float] = (
        dict(prev["accepted_measurements"]) if prev is not None else {}
    )
    merged_uncertainties: dict[str, float] = (
        dict(prev["accepted_uncertainties_mm"]) if prev is not None else {}
    )
    evidence_by_key: dict[str, str] = (
        dict(prev["evidence_by_key"]) if prev is not None else {}
    )

    resolved_model = (model or "").strip() or prev_model or extract_model()
    new_turn_count = prev_turn_count + 1

    if replay_extract is not None:
        extract = replay_extract
        interaction_id = prev_interaction_id
        photo_source = "PHOTO_REPLAY"
        photo_read_label = "replay_fixture"
    elif image_bytes is not None:
        effective_desc = description.strip() or prev_description.strip()
        turn_prompt = (
            "Extract visible ruler-backed part dimensions and list obscured mating features. "
            f"User description: {effective_desc or 'unspecified'}"
        )
        if prev is not None and merged_measurements:
            known_str = ", ".join(
                f"{k}={v}mm" for k, v in sorted(merged_measurements.items())
            )
            turn_prompt += f". Previously accepted measurements: {known_str}."
        extract, new_interaction_id = extract_intake_turn(
            image_bytes=image_bytes,
            mime_type=image_mime,
            prompt=turn_prompt,
            previous_interaction_id=prev_interaction_id,
            enable_code_execution=enable_code_execution,
            model=resolved_model,
            thinking_level=thinking_level,
        )
        interaction_id = new_interaction_id or prev_interaction_id
        photo_source = "PHOTO_INTAKE"
        photo_read_label = "gemini_photo_intake"
    else:
        extract = PhotoIntakeExtract(
            part_type=(
                part_type.strip()
                if part_type and part_type.strip()
                else prev_part_type
            ),
            description=description.strip() or prev_description,
            charging_required=(
                charging_required if charging_required is not None else prev_charging
            ),
        )
        interaction_id = prev_interaction_id
        photo_source = "USER_MEASUREMENT"
        photo_read_label = "session_followup"

    resolved_part_type = (
        (part_type.strip() if part_type and part_type.strip() else None)
        or (extract.part_type.strip() if extract.part_type and extract.part_type.strip() else None)
        or prev_part_type
    )
    resolved_description = (
        extract.description.strip() or description.strip() or prev_description
    )
    if charging_required is True:
        resolved_charging = True
    elif charging_required is False:
        resolved_charging = bool(extract.charging_required)
    else:
        resolved_charging = bool(extract.charging_required or prev_charging)

    extract = extract.model_copy(
        update={
            "part_type": resolved_part_type,
            "description": resolved_description,
            "charging_required": resolved_charging,
        }
    )

    gated = gate_intake_extract(extract, policy)

    discrepancies: list[dict[str, Any]] = []
    for key, val_mm in gated.accepted_measurements.items():
        u_mm = gated.accepted_uncertainties_mm.get(key)
        existing_eid = evidence_by_key.get(key)
        existing_source: str | None = None
        if existing_eid and key in merged_measurements:
            row = conn.execute(
                "SELECT source FROM evidence WHERE id = ?",
                (existing_eid,),
            ).fetchone()
            if row is not None:
                existing_source = str(row["source"])

        if existing_source == "USER_MEASUREMENT":
            if abs(val_mm - merged_measurements[key]) > 0.05:
                conflict_eid = uuid.uuid4().hex
                with conn:
                    seq_row = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) + 1 FROM evidence"
                    ).fetchone()
                    next_seq = int(seq_row[0])
                    conn.execute(
                        "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
                        "stated_uncertainty_mm, source, read_label, status, seq) "
                        "VALUES (?, ?, ?, ?, 'mm', ?, ?, ?, 'CONFLICTING', ?)",
                        (
                            conflict_eid,
                            key,
                            json.dumps(
                                {
                                    "template_hint": resolved_part_type or "unspecified",
                                    "session_id": sid,
                                    "turn": new_turn_count,
                                    "conflicts_with_evidence_id": existing_eid,
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            json.dumps(val_mm),
                            u_mm,
                            photo_source,
                            photo_read_label,
                            next_seq,
                        ),
                    )
                discrepancies.append(
                    {
                        "key": key,
                        "preserved_value_mm": merged_measurements[key],
                        "preserved_source": "USER_MEASUREMENT",
                        "preserved_evidence_id": existing_eid,
                        "incoming_value_mm": val_mm,
                        "incoming_source": photo_source,
                        "incoming_evidence_id": conflict_eid,
                        "resolution": "preserved_user_measurement",
                    }
                )
            continue

        eid = record_measurement_evidence(
            conn,
            predicate=key,
            dependencies={
                "template_hint": resolved_part_type or "unspecified",
                "session_id": sid,
                "turn": new_turn_count,
            },
            value_mm=val_mm,
            uncertainty_mm=u_mm,
            source=photo_source,
            read_label=photo_read_label,
        )
        merged_measurements[key] = val_mm
        if u_mm is not None:
            merged_uncertainties[key] = u_mm
        evidence_by_key[key] = eid

    for key, val_mm in clean_answers.items():
        u_mm = 0.2
        eid = record_measurement_evidence(
            conn,
            predicate=key,
            dependencies={
                "template_hint": resolved_part_type or "unspecified",
                "session_id": sid,
                "turn": new_turn_count,
            },
            value_mm=val_mm,
            uncertainty_mm=u_mm,
            source="USER_MEASUREMENT",
            read_label="session_followup",
        )
        merged_measurements[key] = val_mm
        merged_uncertainties[key] = u_mm
        evidence_by_key[key] = eid

    evidence_ids = list(dict.fromkeys(evidence_by_key.values()))

    merged_req = PartRequest(
        description=resolved_description,
        part_type=resolved_part_type,
        measurements=dict(merged_measurements),
        uncertainties_mm=dict(merged_uncertainties),
        charging_required=resolved_charging,
        evidence_ids=list(evidence_ids),
    )
    decision = route_request(merged_req, policy)

    unsupported_id: str | None = None
    if decision.should_log_unsupported:
        unsupported_id = log_unsupported_request(
            conn,
            part_type=merged_req.part_type,
            description=merged_req.description or "(no description)",
            measurements=merged_req.measurements,
            reason=decision.reason,
        )

    save_intake_session(
        conn,
        session_id=sid,
        last_interaction_id=interaction_id,
        model=resolved_model,
        turn_count=new_turn_count,
        part_type=resolved_part_type,
        description=resolved_description,
        charging_required=resolved_charging,
        accepted_measurements=merged_measurements,
        accepted_uncertainties_mm=merged_uncertainties,
        evidence_ids=evidence_ids,
        evidence_by_key=evidence_by_key,
        last_route=decision.model_dump(mode="json"),
    )

    return IntakeSessionTurnResult(
        session_id=sid,
        turn_count=new_turn_count,
        last_interaction_id=interaction_id,
        extract=extract,
        gated=gated,
        merged_measurements=merged_measurements,
        merged_uncertainties_mm=merged_uncertainties,
        evidence_ids=evidence_ids,
        evidence_by_key=evidence_by_key,
        discrepancies=discrepancies,
        route_decision=decision,
        unsupported_request_id=unsupported_id,
    )


def extract_from_photo(
    image_path: str | Path,
    *,
    prompt: str = "Extract visible ruler-backed part dimensions and list obscured mating features.",
    model: str | None = None,
    thinking_level: str | None = None,
    replay_path: str | Path | None = None,
    max_image_bytes: int = MAX_PHOTO_UPLOAD_BYTES,
) -> PhotoIntakeExtract:
    """Read a part photo via replay fixture or Gemini 4 Interactions API (`google-genai`).

    Honors `OFFLINE_REPLAY=1` when `replay_path` is provided. Live calls enforce
    a 5 MB image cap, lowercase `thinking_level`, and strict Pydantic validation
    on `interaction.output_text`.
    """
    if replay_path is not None and (offline_replay() or not gemini_api_key()):
        raw = json.loads(Path(replay_path).read_text(encoding="utf-8"))
        return PhotoIntakeExtract.model_validate(raw)

    if offline_replay():
        raise RuntimeError(
            "OFFLINE_REPLAY=1 is set, but no replay_path was provided for extract_from_photo()."
        )

    img = Path(image_path)
    data = img.read_bytes()
    mime = _mime_for_image(img)
    return extract_from_photo_bytes(
        data,
        mime,
        prompt=prompt,
        model=model,
        thinking_level=thinking_level,
        max_image_bytes=max_image_bytes,
    )
