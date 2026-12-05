# CLAUDE.md

Guidance for coding agents working in **Spider Forge**.

@AGENTS.md

## What this is

Spider Forge turns verified hardware measurements (shared with Compatibility Passport's SQLite schema) into printable parametric CAD parts (`build123d` -> `.stl` + `.step` + `manifest.json`), paired with claim-backed fit-check coupons and a deterministic pre-print gate.

## Commands

Python 3.12 in a uv-managed `.venv`. Dependencies are pinned with hashes in `requirements.txt`.

```bash
uv pip compile requirements.in --python-version 3.12 --generate-hashes --universal -o requirements.txt
uv pip install -r requirements.txt --require-hashes
/usr/bin/python3 -I scripts/tree_check.py --tree
.venv/bin/pytest -q
.venv/bin/pytest tests/test_tolerance.py -k <expr>
.venv/bin/python -m spider_forge --help
```

## Architecture & Invariants

1. **Frozen seams:** `spider_forge/schemas.py` and `contract.json` define all data contracts, policy thresholds, printer profile defaults, and follow-up measurement questions.
2. **Signed, interface-specific clearance (`tolerance.py`):** Never hide clearance sign behind a generic "tight/standard/loose" slider. For `cradle_shim`, remaining clearance is `C = G - S` (gap minus printed shim thickness). Always evaluate worst-case `C_min = G_min - (S + u_print)` against `C_max = G_max - (S - u_print)`.
3. **Claim-backed coupons (`templates/cradle_shim.py`):** Each template defines a `CouponClaim` describing what physical contact surfaces, orientation, and insertion length the coupon actually reproduces. Never promise a print time without a slicer estimate.
4. **Separate trial records (`db.py`):** Coupon fit and full-part fit are stored as separate rows in `print_trials` (`artifact_role IN ('coupon', 'full_part')`), together with printer profile, material, orientation, and slicer estimate.
5. **Reconciled wall thickness & feature-level gate (`cad_gate.py`):** A single `PrinterProfile.effective_min_wall_mm` (`max(2 * nozzle_diameter_mm, min_wall_mm)`) governs wall checks. Mesh checks (`trimesh`) run *after* template-specific feature checks (mating thickness, insertion length, cable cutout clearance). Visual critique is advisory only.
6. **4-way deterministic routing (`router.py`):** Every request resolves to `TEMPLATE_MATCH`, `MISSING_EVIDENCE`, `OUT_OF_SCOPE`, or `UNSUPPORTED_GEOMETRY`. Unsupported requests are logged to SQLite (`unsupported_requests`) rather than triggering unsandboxed Python synthesis.
7. **Compatibility Passport bridge (`db.py`):** Preserves `spec-pass`'s `objects`, `evidence`, `configurations`, `listings`, and `meta` tables so measurements taken once in Compatibility Passport import cleanly into Spider Forge.

## Safety rules

Enforced by `.git/hooks/pre-commit` -> `scripts/tree_check.py`. Fix the cause; never pass `--no-verify`.

- **Dependencies:** Direct dependencies go in `requirements.in`; `requirements.txt` is compiled with `--generate-hashes --universal` and installed with `--require-hashes`. No unpinned `pip install <pkg>` or URL/git installs.
- **No download piped into an interpreter** (`curl ... | sh` and variants).
- **Dockerfile:** Every `FROM` is pinned by `@sha256:` digest; every `pip install` uses `--require-hashes`; no secret values in `ARG` or `ENV`.
- **Secrets:** Never commit API keys or `.env` files.
- **Untrusted text / UI:** In `static/` (when added in Phase 2), never build markup from strings (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function`).
- **Deferred Tier-2 execution:** Do not execute LLM-generated Python until an OS-enforced sandbox (container / seatbelt / seccomp with no network and isolated temp dir) is implemented and tested.
