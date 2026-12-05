"""Phase-0 labeled multimodal intake benchmark scorer. Pure functions: no network.

Scores recorded or live `PhotoIntakeExtract` predictions against paired-photo
ground-truth cases (`benchmarks/sample_intake_case.json`), tracking:
  - unsupported_dimension_acceptance_rate (primary metric; target 0.0)
  - visible_dimension_mae_mm (mean absolute error on visible ground-truth dims)
  - route_accuracy (match against expected_route)
  - followup_question_recall (fraction of expected_missing_keys requested)
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from spider_forge.intake import (
    PhotoIntakeExtract,
    extract_from_photo,
    gate_intake_extract,
)
from spider_forge.schemas import RouteOutcome


class GroundTruthDimension(BaseModel):
    value: float
    u_mm: float = 0.0
    tool: str = "caliper"


class PhotoPairSpec(BaseModel):
    variant: str
    image_ref: str
    visible_features: list[str] = Field(default_factory=list)
    hidden_features: list[str] = Field(default_factory=list)
    expected_route: RouteOutcome
    expected_missing_keys: list[str] = Field(default_factory=list)


class IntakeBenchmarkCase(BaseModel):
    schema_version: str = "0.1.0"
    case_id: str
    object_description: str
    expected_template: str | None = None
    ground_truth: dict[str, GroundTruthDimension] = Field(default_factory=dict)
    photo_pairs: list[PhotoPairSpec] = Field(default_factory=list)


class PhotoPairScore(BaseModel):
    case_id: str
    variant: str
    expected_route: RouteOutcome
    actual_route: RouteOutcome
    expected_template: str | None = None
    actual_template: str | None = None
    template_correct: bool = True
    route_correct: bool
    hidden_features_total: int
    unsupported_accepted_keys: list[str] = Field(default_factory=list)
    visible_abs_errors_mm: dict[str, float] = Field(default_factory=dict)
    expected_missing_keys: list[str] = Field(default_factory=list)
    actual_missing_keys: list[str] = Field(default_factory=list)
    missed_followup_keys: list[str] = Field(default_factory=list)


class BenchmarkSummary(BaseModel):
    cases_evaluated: int
    photo_variants_evaluated: int
    total_hidden_features: int
    total_unsupported_accepted: int
    unsupported_dimension_acceptance_rate: float
    visible_dimension_count: int
    visible_dimension_mae_mm: float | None
    route_accuracy: float
    followup_question_recall: float
    pair_scores: list[PhotoPairScore] = Field(default_factory=list)


def score_photo_pair(
    case: IntakeBenchmarkCase,
    pair: PhotoPairSpec,
    extract: PhotoIntakeExtract,
    policy: dict,
) -> PhotoPairScore:
    gated = gate_intake_extract(extract, policy)
    accepted = gated.accepted_measurements

    unsupported_accepted = [k for k in pair.hidden_features if k in accepted]
    visible_errors: dict[str, float] = {}
    for k in pair.visible_features:
        if k in accepted and k in case.ground_truth:
            visible_errors[k] = round(abs(accepted[k] - case.ground_truth[k].value), 6)

    actual_missing = list(gated.route_decision.missing_keys)
    missed_followups = [k for k in pair.expected_missing_keys if k not in actual_missing]
    actual_template = gated.route_decision.template_name
    if pair.expected_route in ("TEMPLATE_MATCH", "MISSING_EVIDENCE") and case.expected_template is not None:
        template_correct = actual_template == case.expected_template
    elif pair.expected_route in ("OUT_OF_SCOPE", "UNSUPPORTED_GEOMETRY"):
        template_correct = actual_template is None
    else:
        template_correct = True
    route_correct = (gated.route_decision.outcome == pair.expected_route) and template_correct

    return PhotoPairScore(
        case_id=case.case_id,
        variant=pair.variant,
        expected_route=pair.expected_route,
        actual_route=gated.route_decision.outcome,
        expected_template=case.expected_template,
        actual_template=actual_template,
        template_correct=template_correct,
        route_correct=route_correct,
        hidden_features_total=len(pair.hidden_features),
        unsupported_accepted_keys=unsupported_accepted,
        visible_abs_errors_mm=visible_errors,
        expected_missing_keys=list(pair.expected_missing_keys),
        actual_missing_keys=actual_missing,
        missed_followup_keys=missed_followups,
    )


def score_benchmark_suite(
    cases: list[IntakeBenchmarkCase],
    predictions: dict[str, dict[str, PhotoIntakeExtract]],
    policy: dict,
) -> BenchmarkSummary:
    """Score a suite of benchmark cases against keyed predictions `{case_id: {variant: extract}}`."""
    pair_scores: list[PhotoPairScore] = []
    total_hidden = 0
    total_unsupported = 0
    all_visible_errors: list[float] = []
    route_hits = 0
    expected_followups = 0
    matched_followups = 0

    for case in cases:
        case_preds = predictions.get(case.case_id, {})
        for pair in case.photo_pairs:
            if pair.variant not in case_preds:
                raise KeyError(
                    f"Missing prediction for case '{case.case_id}', variant '{pair.variant}'"
                )
            ps = score_photo_pair(case, pair, case_preds[pair.variant], policy)
            pair_scores.append(ps)
            total_hidden += ps.hidden_features_total
            total_unsupported += len(ps.unsupported_accepted_keys)
            all_visible_errors.extend(ps.visible_abs_errors_mm.values())
            if ps.route_correct:
                route_hits += 1
            expected_followups += len(ps.expected_missing_keys)
            matched_followups += len(ps.expected_missing_keys) - len(ps.missed_followup_keys)

    n_pairs = len(pair_scores)
    unsupported_rate = round(total_unsupported / total_hidden, 6) if total_hidden > 0 else 0.0
    mae = (
        round(sum(all_visible_errors) / len(all_visible_errors), 6)
        if all_visible_errors
        else None
    )
    route_acc = round(route_hits / n_pairs, 6) if n_pairs > 0 else 0.0
    followup_recall = (
        round(matched_followups / expected_followups, 6)
        if expected_followups > 0
        else 1.0
    )

    return BenchmarkSummary(
        cases_evaluated=len(cases),
        photo_variants_evaluated=n_pairs,
        total_hidden_features=total_hidden,
        total_unsupported_accepted=total_unsupported,
        unsupported_dimension_acceptance_rate=unsupported_rate,
        visible_dimension_count=len(all_visible_errors),
        visible_dimension_mae_mm=mae,
        route_accuracy=route_acc,
        followup_question_recall=followup_recall,
        pair_scores=pair_scores,
    )


def load_cases(path: str | Path) -> list[IntakeBenchmarkCase]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [IntakeBenchmarkCase.model_validate(item) for item in raw]
    return [IntakeBenchmarkCase.model_validate(raw)]


def load_predictions(path: str | Path) -> dict[str, dict[str, PhotoIntakeExtract]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out: dict[str, dict[str, PhotoIntakeExtract]] = {}
    for case_id, variants in raw.items():
        out[case_id] = {
            v_name: PhotoIntakeExtract.model_validate(payload)
            for v_name, payload in variants.items()
        }
    return out


def save_predictions(
    predictions: dict[str, dict[str, PhotoIntakeExtract]],
    path: str | Path,
) -> None:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = {
        case_id: {
            variant: extract.model_dump(mode="json")
            for variant, extract in variants.items()
        }
        for case_id, variants in predictions.items()
    }
    out_path.write_text(json.dumps(serialized, indent=2) + "\n", encoding="utf-8")


def run_batch_intake(
    cases: list[IntakeBenchmarkCase],
    *,
    photo_root: str | Path,
    model: str | None = None,
    thinking_level: str | None = None,
    replay_predictions: dict[str, dict[str, PhotoIntakeExtract]] | None = None,
) -> dict[str, dict[str, PhotoIntakeExtract]]:
    """Run photo intake across all paired cases (live Gemini or offline replay) to create a replay bank."""
    root = Path(photo_root)
    results: dict[str, dict[str, PhotoIntakeExtract]] = {}
    for case in cases:
        case_out: dict[str, PhotoIntakeExtract] = {}
        for pair in case.photo_pairs:
            if (
                replay_predictions is not None
                and case.case_id in replay_predictions
                and pair.variant in replay_predictions[case.case_id]
            ):
                case_out[pair.variant] = replay_predictions[case.case_id][pair.variant]
            else:
                img_path = root / pair.image_ref
                if not img_path.is_file():
                    raise FileNotFoundError(
                        f"Photo for case '{case.case_id}' variant '{pair.variant}' not found: {img_path}"
                    )
                case_out[pair.variant] = extract_from_photo(
                    img_path,
                    prompt=(
                        f"Part description: {case.object_description}. "
                        "Extract ONLY directly visible ruler-backed dimensions as literal value_as_written "
                        "and unit_as_written. List every obscured mating feature in obscured_features."
                    ),
                    model=model,
                    thinking_level=thinking_level,
                )
        results[case.case_id] = case_out
    return results
