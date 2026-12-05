# Spider Forge

**Verified, evidence-first parametric CAD for real physical fits.**

Spider Forge applies the lessons from **Compatibility Passport** (*Zhun bo?*) and the evidence-ledger discipline of **Spider-Qwen** (`leprekonsg/spider-qwen`) to 3D-printed repair and adapter parts:

- **Deterministic Python owns geometry, tolerances, and printability.** LLMs never guess unmeasured mating dimensions or emit unchecked STLs.
- **Missing-dimension abstention first.** When a photo or spec hides a mating feature (slot opening, device thickness, insertion depth, cable clearance), Spider Forge asks for that exact measurement instead of guessing.
- **Interface-specific signed clearance math.** Clearance carries an explicit sign and per-side vs. total convention. For a cradle shim, remaining clearance is `C = G - S` (measured gap minus printed shim thickness): thickening the shim *tightens* the fit. Worst-case checks always compare the smallest plausible gap against the thickest plausible shim.
- **Claim-backed fit-check coupons.** Each template declares the exact physical claim its coupon tests (reproducing contact surfaces, print orientation, and relevant insertion length — never assuming an arbitrary 3 mm wafer predicts full-part fit). Coupon trials and full-part trials are logged separately in SQLite alongside printer, material, orientation, slicer profile, and slicer time estimate.
- **Feature-level CAD validation + mesh gate.** Watertightness and bounding-box checks alone cannot catch a functionally wrong bore or blocked cable cutout. Every template checks its functional CAD features first, then verifies the exported mesh (`trimesh`) against a single reconciled wall-thickness rule in the active `PrinterProfile`.
- **Distinct routing outcomes.** Template misses do not blindly trigger LLM Python execution. Requests resolve to `TEMPLATE_MATCH`, `MISSING_EVIDENCE`, `OUT_OF_SCOPE`, or `UNSUPPORTED_GEOMETRY` (logged to SQLite to guide future templates). Tier-2 code synthesis stays deferred until logged demand justifies it and an OS-enforced execution sandbox exists.

## Current Scope (Weekend 1 + Weekend 2 Software Complete)

- **Shared SQLite Passport (`spider_forge/db.py`)**: Compatible with Compatibility Passport's `objects`, `evidence`, `configurations`, `listings`, and `meta` tables (with versioned `PRAGMA user_version` migrations), extended with `printer_profiles`, `part_builds`, `print_trials`, and `unsupported_requests`.
- **Golden Template #1 — Cradle Spacer / Adapter Shim (`spider_forge/templates/cradle_shim.py`)**:
  - Signed external spacer clearance (`C = G - S`, thicker shim tightens fit) plus lateral width and insertion-depth uncertainty bounds, 45° lead-in chamfer, full-depth coupons, and `.stl` + `.step` + `manifest.json` export.
- **Template #2 — D-Shaft Replacement Knob (`spider_forge/templates/d_shaft_knob.py`)**:
  - Opposite-sign internal D-bore clearance (`C = B - D_shaft`, larger bore loosens fit), full-depth `cap_down_bore_up` coupons, `.stl` + `.step` export, and 3D point-in-solid feature gates catching missing D-flats and wrong bore depths.
- **Photo Intake Gate & Phase-0 Benchmark (`spider_forge/intake.py`, `spider_forge/benchmark.py`)**:
  - Single-conversion (`value_as_written` + `unit_as_written`) abstention gate, offline replay (`OFFLINE_REPLAY=1`) + `gemini-4-hydrogen` live client, `intake-photo` end-to-end CLI, `eval-intake` benchmark scorer, and `trial-report` paired coupon-vs-full-part discrepancy summary.

## Quickstart

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv venv --python 3.12
uv pip install -r requirements.txt --require-hashes
.venv/bin/pytest -q
/usr/bin/python3 -I scripts/tree_check.py --tree
```

### CLI Examples (Offline, Zero API Calls)

```bash
# 1. Check how a request routes (missing evidence, out-of-scope, unsupported, or template match)
.venv/bin/python -m spider_forge route --part-type cradle_shim --opening-mm 17.0

# 2. Plan signed clearance and coupon schedule for a measured cradle + phone-in-case
.venv/bin/python -m spider_forge plan-shim \
  --opening-mm 17.0 --opening-u-mm 0.5 \
  --device-thickness-mm 11.4 --device-u-mm 0.3 \
  --slot-width-mm 78.0 --insertion-depth-mm 28.0

# 3. Build fit-check coupons first (STL, STEP, manifest.json) and run cad_gate
.venv/bin/python -m spider_forge build-shim \
  --opening-mm 17.0 --opening-u-mm 0.5 \
  --device-thickness-mm 11.4 --device-u-mm 0.3 \
  --slot-width-mm 78.0 --insertion-depth-mm 28.0 \
  --coupons-only --out-dir exports/demo_coupons --db exports/forge.db

# 4. Record the winning coupon trial in SQLite (role/variant & verdict validated)
.venv/bin/python -m spider_forge record-trial --db exports/forge.db \
  --build-id <coupon_build_id> --role coupon --variant looser_0p4mm \
  --orientation flat_front --slicer-seconds 420 \
  --seats-fully --play-removed --removable-by-hand

# 5. Promote the winning coupon trial directly into the final full_shim
.venv/bin/python -m spider_forge promote-coupon --db exports/forge.db \
  --trial-id <trial_id> --out-dir exports/demo_final_shim

# 6. Launch the minimal local FastAPI + 3D STL Workbench (127.0.0.1:8080)
.venv/bin/python -m spider_forge serve --data-dir exports/workbench

# 7. Capture & score Phase-0 paired-photo intake benchmark (offline replay or live Gemini)
.venv/bin/python -m spider_forge batch-intake \
  --cases benchmarks/sample_intake_case.json \
  --replay benchmarks/sample_predictions_replay.json \
  --out exports/phase0_preds.json --score --fail-on-unsupported
```

## Repository Layout

- `spider_forge/`: deterministic core (`schemas.py`, `router.py`, `tolerance.py`, `db.py`, `cad_gate.py`, `cli.py`, `templates/cradle_shim.py`).
- `contract.json`: frozen policy defaults (printer profile, clearance targets, out-of-scope rules, question copy).
- `docs/`: reconciled [PLAN.md](docs/PLAN.md), [architecture.md](docs/architecture.md), and ADRs under `docs/adr/`.
- `benchmarks/`: Phase-0 labeled multimodal intake benchmark protocol and fixtures.
- `scripts/tree_check.py`: safety check run by `.git/hooks/pre-commit` and manually via `--tree`.
- `tests/`: parametrised pytest suite covering routing, signed clearance math, SQLite passport compatibility, cradle shim geometry + gate, and safety invariants.

MIT License.
