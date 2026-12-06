<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo-light.svg">
    <img alt="Spider Forge — Verified, evidence-first parametric CAD" src="docs/assets/logo-light.svg" width="460">
  </picture>
</p>

<p align="center">
  <strong>Verified, evidence-first parametric CAD for real physical fits.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-0f7b47.svg"></a>
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-1d4ed8.svg">
  <img alt="Offline-First CAD" src="https://img.shields.io/badge/CAD-Deterministic%20%26%20Offline--First-181a1d.svg">
</p>

Spider Forge applies the lessons from **Compatibility Passport** (*Zhun bo?*) and the evidence-ledger discipline of **Spider-Qwen** (`leprekonsg/spider-qwen`) to 3D-printed repair and adapter parts:

- **Deterministic Python owns geometry, tolerances, and printability.** LLMs never guess unmeasured mating dimensions or emit unchecked STLs.
- **Missing-dimension abstention first.** When a photo or spec hides a mating feature (slot opening, device thickness, insertion depth, cable clearance), Spider Forge asks for that exact measurement instead of guessing.
- **Interface-specific signed clearance math.** Clearance carries an explicit sign and per-side vs. total convention. For a cradle shim, remaining clearance is `C = G - S` (measured gap minus printed shim thickness): thickening the shim *tightens* the fit. Worst-case checks always compare the smallest plausible gap against the thickest plausible shim.
- **Claim-backed fit-check coupons.** Each template declares the exact physical claim its coupon tests (reproducing contact surfaces, print orientation, and relevant insertion length — never assuming an arbitrary 3 mm wafer predicts full-part fit). Coupon trials and full-part trials are logged separately in SQLite alongside printer, material, orientation, slicer profile, and slicer time estimate.
- **Feature-level CAD validation + mesh gate.** Watertightness and bounding-box checks alone cannot catch a functionally wrong bore or blocked cable cutout. Every template checks its functional CAD features first, then verifies the exported mesh (`trimesh`) against a single reconciled wall-thickness rule in the active `PrinterProfile`.
- **Distinct routing outcomes.** Template misses do not blindly trigger LLM Python execution. Requests resolve to `TEMPLATE_MATCH`, `MISSING_EVIDENCE`, `OUT_OF_SCOPE`, or `UNSUPPORTED_GEOMETRY` (logged to SQLite to guide future templates). Tier-2 code synthesis stays deferred until logged demand justifies it and an OS-enforced execution sandbox exists.

## Current Scope (Phase 1 Complete)

- **Shared SQLite Passport (`spider_forge/db.py`, `spider_forge/passport_bridge.py`)**: Compatible with Compatibility Passport's `objects`, `evidence`, `configurations`, `listings`, and `meta` tables (versioned `PRAGMA user_version` migrations), extended with `printer_profiles`, `part_builds`, `print_trials`, `unsupported_requests`, and `intake_sessions`.
- **Golden Template #1 — Cradle Spacer / Adapter Shim (`spider_forge/templates/cradle_shim.py`)**:
  - Signed external spacer clearance (`C = G - S`, thicker shim tightens fit) plus lateral width and insertion-depth uncertainty bounds, 45° lead-in chamfer, full-depth coupons, and `.stl` + `.step` + `manifest.json` export.
- **Template #2 — D-Shaft Replacement Knob (`spider_forge/templates/d_shaft_knob.py`)**:
  - Opposite-sign internal D-bore clearance (`C = B - D_shaft`, larger bore loosens fit), full-depth `cap_down_bore_up` coupons, `.stl` + `.step` export, and 3D point-in-solid feature gates catching missing D-flats and wrong bore depths.
- **Phase 1 AI Pipeline (`spider_forge/decision_gate.py`, `spider_forge/spec_lookup.py`, `spider_forge/intake.py`)**:
  - **Decisions pre-gate** (`gemini-decision-1`) blocking out-of-scope/safety-excluded photos before intake.
  - **Grounded manufacturer spec lookup** (`google_search` + `url_context`) gated deterministically on literal quote/unit agreement (including compound tolerance, multi-axis, and header formats) and retrieved-source URL/snippet verification.
  - **Stateful multi-turn photo intake sessions** (`previous_interaction_id` chaining on `gemini-4-hydrogen`), single-conversion (`value_as_written` + `unit_as_written`) abstention gate, atomic failure handling, and caliper-over-photo discrepancy preservation (`USER_MEASUREMENT` preserved, conflicting photo logged as `CONFLICTING`).
- **Printer-Free Virtual Judge (`spider_forge/virtual_judge.py`)**:
  - Fast local 4-view orthographic STL plate rendering (~32–57 ms) + deterministic virtual assembly clearance check, paired with SSE-streaming Gemini VLM critique (`gemini-4-neon`, medium thinking). Advisory-only by invariant: a `PASS` visual critique never overrides `COUPON_REQUIRED`, and deterministic failures downgrade `PASS`/`WARN` to `FAIL`.
- **Local Workbench (`spider_forge/web.py`, `static/`)**:
  - Local FastAPI + Three.js STL viewer on `127.0.0.1:8080` supporting stateful photo intake, grounded spec lookup, coupon building, trial promotion, and live-streaming Virtual Judge critique.

## Quickstart

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv venv --python 3.12
uv pip install -r requirements.txt --require-hashes
.venv/bin/pytest -q
/usr/bin/python3 -I scripts/tree_check.py --tree
```

> **Browser tests:** The two headless-Chrome workbench regression tests require Google Chrome/Chromium and Node.js and skip cleanly when either is absent.

### Optional: Install the Pre-Commit Safety Hook

```bash
printf '#!/bin/sh\nexec /usr/bin/python3 -I scripts/tree_check.py\n' > .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit
```

### Environment Configuration (Live Gemini Calls)

All core CAD, routing, tolerance, and replay workflows run 100% offline with zero API calls. To enable live Gemini intake, pre-gate, grounded spec lookup, or VLM Virtual Judge critique, create a local `.env` file (gitignored and blocked from commits by `scripts/tree_check.py`) and set `GEMINI_API_KEY`:

```bash
printf 'GEMINI_API_KEY=your-key-here\n' > .env
```

Supported environment variables (see `spider_forge/config.py`):

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | *(unset)* | API key for live Gemini Interactions API calls |
| `OFFLINE_REPLAY` | *(unset)* | Set to `1` to force offline replay with zero network calls |
| `MODEL_EXTRACT` | `gemini-4-hydrogen` | Model for photo intake and spec lookup |
| `THINKING_EXTRACT` | `low` | Thinking level for intake/spec lookup (`low\|medium\|high\|xhigh`) |
| `MODEL_DECIDE` | `gemini-decision-1` | Model for visual Decisions pre-gate |
| `MODEL_JUDGE` | `gemini-4-neon` | Model for Virtual Judge VLM rubric |
| `THINKING_JUDGE` | `medium` | Thinking level for Virtual Judge |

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

# 6. Build a D-shaft replacement knob (internal D-bore clearance)
.venv/bin/python -m spider_forge build-knob \
  --shaft-diameter-mm 6.0 --shaft-diameter-u-mm 0.25 \
  --shaft-flat-mm 4.5 --shaft-flat-u-mm 0.25 \
  --shaft-length-mm 15.0 --knob-od-mm 28.0 --knob-height-mm 18.0 \
  --coupons-only --out-dir exports/demo_knob --db exports/forge.db

# 7. Run offline Virtual Judge (4-view render plate + deterministic assembly check)
.venv/bin/python -m spider_forge judge-build --db exports/forge.db \
  --build-id <build_id> --offline

# 8. Launch the local FastAPI + 3D STL Workbench (127.0.0.1:8080)
.venv/bin/python -m spider_forge serve --data-dir exports/workbench

# 9. Capture & score Phase-0 paired-photo intake benchmark (offline replay or live Gemini)
.venv/bin/python -m spider_forge batch-intake \
  --cases benchmarks/sample_intake_case.json \
  --replay benchmarks/sample_predictions_replay.json \
  --out exports/phase0_preds.json --score --fail-on-unsupported
```

## Repository Layout

- `spider_forge/`:
  - Deterministic core: `schemas.py`, `router.py`, `tolerance.py`, `cad_gate.py`, `db.py`, `config.py`, `passport_bridge.py`, `cli.py`.
  - Parametric templates: `templates/cradle_shim.py`, `templates/d_shaft_knob.py`.
  - Phase 1 AI & judge modules: `decision_gate.py`, `spec_lookup.py`, `intake.py`, `virtual_judge.py`, `benchmark.py`.
  - Local workbench API: `web.py` + `static/` (`index.html`, `app.js`, `style.css`).
- `contract.json`: frozen policy defaults (printer profile, clearance targets, out-of-scope rules, question copy).
- `docs/`: reconciled [PLAN.md](docs/PLAN.md), [architecture.md](docs/architecture.md), and ADRs under `docs/adr/`.
- `benchmarks/`: Phase-0 labeled multimodal intake benchmark protocol and fixtures.
- `scripts/tree_check.py`: commit/tree safety check run by `.git/hooks/pre-commit` and manually via `--tree`.
- `tests/`: pytest suite covering routing, signed clearance math, SQLite passport compatibility, CAD templates + gates, Phase 1 intake/spec/pre-gate/streaming judge, end-to-end evaluation, and headless-Chrome workbench regressions.

MIT License.
