# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Local maker or hardware engineer working at a well-lit desk or workshop bench beside calipers, rulers, a 3D slicer, and an FDM printer. Their job is to turn real measurements of a loose cradle or broken D-shaft into a verified, printable adapter shim or replacement knob that fits on the first full print.

## Product Purpose

Spider Forge replaces single-shot "photo-to-STL" guessing with a deterministic, evidence-backed parametric CAD workflow: measure an object, compute explicit signed clearances, generate claim-backed fit-check coupons, record physical print trials, and promote the winning coupon into a gate-verified full part (`.stl`, `.step`, and regenerable `manifest.json`). Success means the operator knows at a glance what stage they are in, what each number's clearance sign means, whether a part is cleared to print or requires a coupon first, and where to inspect or download verified artifacts.

## Positioning

Deterministic Python (`build123d` + `trimesh` + feature-level `cad_gate`) owns every tolerance, sign convention, and geometry gate; AI intake never guesses unmeasured mating dimensions. Unlike generic AI CAD demos, Spider Forge refuses missing measurements, tracks opposite clearance signs explicitly (`C = G - S` for shims vs. `C = B - D` for internal bores), and requires physical coupon verification under matching print conditions before awarding `READY_FROM_COUPON`.

## Operating Context

- Ambient setting: well-lit daylight desk or workshop bench alongside steel rulers, digital calipers, a slicer window, and physical test prints.
- Core 4-stage ritual: **1. Measure & Plan** → **2. Build Coupons** → **3. Record Physical Fit** → **4. Promote Full Part**.
- Artifacts: binary `.stl` (for slicing and interactive 3D preview), editable `.step` (for CAD tweaks), `manifest.json` (regenerable provenance), and local SQLite Passport (`forge.db`, shared schema with Compatibility Passport).

## Capabilities and Constraints

- Supported templates: `cradle_shim` v1.1.0 (external depth spacer, `flat_front`, 45° lead-in chamfer) and `d_shaft_knob` v1.0.0 (internal blind D-bore, `cap_down_bore_up`, cross-section & mouth-to-floor clearance checks).
- 100% offline local FastAPI server (`127.0.0.1:8080`), zero external CDNs or third-party scripts.
- Strict DOM safety enforced by `scripts/tree_check.py`: zero `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, or `new Function` in `static/`.
- Explicit signed clearance math at all times — never hide clearance direction behind a generic "tight / standard / loose" slider.
- All existing FastAPI routes (`/api/state`, `/api/plan/*`, `/api/build/*`, `/api/trials`, `/api/promote`, `/api/artifacts/*`) and 59 pytest tests remain intact.

## Evidence on Hand

- Live local FastAPI backend in `spider_forge/web.py` with real `build123d` STEP/STL compilation and `trimesh` + feature-level `cad_gate` verification.
- 59 passing pytest tests covering routing, signed clearance math, DB migrations, cross-section bore checks, barred-mouth detection, and API download safety.
- No verified physical print fit records are committed yet; simulated CLI demo builds live only in gitignored `exports/`.

## Product Principles

1. **Information scent over simultaneous density:** Make the 4-stage physical loop unmistakable so the user always sees what to do next without hunting across three competing columns.
2. **Sign and readiness clarity:** Never let a passing CAD mesh check masquerade as a verified physical fit — always pair `cad_gates_passed` with `fit_readiness` (`COUPON_REQUIRED`, `READY_FROM_COUPON`, `READY_WORST_CASE_CLEAR`, `BLOCKED`) and explicit clearance sign rules.
3. **Artifact first:** Keep the interactive 3D STL preview, measured dimensions, and gate status center-stage; tuck historical builds and secondary controls cleanly into dedicated views or drawers.
4. **Honest provenance:** Every artifact links back to its parameters, printer profile, trial ID, and downloadable `.stl`/`.step`/`manifest.json`.
