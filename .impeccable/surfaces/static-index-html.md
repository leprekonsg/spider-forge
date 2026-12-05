---
version: 1
slug: "static-index-html"
primary_target: "static/index.html"
related_targets: ["static/style.css","static/app.js"]
---

# Surface Brief: Spider Forge Local Workbench (`static/index.html`)

- **Scope:** Local single-page FastAPI CAD workbench (`/` -> `static/index.html`, `static/style.css`, `static/app.js`).
- **Visitor Mode:** Operate.
- **Audience & Task:** Local maker/engineer at a well-lit workshop desk beside calipers and a 3D slicer, running the 4-stage physical verification loop (Measure & Plan -> Build Coupons -> Record Physical Fit -> Promote Full Part) for `cradle_shim` and `d_shaft_knob`.
- **Constraints:** Zero external CDNs (100% offline), strict no-`innerHTML` DOM safety (`scripts/tree_check.py`), explicit signed clearance math, all existing FastAPI routes and 59 tests preserved.

## Direction contract

- **THESIS:** Replace the generic dark-slate 3-column dev panel with a daylight Swiss Metrology Lab Sheet organized around an unmistakable 4-stage physical workflow rail and a live signed tolerance-band interval gauge that makes clearance sign and binding risk legible in one glance.
- **OWN-WORLD:** Crisp cool laboratory drafting ground (`#F1F3F6`), pure `#FFFFFF` inspection sheets divided by `1px` `#CFD6DF` hairline rules, `#181A1D` deep ink header & typography, calibrated cobalt (`#1D4ED8`) for primary actions, semantic emerald (`#0F7B47`), ochre (`#9A4708`), and vermilion (`#B91C1C`) reserved strictly for gate/readiness states, tabular monospace strictly for measurements and tolerances.
- **STORY:** The operator immediately sees which workflow stage is active, distinguishes `CAD Gates` from `Fit Readiness`, reads the signed clearance interval `[C_min, C_max]` against the `0.00 mm` bind line, orbits the gated 3D STL, downloads `.stl`/`.step`/`manifest.json`, records physical trials, and promotes the winning coupon without hunting across competing panels.
- **FIRST VIEWPORT:** Top dark-ink utility bar (brand, Workbench vs. Fit History view toggle, active printer profile pill), horizontal 4-stage workflow stepper directly beneath, and a clean 2-column workspace: left parameter/action rail (template switcher, explicit sign rule, grouped mm/±u inputs, Plan + Build buttons) and right primary inspection stage (dual CAD-gate + Fit-Readiness header, inline SVG signed clearance-band gauge, interactive 3D STL canvas with Iso/Top/Front presets, artifact selector + downloads, and tabular lab-certificate gate ledger). Secondary build/trial history lives cleanly in the Fit History view.
- **FORM:** Swiss Metrology Lab Sheet, position 1 on the grounded list (user-locked Impeccable's Pick over assigned #4 on degraded roll), `seed:9370e33f9c44ace7`.
- **FINISH:** unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
