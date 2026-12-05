# ADR 0001: Verified Parametric CAD & Pre-Build Review Refinements

- **Status:** Accepted
- **Date:** 2026-12-05

## Context

Spider Forge aims to apply the deterministic verification lessons from Compatibility Passport (*Zhun bo?*) and the evidence-ledger discipline from Spider-Qwen to 3D-printed repair and adapter parts.

Before writing code, a pre-build architectural review identified four risks in the initial proposal:
1. A 3 mm-tall fit-check coupon can pass on a tip or shallow contact while the full part binds farther down or bottoms out.
2. A generic "tight / standard / loose" tolerance slider hides clearance sign and total-vs-per-side semantics (thickening a shim tightens a fit; widening a bore loosens it).
3. Mesh-only gates (`is_watertight`, `is_volume`, bounding box) and exterior renders can approve functionally broken parts (e.g., wrong bore depth, missing D-flat, blocked cable cutout), and two wall-thickness rules (`2 * nozzle` vs `>= 1.2 mm`) were unreconciled.
4. Treating any template miss as a trigger for LLM-generated Python conflates missing evidence, out-of-scope requests, and unsupported geometry, while an import allowlist + timeout does not provide true filesystem/network isolation.

## Decision

1. **Claim-backed coupons & separate trial logging:** Every template declares a `CouponClaim` specifying the exact mating surfaces, print orientation, and insertion length reproduced by its coupon. Coupon fit and full-part fit are stored as separate rows in `print_trials`, with printer profile, material, orientation, and slicer time estimate.
2. **Interface-specific signed clearance math:** `spider_forge/tolerance.py` computes explicit worst-case bounds per interface (`C = G - S` for `cradle_shim`, verifying smallest plausible gap against thickest plausible shim).
3. **Feature-level validation & reconciled wall rule:** `PrinterProfile` reconciles wall thickness into one field (`effective_min_wall_mm = max(2 * nozzle_diameter_mm, min_wall_mm)`). `cad_gate.py` enforces template-specific feature checks before running `trimesh` manifold/volume/bbox checks. Visual critique remains advisory.
4. **4-way deterministic router & deferred Tier-2 synthesis:** `router.py` distinguishes `TEMPLATE_MATCH`, `MISSING_EVIDENCE`, `OUT_OF_SCOPE`, and `UNSUPPORTED_GEOMETRY`. Unsupported requests are logged to SQLite (`unsupported_requests`). Executable CAD synthesis is deferred until demand justifies it and an OS-enforced sandbox exists.

## Consequences

- Weekend 1 stays focused on taking one real cradle shim from measurement to verified installation without premature LLM orchestration.
- Every printed part carries a regenerable `manifest.json` linking parameters, template version, clearance math, and evidence IDs to `.stl` and `.step` exports.
