# Spider Forge — Reconciled Project Plan

This plan merges the initial Spider Forge proposal with the four pre-build design review changes and the architectural discipline of **Compatibility Passport** (`spec-pass`) and **Spider-Qwen** (`leprekonsg/spider-qwen`).

---

## 1. Core Architectural Discipline

1. **Evidence-first CAD, never blind photo-to-STL:**
   - Gemini handles messy multimodal intake (only after Phase 0 proves it refuses unmeasured features) and is never allowed to invent missing mating geometry.
   - Deterministic Python owns signed clearance math, template compilation, feature validation, mesh validation, and SQLite provenance.
2. **Templates first; Tier-2 code synthesis deferred until justified & OS-sandboxed:**
   - Treat "5–6 templates cover 80% of fixes" as a **hypothesis**, not an assumption. Log every unsupported request in SQLite (`unsupported_requests`) and count real demand against templates.
   - A template miss is **not** a single fallback trigger. Route every request into one of four explicit outcomes:
     - `TEMPLATE_MATCH`
     - `MISSING_EVIDENCE` (returns exact follow-up measurement question)
     - `OUT_OF_SCOPE` (gears, load-bearing hooks, structural/safety-critical parts, food-contact items, organic curved shells)
     - `UNSUPPORTED_GEOMETRY` (logged to guide template selection; no unsandboxed Python execution)
3. **Explicit signed, interface-specific clearance math:**
   - Define clearance per interface with explicit sign and total vs. per-side convention.
   - For **`cradle_shim`** (spacer filling excess slot depth between cradle opening $D$ and device-in-case thickness $T$):
     - Measured gap: $G = D - T$, with worst-case bounds $G_{\min} = (D - u_D) - (T + u_T)$ and $G_{\max} = (D + u_D) - (T - u_T)$.
     - Remaining clearance with printed shim thickness $S \pm u_{\text{print}}$:
       $$C = G - S$$
       - **Sign rule:** Increasing $S$ *tightens* the fit (reduces $C$). Increasing a bore diameter *loosens* a fit. Never collapse these opposite signs into a single generic slider.
     - Worst-case binding check compares the **smallest plausible gap** against the **thickest plausible shim**:
       $$C_{\min} = G_{\min} - (S + u_{\text{print}})$$
       and checks loosest play with $C_{\max} = G_{\max} - (S - u_{\text{print}})$.
4. **Claim-backed fit-check coupons (not arbitrary 3 mm slices):**
   - Each template declares a `CouponClaim` stating what physical property the coupon actually verifies.
   - For `cradle_shim`, the coupon reproduces the **mating contact surfaces**, **print orientation**, and **relevant insertion length** (at reduced non-mating width for material/time savings), generated from the same validated parameters as the full part.
   - Record **coupon fit** and **full-part fit** separately in SQLite (`print_trials`), tagged with printer profile, material, print orientation, and slicer profile.
   - Use actual **slicer time estimates** before quoting print time (never promise "2 minutes" without slicing).
5. **Feature-level CAD checks + reconciled wall-thickness rule + mesh gate:**
   - Reconcile "$2\times$ nozzle diameter" and "$\ge 1.2\text{ mm}$" in one `PrinterProfile` rule: `effective_min_wall_mm = max(2 * nozzle_diameter_mm, min_wall_mm)` (default: 0.4 mm nozzle, 3 perimeters = 1.2 mm).
   - Check template-specific CAD solid features first (mating shim thickness, insertion length, slot width, cable-cutout clearance, chamfer/lead-in sanity; and for future D-shaft knobs: bore diameter, D-flat position, and bore depth).
   - Then validate the exported mesh (`trimesh`: watertight, consistent winding, positive volume, bounding box) and slice with the intended profile.
   - Keep visual render critique (Decision 1 / Neon) **advisory only**.
6. **Always export `.step` + `.stl` + `manifest.json`:**
   - Every build saves parameters, template version, printer profile, clearance math, and `evidence_ids` alongside `.stl` and `.step` so any printed part can be regenerated or edited in FreeCAD/Fusion.

---

## 2. Roadmap

### Phase 0 — Before API Credits Expire: Labeled Intake Benchmark

- Collect **10–15 household/office part photo sets** next to a ruler, including **paired photos** of the same object with a critical mating feature visible in one photo and obscured in the other.
- Independently record ground-truth values, units, hidden features, and the expected follow-up question (`benchmarks/sample_intake_case.json`).
- Primary metric: **unsupported-dimension acceptance rate** (how often multimodal intake invents or accepts a mating dimension that isn't visible/supported).
- Evaluate Gemini 4 Hydrogen (`thinking_level="low"`) first. Defer multi-model specialist routing (Decision 1 / Neon) until the labeled dataset shows where a second model measurably improves precision.

### Weekend 1 — One Cradle Shim, Measurement to Installation (Zero API Burn)

- **Shared SQLite Passport (`spider_forge/db.py`):** Compatible with `spec-pass` (`objects`, `evidence`, `configurations`, `listings`, `meta`) plus `printer_profiles`, `part_builds`, `print_trials`, and `unsupported_requests`.
- **Golden Template #1 (`cradle_shim`):** Manual measurements + one known cradle -> signed clearance plan -> claim-matched coupon set + full shim -> `.stl`, `.step`, `manifest.json` -> `cad_gate.py`.
- **Exit criterion:** Print and slice both coupon and full shim on one real printer; record which coupon variant fit and how the installed full shim behaved. The installed shim must seat fully and meet a pre-agreed fit criterion (removes play while allowing the device to be withdrawn by hand).

### Weekend 2 — Transfer Test & Photo Intake Integration

- Test the **same `cradle_shim` template** on a **second independently measured cradle**.
- Add photo intake and the missing-measurement prompt (`MISSING_EVIDENCE`), comparing against manual entry.
- Track user time, discarded prints, and first full-part fit.
- **Decision fork:**
  - If coupon fit predicts full-part fit on both cradles -> build Template #2 (**D-shaft knob**, introducing an internal bore + flat + depth interface).
  - If a coupon passes while the full part fails -> investigating and closing that coupon-to-part discrepancy becomes the top priority before adding new templates.

### Deferred (Post-Weekend 2)

- **Tier-2 Custom CAD Synthesis:** Only after `unsupported_requests` logs prove recurring demand not served by templates, AND an OS-enforced execution sandbox (container/seatbelt/seccomp with no network and isolated temp directory) is built and tested.
- **Local Web Workbench:** Thin FastAPI + static HTML viewer (`<model-viewer>` / Three.js) following `spec-pass`'s strict no-`innerHTML` safety rule.
