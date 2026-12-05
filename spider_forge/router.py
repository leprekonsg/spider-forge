"""Deterministic 4-way request router. Pure functions: no I/O.

Distinguishes four separate outcomes so a template miss never blindly triggers
unsandboxed code generation:
  - OUT_OF_SCOPE: excluded safety/mechanical/organic categories -> refuse
  - UNSUPPORTED_GEOMETRY: rigid prismatic part without a template -> log to SQLite
  - MISSING_EVIDENCE: matched template lacks critical mating dimensions -> ask user
  - TEMPLATE_MATCH: matched template with all required measurements present
"""

from __future__ import annotations

import re

from spider_forge.schemas import FollowUpQuestion, PartRequest, RouteDecision

_TEMPLATE_ALIASES: dict[str, tuple[str, ...]] = {
    "cradle_shim": (
        "cradle_shim",
        "cradle shim",
        "cradle spacer",
        "adapter shim",
        "phone stand shim",
        "dock shim",
        "scanner cradle shim",
    ),
    "d_shaft_knob": (
        "d_shaft_knob",
        "d-shaft knob",
        "d shaft knob",
        "d-shaft replacement knob",
        "replacement knob",
        "rotary knob",
        "volume knob",
        "stove knob",
        "dial knob",
    ),
}


def _word_match(text: str, phrase: str) -> bool:
    escaped = re.escape(phrase.lower())
    return re.search(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", text) is not None


def detect_out_of_scope(request: PartRequest, policy: dict) -> str | None:
    haystack = f"{request.part_type or ''} {request.description}".lower().strip()
    if not haystack:
        return None
    keyword_map: dict[str, list[str]] = policy.get("out_of_scope_keywords", {})
    for category, keywords in keyword_map.items():
        if request.part_type and request.part_type.lower() == category.lower():
            return category
        for kw in keywords:
            if _word_match(haystack, kw):
                return category
    return None


def match_template(request: PartRequest, policy: dict) -> str | None:
    templates = policy.get("templates", {})
    if request.part_type:
        norm = request.part_type.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in templates:
            return norm
    haystack = f"{request.part_type or ''} {request.description}".lower()
    for tpl_name in templates:
        aliases = _TEMPLATE_ALIASES.get(tpl_name, (tpl_name,))
        for alias in aliases:
            if _word_match(haystack, alias):
                return tpl_name
    return None


def route_request(request: PartRequest, policy: dict) -> RouteDecision:
    """Classify a part request into one of four explicit routing outcomes."""
    oos_cat = detect_out_of_scope(request, policy)
    if oos_cat is not None:
        return RouteDecision(
            outcome="OUT_OF_SCOPE",
            out_of_scope_category=oos_cat,
            reason=(
                f"Category '{oos_cat}' is out of scope for Spider Forge v1 "
                "(restricted to rigid, prismatic, non-structural parts)."
            ),
            should_log_unsupported=False,
        )

    tpl_name = match_template(request, policy)
    if tpl_name is None:
        return RouteDecision(
            outcome="UNSUPPORTED_GEOMETRY",
            reason=(
                "No verified parametric template matches this part yet. "
                "Logged to unsupported_requests to prioritize future templates; "
                "Tier-2 code synthesis is disabled."
            ),
            should_log_unsupported=True,
        )

    tpl_cfg = policy["templates"][tpl_name]
    required: list[str] = list(tpl_cfg.get("required_measurements", []))
    if tpl_name == "cradle_shim" and request.charging_required:
        required.append("bottom_cable_cutout_width_mm")

    missing: list[str] = []
    for key in required:
        val = request.measurements.get(key)
        if val is None or val <= 0:
            missing.append(key)

    if missing:
        q_map: dict[str, str] = policy.get("measurement_questions", {})
        questions = [
            FollowUpQuestion(
                key=k,
                text=q_map.get(k, f"Provide a verified measurement in mm for '{k}'."),
            )
            for k in missing
        ]
        return RouteDecision(
            outcome="MISSING_EVIDENCE",
            template_name=tpl_name,
            template_version=tpl_cfg.get("version"),
            reason=(
                f"Matched template '{tpl_name}', but critical mating measurements "
                f"are missing: {', '.join(missing)}."
            ),
            missing_keys=missing,
            questions=questions,
            should_log_unsupported=False,
        )

    return RouteDecision(
        outcome="TEMPLATE_MATCH",
        template_name=tpl_name,
        template_version=tpl_cfg.get("version"),
        reason=f"Matched verified template '{tpl_name}' v{tpl_cfg.get('version')} with complete mating evidence.",
        should_log_unsupported=False,
    )
