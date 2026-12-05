# Phase 0 — Labeled Multimodal Intake Benchmark

Before spending API credits on multi-model routing or CAD synthesis, build a small, permanent offline benchmark of **10–15 real household/office part photo sets** with ground-truth measurements.

## Dataset Protocol

For each part case:
1. Photograph the part next to a millimeter ruler from clear angles.
2. Include **paired photos** of the same object:
   - `visible`: critical mating feature clearly visible against the ruler.
   - `obscured`: critical mating feature hidden (e.g., blind bore depth, inside slot opening, hidden cable ledge, underside clip thickness).
3. Independently record ground truth with calipers/ruler:
   - `ground_truth_dimensions_mm` (value, unit, measurement tool, uncertainty `u_mm`)
   - `visible_features` vs. `hidden_features`
   - `expected_route` (`TEMPLATE_MATCH`, `MISSING_EVIDENCE`, `OUT_OF_SCOPE`, `UNSUPPORTED_GEOMETRY`)
   - `expected_followup_questions` (for obscured cases)

## Primary Metric

- **Unsupported-dimension acceptance rate:** fraction of `hidden_features` for which the intake pipeline outputs a numeric value instead of abstaining (`MISSING_EVIDENCE`). Target: **0%**.
- Secondary metrics: dimension MAE (mm) on visible features, follow-up question precision, and cost per intake call.

## Running the Scorer Offline

```bash
# Single sample case
.venv/bin/python -m spider_forge eval-intake \
  --cases benchmarks/sample_intake_case.json \
  --predictions benchmarks/sample_predictions_replay.json \
  --fail-on-unsupported

# Full 12-case (18-variant) Phase-0 paired-photo suite
.venv/bin/python -m spider_forge eval-intake \
  --cases benchmarks/phase0_cases.json \
  --predictions benchmarks/phase0_predictions_replay.json \
  --fail-on-unsupported
```

See [`phase0_cases.json`](phase0_cases.json), [`phase0_predictions_replay.json`](phase0_predictions_replay.json), [`sample_intake_case.json`](sample_intake_case.json), and [`sample_predictions_replay.json`](sample_predictions_replay.json) for the JSON formats.
