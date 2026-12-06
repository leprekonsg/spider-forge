"""Grounded manufacturer specification lookup with deterministic quote/URL gating.

Design discipline:
  - Gemini Interactions API (`client.interactions.create`) with built-in
    `google_search` + `url_context` tools searches manufacturer datasheets and
    product pages and returns candidate dimensions with verbatim quotes and URLs.
  - Deterministic Python (`gate_spec_candidates`) is the sole authority for
    accepting a spec: every accepted dimension MUST have a non-empty key, a
    verbatim quote that literally contains the numeric `value_as_written` token,
    an `http://` or `https://` source URL, and a unit that normalizes to a
    positive millimeter value `<= 2000`.
  - Accepted specs are recorded in the shared SQLite `evidence` table with
    `source="MANUFACTURER_SPEC"` and full `verbatim_quote` + `source_url`
    provenance in both `dependencies_json` and `source_phrase`.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

from spider_forge.config import (
    extract_model,
    gemini_api_key,
    offline_replay,
    thinking_extract,
)
from spider_forge.intake import (
    REQUEST_TIMEOUT_S,
    _normalize_to_mm,
    _redact_secrets,
)

MAX_SPEC_DIMENSION_MM = 2000.0
DEFAULT_SPEC_UNCERTAINTY_MM = 0.3
CONFLICT_SPREAD_MM = 0.5

_NUMBER_TOKEN_RE = re.compile(r"(?<![0-9.])(?:\d+(?:\.\d+)?|\.\d+)(?![0-9.])")
_UNIT_CORE = (
    r'(?:(?P<sym>"|″)|'
    r"(?P<word>millimetres|millimeters|millimetre|millimeter|"
    r"centimetres|centimeters|centimetre|centimeter|"
    r"inches|inch|metres|meters|metre|meter|feet|foot|mil|mm|cm|in|ft|um|µm|m)(?![A-Za-z]))"
)
_ADJACENT_UNIT_RE = re.compile(r"^(?:\s*|-)" + _UNIT_CORE, re.IGNORECASE)
_COMPOUND_SUFFIX_UNIT_RE = re.compile(
    r"^(?:"
    r"(?:\s*(?:±|\+/-)\s*(?:\d+(?:\.\d+)?|\.\d+))"
    r"|(?:\s*\+\s*(?:\d+(?:\.\d+)?|\.\d+)\s*/\s*-\s*(?:\d+(?:\.\d+)?|\.\d+))"
    r"|(?:\s*[x×*]\s*(?:\d+(?:\.\d+)?|\.\d+))+"
    r")(?:\s*|-)" + _UNIT_CORE,
    re.IGNORECASE,
)
_HEADER_UNIT_RE = re.compile(
    r"[\(\[]\s*" + _UNIT_CORE + r"\s*[\)\]]\s*[:=]?[^0-9]*$",
    re.IGNORECASE,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

SPEC_LOOKUP_SYSTEM_INSTRUCTION = (
    "You are a strict manufacturer specification reader for Spider Forge. "
    "Use Google Search and URL Context to locate official manufacturer "
    "datasheets or product specification pages for the requested hardware. "
    "Report ONLY dimensions that appear explicitly on a retrieved page.\n"
    "Rules:\n"
    "  - Copy `value_as_written` and `unit_as_written` literally as printed "
    "(do NOT silently convert inches/cm to mm).\n"
    "  - Copy an exact `verbatim_quote` from the page that literally contains "
    "the numeric `value_as_written`.\n"
    "  - Provide the exact `source_url` (starting with https:// or http://) "
    "and `source_title` for every dimension.\n"
    "  - If a dimension is not published on an authoritative page, omit it "
    "rather than guessing."
)


class RawSpecCandidate(BaseModel):
    """Unverified candidate dimension returned by Gemini before Python gating."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(
        description=(
            "Canonical Spider Forge measurement key (e.g., device_thickness_mm, "
            "usable_opening_mm, slot_width_mm, shaft_diameter_mm, shaft_flat_thickness_mm)."
        )
    )
    value_as_written: float | None = Field(
        default=None,
        description="Literal numeric value as written in the manufacturer source.",
    )
    unit_as_written: str = Field(
        default="mm",
        description="Exact unit written in the source (mm, cm, or in).",
    )
    uncertainty_mm: float | None = Field(default=None, ge=0)
    verbatim_quote: str = Field(
        default="",
        description="Exact quote copied from the source containing `value_as_written`.",
    )
    source_url: str = Field(
        default="",
        description="Direct https:// or http:// URL of the datasheet or product page.",
    )
    source_title: str = Field(
        default="",
        description="Page or datasheet title.",
    )


class RawSpecLookupPayload(BaseModel):
    """Structured JSON schema requested from Gemini Interactions API."""

    model_config = ConfigDict(extra="forbid")

    dimensions: list[RawSpecCandidate] = Field(default_factory=list)
    notes: str = Field(default="")


class VerifiedSpecDimension(BaseModel):
    """One deterministically gated manufacturer dimension with full provenance."""

    key: str
    value_mm: float
    value_as_written: float
    unit_as_written: str = "mm"
    uncertainty_mm: float = DEFAULT_SPEC_UNCERTAINTY_MM
    verbatim_quote: str
    source_url: str
    source_title: str = ""


class SpecLookupResult(BaseModel):
    """Result of a grounded manufacturer specification lookup."""

    hardware_query: str
    interaction_id: str | None = None
    model: str
    accepted_specs: list[VerifiedSpecDimension] = Field(default_factory=list)
    rejected_specs: list[dict[str, Any]] = Field(default_factory=list)
    notes: str = ""


def _is_valid_http_url(url: str) -> bool:
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    lower = cleaned.lower()
    if not (lower.startswith("https://") or lower.startswith("http://")):
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _normalize_url(url: str) -> str:
    """Normalize an HTTP(S) URL to lowercase scheme+host+path without trailing slash or fragment."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}{path}"


def _canonical_unit(unit: str) -> str | None:
    """Map supported length unit aliases to canonical 'mm', 'cm', or 'in'."""
    u = unit.strip().lower()
    if u in ("mm", "millimeter", "millimeters", "millimetre", "millimetres"):
        return "mm"
    if u in ("cm", "centimeter", "centimeters", "centimetre", "centimetres"):
        return "cm"
    if u in ("in", "in.", "inch", "inches", '"', "″"):
        return "in"
    return None


def _quote_contains_value(quote: str, value: float) -> bool:
    """Return True iff `quote` literally contains a numeric token equal to `value`."""
    try:
        target = Decimal(str(value))
    except InvalidOperation:
        return False
    for match in _NUMBER_TOKEN_RE.finditer(quote):
        token = match.group(0)
        try:
            if Decimal(token) == target:
                return True
        except InvalidOperation:
            continue
    return False


def _check_quote_value_and_unit(
    quote: str, value: float, expected_unit: str
) -> str | None:
    """Verify `quote` contains `value` adjacent to a unit matching `expected_unit`.

    Returns `None` when verified, otherwise a deterministic rejection reason:
      - `value_not_in_verbatim_quote`
      - `unit_mismatch_in_verbatim_quote`
      - `missing_unit_in_verbatim_quote`
    """
    expected_canon = _canonical_unit(expected_unit)
    try:
        target = Decimal(str(value))
    except InvalidOperation:
        return "value_not_in_verbatim_quote"

    saw_value = False
    saw_mismatched_unit = False
    for match in _NUMBER_TOKEN_RE.finditer(quote):
        token = match.group(0)
        try:
            if Decimal(token) != target:
                continue
        except InvalidOperation:
            continue
        saw_value = True
        trailing = quote[match.end() :]
        unit_match = _ADJACENT_UNIT_RE.match(trailing)
        if unit_match is None:
            unit_match = _COMPOUND_SUFFIX_UNIT_RE.match(trailing)
        if unit_match is None:
            unit_match = _HEADER_UNIT_RE.search(quote[: match.start()])
        if unit_match is None:
            continue
        unit_token = unit_match.group("sym") or unit_match.group("word") or ""
        found_canon = _canonical_unit(unit_token)
        if found_canon is not None and found_canon == expected_canon:
            return None
        saw_mismatched_unit = True

    if not saw_value:
        return "value_not_in_verbatim_quote"
    if saw_mismatched_unit:
        return "unit_mismatch_in_verbatim_quote"
    return "missing_unit_in_verbatim_quote"


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    val = getattr(obj, name, None)
    if val is not None:
        return val
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, dict) and name in extra:
        return extra[name]
    return default


def _coerce_retrieved_sources(raw_sources: Any) -> list[dict[str, str]]:
    """Normalize a list of retrieved source entries into `[{'url': ..., 'text': ...}]`."""
    if not isinstance(raw_sources, (list, tuple)):
        return []
    out: list[dict[str, str]] = []
    for entry in raw_sources:
        if isinstance(entry, str):
            url = entry.strip()
            text = ""
        else:
            url = str(_field(entry, "url") or "").strip()
            text = str(_field(entry, "text") or "").strip()
        if _is_valid_http_url(url):
            out.append({"url": url, "text": text})
    return out


def _extract_retrieved_sources(interaction: Any) -> list[dict[str, str]]:
    """Extract retrieved URLs and snippets defensively from `interaction.steps`."""
    sources: list[dict[str, str]] = []
    steps = _field(interaction, "steps")
    if not isinstance(steps, (list, tuple)):
        return sources

    for step in steps:
        step_type = str(_field(step, "type") or "").strip().lower()
        if step_type in ("google_search_result", "url_context_result"):
            if _field(step, "is_error"):
                continue
            results = _field(step, "result")
            if results is None:
                results = _field(step, "results")
            if results is None:
                continue
            items = results if isinstance(results, (list, tuple)) else [results]
            for item in items:
                if step_type == "url_context_result":
                    item_status = _field(item, "status")
                    if item_status is not None and str(item_status).strip().lower() not in (
                        "success",
                        "ok",
                        "url_retrieval_status_success",
                    ):
                        continue
                url = (
                    _field(item, "url")
                    or _field(item, "retrieved_url")
                    or _field(item, "uri")
                    or _field(item, "link")
                )
                if not isinstance(url, str) or not _is_valid_http_url(url):
                    continue
                text_parts: list[str] = []
                for attr in ("text", "content", "snippet", "rendered_content", "description"):
                    val = _field(item, attr)
                    if isinstance(val, str) and val.strip():
                        text_parts.append(val.strip())
                sources.append({"url": url.strip(), "text": "\n".join(text_parts)})
        elif step_type == "model_output":
            content = _field(step, "content")
            if not isinstance(content, (list, tuple)):
                continue
            for block in content:
                annotations = _field(block, "annotations")
                if not isinstance(annotations, (list, tuple)):
                    continue
                for ann in annotations:
                    if str(_field(ann, "type") or "").strip().lower() == "url_citation":
                        url = _field(ann, "url")
                        if isinstance(url, str) and _is_valid_http_url(url):
                            sources.append({"url": url.strip(), "text": ""})
    return sources


def _rejection_record(raw: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "key": str(raw.get("key") or "").strip(),
        "value_as_written": raw.get("value_as_written"),
        "unit_as_written": str(raw.get("unit_as_written") or "mm"),
        "verbatim_quote": str(raw.get("verbatim_quote") or ""),
        "source_url": str(raw.get("source_url") or ""),
        "reason": reason,
    }


def gate_spec_candidates(
    candidates: Sequence[dict[str, Any] | RawSpecCandidate],
    *,
    default_uncertainty_mm: float = DEFAULT_SPEC_UNCERTAINTY_MM,
    max_mm: float = MAX_SPEC_DIMENSION_MM,
    retrieved_sources: list[dict[str, str]] | None = None,
) -> tuple[list[VerifiedSpecDimension], list[dict[str, Any]]]:
    """Deterministically validate candidate manufacturer dimensions.

    Accepts a dimension ONLY when:
      - `key` is non-empty
      - `value_as_written` is a finite positive number
      - `unit_as_written` normalizes to a positive millimeter value `<= max_mm`
      - `source_url` starts with `https://` or `http://` with a valid host
      - `verbatim_quote` is non-empty, literally contains the numeric
        `value_as_written` token, AND has an adjacent unit token agreeing with
        `unit_as_written`
      - when `retrieved_sources` is provided, `source_url` matches a retrieved
        source URL and (when retrieved text is non-empty) the value or quote
        appears in that retrieved source text
      - multiple candidates for the same key do not conflict (`> 0.5 mm` spread)
    """
    source_texts_by_url: dict[str, list[str]] | None = None
    if retrieved_sources is not None:
        source_texts_by_url = {}
        for src in _coerce_retrieved_sources(retrieved_sources):
            norm_src_url = _normalize_url(src["url"])
            source_texts_by_url.setdefault(norm_src_url, []).append(src.get("text", ""))

    per_key_valid: dict[str, list[VerifiedSpecDimension]] = {}
    rejected: list[dict[str, Any]] = []

    for item in candidates:
        if isinstance(item, RawSpecCandidate):
            raw: dict[str, Any] = item.model_dump()
        elif isinstance(item, dict):
            raw = item
        else:
            rejected.append({"key": "", "reason": "invalid_candidate_type"})
            continue

        key = str(raw.get("key") or "").strip()
        if not key:
            rejected.append(_rejection_record(raw, "empty_key"))
            continue

        val = raw.get("value_as_written")
        if (
            not isinstance(val, (int, float))
            or isinstance(val, bool)
            or not math.isfinite(val)
            or float(val) <= 0
        ):
            rejected.append(_rejection_record(raw, "missing_or_non_positive"))
            continue
        val_float = float(val)

        unit = str(raw.get("unit_as_written") or "mm").strip()
        value_mm = _normalize_to_mm(val_float, unit)
        if value_mm is None:
            rejected.append(_rejection_record(raw, f"unsupported_unit:{unit}"))
            continue
        if value_mm <= 0 or value_mm > max_mm:
            rejected.append(_rejection_record(raw, "out_of_bounds_mm"))
            continue

        source_url = str(raw.get("source_url") or "").strip()
        if not _is_valid_http_url(source_url):
            rejected.append(_rejection_record(raw, "invalid_source_url"))
            continue

        verbatim_quote = str(raw.get("verbatim_quote") or "").strip()
        if not verbatim_quote:
            rejected.append(_rejection_record(raw, "missing_verbatim_quote"))
            continue
        quote_err = _check_quote_value_and_unit(verbatim_quote, val_float, unit)
        if quote_err is not None:
            rejected.append(_rejection_record(raw, quote_err))
            continue

        if source_texts_by_url is not None:
            norm_url = _normalize_url(source_url)
            if norm_url not in source_texts_by_url:
                rejected.append(_rejection_record(raw, "unverified_source_url"))
                continue
            non_empty_texts = [t for t in source_texts_by_url[norm_url] if t.strip()]
            if non_empty_texts:
                norm_quote = " ".join(verbatim_quote.lower().split())
                grounded = any(
                    norm_quote in " ".join(src_text.lower().split())
                    or (
                        _quote_contains_value(src_text, val_float)
                        and _check_quote_value_and_unit(src_text, val_float, unit)
                        != "unit_mismatch_in_verbatim_quote"
                    )
                    for src_text in non_empty_texts
                )
                if not grounded:
                    rejected.append(_rejection_record(raw, "quote_not_in_retrieved_source"))
                    continue

        raw_u = raw.get("uncertainty_mm")
        if (
            isinstance(raw_u, (int, float))
            and not isinstance(raw_u, bool)
            and math.isfinite(raw_u)
            and float(raw_u) > 0
        ):
            u_mm = float(raw_u)
        else:
            u_mm = default_uncertainty_mm

        verified = VerifiedSpecDimension(
            key=key,
            value_mm=value_mm,
            value_as_written=val_float,
            unit_as_written=unit,
            uncertainty_mm=u_mm,
            verbatim_quote=verbatim_quote,
            source_url=source_url,
            source_title=str(raw.get("source_title") or "").strip(),
        )
        per_key_valid.setdefault(key, []).append(verified)

    accepted: list[VerifiedSpecDimension] = []
    for key, dims in per_key_valid.items():
        distinct = sorted({d.value_mm for d in dims})
        if len(distinct) > 1 and (distinct[-1] - distinct[0]) > CONFLICT_SPREAD_MM:
            for d in dims:
                rejected.append(
                    {
                        "key": key,
                        "value_as_written": d.value_as_written,
                        "unit_as_written": d.unit_as_written,
                        "verbatim_quote": d.verbatim_quote,
                        "source_url": d.source_url,
                        "reason": "conflicting_specs",
                    }
                )
            continue
        accepted.append(dims[0])

    return accepted, rejected


def _parse_spec_payload(output_text: str) -> dict[str, Any]:
    text = output_text.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    fence_match = _FENCED_JSON_RE.search(text)
    if fence_match:
        try:
            parsed = json.loads(fence_match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    raise RuntimeError("Gemini manufacturer spec lookup returned non-JSON output.")


def lookup_manufacturer_specs(
    hardware_query: str,
    *,
    part_type: str | None = None,
    model: str | None = None,
    replay_payload: dict[str, Any] | None = None,
) -> SpecLookupResult:
    """Look up manufacturer dimensions via Gemini Interactions + Google Search/URL Context.

    Supports `replay_payload` for 100% offline unit tests and honors
    `OFFLINE_REPLAY=1`. All returned dimensions pass through the deterministic
    `gate_spec_candidates` verifier before acceptance.
    """
    query = hardware_query.strip()
    if not query:
        raise ValueError("hardware_query must be non-empty.")

    resolved_model = (model or "").strip() or extract_model()

    if replay_payload is not None:
        if not isinstance(replay_payload, dict):
            raise TypeError("replay_payload must be a dict.")
        raw_candidates = replay_payload.get("dimensions")
        if raw_candidates is None:
            raw_candidates = replay_payload.get("candidates") or []
        retrieved_sources = _coerce_retrieved_sources(
            replay_payload.get("retrieved_sources")
        )
        accepted, rejected = gate_spec_candidates(
            raw_candidates, retrieved_sources=retrieved_sources
        )
        return SpecLookupResult(
            hardware_query=query,
            interaction_id=replay_payload.get("interaction_id"),
            model=resolved_model,
            accepted_specs=accepted,
            rejected_specs=rejected,
            notes=str(replay_payload.get("notes") or ""),
        )

    if offline_replay():
        raise RuntimeError(
            "OFFLINE_REPLAY=1 is set; supply replay_payload instead of calling live manufacturer spec lookup."
        )

    api_key = gemini_api_key()
    if not api_key:
        raise RuntimeError(
            "Live manufacturer spec lookup requires GEMINI_API_KEY (or supply replay_payload)."
        )

    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "Live manufacturer spec lookup requires the unified `google-genai` SDK "
            "(install via requirements.in + hash-locked requirements.txt)."
        ) from exc

    prompt_lines = [
        f"Hardware query: {query}",
    ]
    if part_type and part_type.strip():
        prompt_lines.append(f"Target Spider Forge template: {part_type.strip()}")
    prompt_lines.append(
        "Find official manufacturer specifications for mating dimensions and return JSON "
        "matching the schema with literal value_as_written, unit_as_written, verbatim_quote, "
        "source_url, and source_title."
    )
    prompt = "\n".join(prompt_lines)

    client = genai.Client(api_key=api_key)
    try:
        interaction = client.interactions.create(
            model=resolved_model,
            system_instruction=SPEC_LOOKUP_SYSTEM_INSTRUCTION,
            input=prompt,
            store=True,
            generation_config={"thinking_level": thinking_extract()},
            tools=[{"type": "google_search"}, {"type": "url_context"}],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": RawSpecLookupPayload.model_json_schema(),
            },
            timeout=REQUEST_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 - redact secrets before surfacing
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(exc, "code", None)
        if status == 429:
            raise RuntimeError(
                "Gemini manufacturer spec lookup rate-limited (HTTP 429). Try again shortly."
            ) from None
        if isinstance(exc, TimeoutError) or any(
            "Timeout" in cls.__name__ for cls in type(exc).__mro__
        ):
            raise RuntimeError(
                f"Gemini manufacturer spec lookup timed out after {int(REQUEST_TIMEOUT_S)}s."
            ) from None
        detail = _redact_secrets(f"{type(exc).__name__}: {exc}")
        raise RuntimeError(f"Gemini manufacturer spec lookup failed ({detail}).") from None

    status = getattr(interaction, "status", None)
    if status not in (None, "completed"):
        raise RuntimeError(
            f"Gemini manufacturer spec lookup returned non-completed status={status!r}."
        )
    output_text = getattr(interaction, "output_text", None)
    if not isinstance(output_text, str) or not output_text.strip():
        raise RuntimeError("Gemini manufacturer spec lookup returned empty output.")

    payload = _parse_spec_payload(output_text)
    raw_candidates = payload.get("dimensions")
    if raw_candidates is None:
        raw_candidates = payload.get("candidates") or []
    if not isinstance(raw_candidates, list):
        raise RuntimeError("Gemini manufacturer spec lookup returned invalid dimensions list.")

    retrieved_sources = _extract_retrieved_sources(interaction)
    accepted, rejected = gate_spec_candidates(
        raw_candidates, retrieved_sources=retrieved_sources
    )
    return SpecLookupResult(
        hardware_query=query,
        interaction_id=getattr(interaction, "id", None),
        model=resolved_model,
        accepted_specs=accepted,
        rejected_specs=rejected,
        notes=str(payload.get("notes") or ""),
    )


def record_manufacturer_specs(
    conn: sqlite3.Connection,
    lookup: SpecLookupResult,
    *,
    template_hint: str = "unspecified",
) -> dict[str, str]:
    """Persist gated manufacturer specs into SQLite `evidence` with full provenance.

    Inserts one `VALID` evidence row per accepted spec with
    `source="MANUFACTURER_SPEC"`, storing `verbatim_quote` and `source_url` in
    `dependencies_json` (and `verbatim_quote` in `source_phrase`), and returns
    `{key: evidence_id}`.
    """
    evidence_ids: dict[str, str] = {}
    if not lookup.accepted_specs:
        return evidence_ids

    with conn:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM evidence").fetchone()
        next_seq = int(row[0]) + 1
        for spec in lookup.accepted_specs:
            eid = uuid.uuid4().hex
            deps: dict[str, Any] = {
                "hardware_query": lookup.hardware_query,
                "template_hint": template_hint,
                "source_url": spec.source_url,
                "source_title": spec.source_title,
                "verbatim_quote": spec.verbatim_quote,
                "value_as_written": spec.value_as_written,
                "unit_as_written": spec.unit_as_written,
                "model": lookup.model,
            }
            if lookup.interaction_id:
                deps["interaction_id"] = lookup.interaction_id

            conn.execute(
                "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
                "stated_uncertainty_mm, source, source_phrase, read_label, status, seq) "
                "VALUES (?, ?, ?, ?, 'mm', ?, 'MANUFACTURER_SPEC', ?, 'spec_lookup', 'VALID', ?)",
                (
                    eid,
                    spec.key,
                    json.dumps(deps, sort_keys=True, separators=(",", ":")),
                    json.dumps(spec.value_mm),
                    spec.uncertainty_mm,
                    spec.verbatim_quote,
                    next_seq,
                ),
            )
            evidence_ids[spec.key] = eid
            next_seq += 1

    return evidence_ids
