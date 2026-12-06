"""Single-pass Gemini Decisions API visual pre-gate for Spider Forge photo intake.

Design discipline (mirrors Compatibility Passport's `classify_frame` in `spec-pass`):
  - Decisions API (`gemini-decision-1`) is `v1beta`-only and produces calibrated
    probabilities with 0 output tokens across 4 questions in a single request.
  - Runs BEFORE full multimodal extraction to flag missing scale references,
    unusable/blurred photos, safety-excluded out-of-scope parts, and candidate
    parametric template routing.
  - Never uses `"none_of_the_above"` as a choice key (always `"other"`).
  - Honors `OFFLINE_REPLAY=1` and `replay_result` for deterministic offline tests
    and redacts `AIza...` keys on any upstream exception.
"""

from __future__ import annotations

import base64
import math
from typing import Any, Literal

from pydantic import BaseModel, Field

from spider_forge.config import decide_model, gemini_api_key, offline_replay
from spider_forge.intake import (
    MAX_PHOTO_UPLOAD_BYTES,
    REQUEST_TIMEOUT_S,
    _redact_secrets,
    validate_photo_bytes,
)

PRE_GATE_RESOLUTION = "medium"
SAFETY_BLOCK_THRESHOLD = 0.75
IMAGE_UNUSABLE_WARN_THRESHOLD = 0.6
NO_SCALE_WARN_THRESHOLD = 0.25

CandidateTemplate = Literal["cradle_shim", "d_shaft_knob", "other"]

TEMPLATE_CHOICE_CRITERIA: dict[str, str] = {
    "cradle_shim": (
        "A phone, handheld scanner, or desk cradle/dock/slot that needs a rigid "
        "spacer shim to remove excess depth or wobble."
    ),
    "d_shaft_knob": (
        "An appliance, stove, dimmer, or potentiometer rotary knob or exposed "
        "D-shaped shaft that needs a replacement blind D-bore knob."
    ),
    "other": (
        "Any other hardware part, unsupported geometry, out-of-scope item, or "
        "unclear view that does not clearly match cradle_shim or d_shaft_knob."
    ),
}

SAFETY_EXCLUDED_CRITERIA: dict[str, str] = {
    "true_description": (
        "The shown part or user description involves a safety-excluded or "
        "out-of-scope category: gears/cogs/pinions, load-bearing hooks, "
        "structural mounts or brackets (suspension, bike frame, ladder, drone "
        "arm, wall anchor), food-contact items (cup, mug, utensil, straw, "
        "cookie cutter), pressure vessels or pressurized pipe/valve fittings, "
        "curved ergonomic or organic shells (mouse shell, hand grip), or "
        "medical/safety-critical hardware (helmet, seatbelt, child seat, brake)."
    ),
    "false_description": (
        "The shown part is a simple, non-structural, non-food-contact rigid "
        "mechanical accessory such as a desk cradle spacer shim, D-shaft "
        "rotary knob, or low-load non-safety-critical adapter."
    ),
}

PRE_GATE_QUESTIONS: dict[str, dict[str, Any]] = {
    "has_scale_reference": {
        "type": "noul",
        "instructions": (
            "Does the image clearly show a physical scale reference (ruler, "
            "caliper, tape measure, cutting-mat grid, or explicit printed "
            "millimeter/inch dimension callout) usable for reading dimensions?"
        ),
    },
    "image_unusable": {
        "type": "noul",
        "instructions": (
            "Is the image too blurry, too dark, heavily occluded, low-resolution, "
            "or cropped to reliably inspect the target hardware part?"
        ),
    },
    "is_safety_excluded": {
        "type": "noul",
        "instructions": (
            "Does the shown part or accompanying description belong to a "
            "safety-excluded or out-of-scope fabrication category?"
        ),
        "criteria": SAFETY_EXCLUDED_CRITERIA,
    },
    "candidate_template": {
        "type": "choice",
        "instructions": (
            "Which supported Spider Forge parametric template best matches the "
            "part shown in the image (and optional description)?"
        ),
        "criteria": TEMPLATE_CHOICE_CRITERIA,
    },
}


class PhotoPreGateResult(BaseModel):
    """Calibrated visual pre-gate output from Gemini Decisions API or replay."""

    has_scale_p: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    image_unusable_p: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    safety_excluded_p: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    candidate_template: CandidateTemplate
    template_confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    should_block_out_of_scope: bool
    warnings: list[str] = Field(default_factory=list)
    model: str


def _finite_prob(value: Any, name: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or not (0.0 <= float(value) <= 1.0)
    ):
        raise RuntimeError(f"Gemini Decisions pre-gate returned invalid {name}: {value!r}.")
    return float(value)


def _answer_attr(answer: Any, field: str) -> Any:
    if isinstance(answer, dict):
        return answer.get(field)
    return getattr(answer, field, None)


def _build_warnings(*, has_scale_p: float, image_unusable_p: float) -> list[str]:
    warnings: list[str] = []
    if image_unusable_p >= IMAGE_UNUSABLE_WARN_THRESHOLD:
        warnings.append(
            f"Photo appears blurry, dark, or occluded (image_unusable_p={image_unusable_p:.2f}); "
            "retake a sharp, well-lit photo showing the mating interface."
        )
    if has_scale_p < NO_SCALE_WARN_THRESHOLD:
        warnings.append(
            f"No clear physical scale reference (ruler or caliper) detected "
            f"(has_scale_p={has_scale_p:.2f}); place a metric ruler or caliper beside "
            "the part or enter manual measurements."
        )
    return warnings


def _parse_decision_answers(answers: Any, *, resolved_model: str) -> PhotoPreGateResult:
    try:
        scale_ans = answers["has_scale_reference"]
        unusable_ans = answers["image_unusable"]
        safety_ans = answers["is_safety_excluded"]
        template_ans = answers["candidate_template"]
    except (KeyError, TypeError):
        raise RuntimeError(
            "Gemini Decisions pre-gate response is missing required answers."
        ) from None

    has_scale_p = _finite_prob(_answer_attr(scale_ans, "noul"), "has_scale_reference.noul")
    image_unusable_p = _finite_prob(_answer_attr(unusable_ans, "noul"), "image_unusable.noul")
    safety_excluded_p = _finite_prob(
        _answer_attr(safety_ans, "noul"), "is_safety_excluded.noul"
    )
    candidate_template = _answer_attr(template_ans, "choice")
    if candidate_template not in TEMPLATE_CHOICE_CRITERIA:
        raise RuntimeError(
            f"Gemini Decisions pre-gate returned invalid candidate_template: {candidate_template!r}."
        )
    template_confidence = _finite_prob(
        _answer_attr(template_ans, "confidence"), "candidate_template.confidence"
    )

    return PhotoPreGateResult(
        has_scale_p=has_scale_p,
        image_unusable_p=image_unusable_p,
        safety_excluded_p=safety_excluded_p,
        candidate_template=candidate_template,
        template_confidence=template_confidence,
        should_block_out_of_scope=safety_excluded_p >= SAFETY_BLOCK_THRESHOLD,
        warnings=_build_warnings(
            has_scale_p=has_scale_p,
            image_unusable_p=image_unusable_p,
        ),
        model=resolved_model,
    )


def _validate_replay_result(
    replay_result: dict[str, Any] | PhotoPreGateResult,
    *,
    resolved_model: str,
) -> PhotoPreGateResult:
    if isinstance(replay_result, PhotoPreGateResult):
        return PhotoPreGateResult.model_validate(replay_result.model_dump())
    if not isinstance(replay_result, dict):
        raise TypeError("replay_result must be a dict or PhotoPreGateResult.")
    payload = dict(replay_result)
    payload.setdefault("model", resolved_model)
    if "should_block_out_of_scope" not in payload and isinstance(
        payload.get("safety_excluded_p"), (int, float)
    ) and not isinstance(payload.get("safety_excluded_p"), bool):
        payload["should_block_out_of_scope"] = (
            float(payload["safety_excluded_p"]) >= SAFETY_BLOCK_THRESHOLD
        )
    if "warnings" not in payload:
        has_scale = payload.get("has_scale_p")
        unusable = payload.get("image_unusable_p")
        if (
            isinstance(has_scale, (int, float))
            and not isinstance(has_scale, bool)
            and isinstance(unusable, (int, float))
            and not isinstance(unusable, bool)
        ):
            payload["warnings"] = _build_warnings(
                has_scale_p=float(has_scale),
                image_unusable_p=float(unusable),
            )
    return PhotoPreGateResult.model_validate(payload)


def run_photo_pre_gate(
    image_bytes: bytes,
    mime_type: str,
    *,
    description: str = "",
    model: str | None = None,
    replay_result: dict[str, Any] | PhotoPreGateResult | None = None,
) -> PhotoPreGateResult:
    """Run the 4-question Gemini Decisions API pre-gate on an in-memory photo.

    Validates bytes strictly in memory first, honors `replay_result` and
    `OFFLINE_REPLAY=1`, pins the Decisions client to `v1beta`, and redacts
    any `AIza...` tokens from error messages.
    """
    norm_mime = validate_photo_bytes(
        image_bytes, mime_type, max_image_bytes=MAX_PHOTO_UPLOAD_BYTES
    )
    resolved_model = (model or "").strip() or decide_model()

    if replay_result is not None:
        return _validate_replay_result(replay_result, resolved_model=resolved_model)

    if offline_replay():
        raise RuntimeError(
            "OFFLINE_REPLAY=1 is set; supply replay_result instead of calling live Gemini Decisions pre-gate."
        )

    api_key = gemini_api_key()
    if not api_key:
        raise RuntimeError(
            "Live photo pre-gate requires GEMINI_API_KEY (or supply replay_result)."
        )

    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "Live photo pre-gate requires the unified `google-genai` SDK "
            "(install via requirements.in + hash-locked requirements.txt)."
        ) from exc

    b64 = base64.b64encode(image_bytes).decode("ascii")
    intro = "Evaluate this user-submitted hardware photo for Spider Forge pre-gating.\n"
    if description.strip():
        intro += f"User description: {description.strip()}\n"

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    try:
        result = client.decisions.create(
            model=resolved_model,
            input=[
                {"type": "text", "text": intro},
                {
                    "type": "image",
                    "data": b64,
                    "mime_type": norm_mime,
                    "resolution": PRE_GATE_RESOLUTION,
                },
            ],
            questions=PRE_GATE_QUESTIONS,
            timeout=REQUEST_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 - redact secrets before surfacing
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(exc, "code", None)
        if status == 429:
            raise RuntimeError(
                "Gemini Decisions pre-gate rate-limited (HTTP 429). Try again shortly."
            ) from None
        if isinstance(exc, TimeoutError) or any(
            "Timeout" in cls.__name__ for cls in type(exc).__mro__
        ):
            raise RuntimeError(
                f"Gemini Decisions pre-gate timed out after {int(REQUEST_TIMEOUT_S)}s."
            ) from None
        detail = _redact_secrets(f"{type(exc).__name__}: {exc}")
        raise RuntimeError(f"Gemini Decisions pre-gate failed ({detail}).") from None

    return _parse_decision_answers(
        getattr(result, "answers", None),
        resolved_model=resolved_model,
    )
