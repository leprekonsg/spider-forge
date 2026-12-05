---
name: Spider Forge
description: Daylight Swiss Metrology Lab Sheet for deterministic parametric CAD and physical fit verification
colors:
  calibrated-cobalt: "#1d4ed8"
  calibrated-cobalt-deep: "#1e40af"
  cobalt-wash: "#edf2fa"
  verified-emerald: "#0f7b47"
  verified-emerald-wash: "#e8f5ee"
  verified-emerald-rule: "#9bd3b5"
  caution-ochre: "#9a4708"
  caution-ochre-wash: "#fef4e6"
  caution-ochre-rule: "#f0c27b"
  bind-vermilion: "#b91c1c"
  bind-vermilion-wash: "#fdecec"
  bind-vermilion-rule: "#f2b4b4"
  drafting-paper: "#f1f3f6"
  inspection-sheet: "#ffffff"
  sheet-tint: "#e7ecf2"
  sheet-subtle: "#f7f9fc"
  carbon-ink: "#181a1d"
  graphite-body: "#2c3138"
  slate-muted: "#56606d"
  hairline-rule: "#cfd6df"
  caliper-rule-strong: "#adb7c5"
typography:
  display:
    fontFamily: "IBM Plex Sans, Helvetica Neue, Arial, sans-serif"
    fontSize: "1.04rem"
    fontWeight: 700
    lineHeight: 1.25
    letterSpacing: "-0.015em"
  headline:
    fontFamily: "IBM Plex Sans, Helvetica Neue, Arial, sans-serif"
    fontSize: "0.9rem"
    fontWeight: 600
    lineHeight: 1.3
    letterSpacing: "-0.01em"
  title:
    fontFamily: "IBM Plex Sans, Helvetica Neue, Arial, sans-serif"
    fontSize: "0.88rem"
    fontWeight: 600
    lineHeight: 1.3
    letterSpacing: "-0.01em"
  body:
    fontFamily: "IBM Plex Sans, Helvetica Neue, Arial, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.42
  label:
    fontFamily: "IBM Plex Mono, Consolas, monospace"
    fontSize: "0.75rem"
    fontWeight: 600
    lineHeight: 1.3
rounded:
  control: "2px"
  sheet: "3px"
  pill: "999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "24px"
components:
  button-primary:
    backgroundColor: "{colors.calibrated-cobalt}"
    textColor: "{colors.inspection-sheet}"
    rounded: "{rounded.control}"
    padding: "7px 12px"
  button-primary-hover:
    backgroundColor: "{colors.calibrated-cobalt-deep}"
    textColor: "{colors.inspection-sheet}"
  button-ink:
    backgroundColor: "{colors.carbon-ink}"
    textColor: "{colors.inspection-sheet}"
    rounded: "{rounded.control}"
    padding: "7px 12px"
  button-secondary:
    backgroundColor: "{colors.inspection-sheet}"
    textColor: "{colors.carbon-ink}"
    rounded: "{rounded.control}"
    padding: "7px 12px"
  sheet:
    backgroundColor: "{colors.inspection-sheet}"
    textColor: "{colors.graphite-body}"
    rounded: "{rounded.sheet}"
    padding: "12px 16px"
  input-numeric:
    backgroundColor: "{colors.sheet-subtle}"
    textColor: "{colors.carbon-ink}"
    rounded: "{rounded.control}"
    padding: "5px 8px"
  badge-pass:
    backgroundColor: "{colors.verified-emerald-wash}"
    textColor: "{colors.verified-emerald}"
    rounded: "{rounded.control}"
    padding: "2px 7px"
  badge-warn:
    backgroundColor: "{colors.caution-ochre-wash}"
    textColor: "{colors.caution-ochre}"
    rounded: "{rounded.control}"
    padding: "2px 7px"
  badge-fail:
    backgroundColor: "{colors.bind-vermilion-wash}"
    textColor: "{colors.bind-vermilion}"
    rounded: "{rounded.control}"
    padding: "2px 7px"
---

# Design System: Spider Forge

## Overview

**Creative North Star: "Swiss Metrology Lab Sheet"**

Spider Forge is built for hardware makers working at a daylight desk beside digital calipers, steel scales, and a 3D slicer. Every visual choice treats the browser window as an inspection certificate rather than a dark-mode developer console: cool drafting paper (`#f1f3f6`) recedes behind crisp white sheets (`#ffffff`) divided by `1px` architectural hairlines (`#cfd6df`), anchoring attention on signed tolerance math, deterministic CAD gates, and verified physical fit progression.

Density is calibrated for rapid engineering scanning without simultaneous-panel clutter. The 4-stage verification loop (`Measure & Plan` -> `Build Coupons` -> `Record Physical Fit` -> `Promote Full Part`) sits permanently beneath a dark carbon-ink utility bar, while secondary build and trial ledgers move into a dedicated view. Every measurement, uncertainty, and clearance interval stays explicit and tabular—never compressed into decorative gradients, blurred glass, or opaque tight/loose sliders.

**Key Characteristics:**
- Daylight cool drafting ground with pure white `1px`-ruled inspection sheets and zero drop shadows.
- Self-hosted offline `IBM Plex Sans` paired with tabular `IBM Plex Mono` across HTML, SVG charts, and 3D canvas readouts.
- Strict color discipline: calibrated cobalt for the single primary build action; emerald, ochre, and vermilion reserved strictly for deterministic gate and readiness states.
- Crisp `2px–3px` architectural radii that echo drafted engineering drawings rather than soft SaaS cards.

## Colors

A restrained high-contrast daylight palette where hue carries semantic weight and neutral drafting surfaces never compete with dimensional data.

### Primary
- **Calibrated Cobalt** (`#1d4ed8`, hover `#1e40af`, tint `#edf2fa`): Reserved for the primary build/compilation action, active camera presets, focus rings, and explicit clearance sign-rule callouts.

### Secondary
- **Verified Emerald** (`#0f7b47`, wash `#e8f5ee`, rule `#9bd3b5`): Reserved strictly for passing CAD gates, watertight mesh status, target clearance bands, completed workflow stages, and `READY` states.
- **Caution Ochre** (`#9a4708`, wash `#fef4e6`, rule `#f0c27b`): Reserved strictly for worst-case binding risk (`COUPON_REQUIRED`), attention stages, and geometric adjustment notices.

### Tertiary
- **Bind Vermilion** (`#b91c1c`, wash `#fdecec`, rule `#f2b4b4`): Reserved strictly for the `0.00 mm` bind threshold, negative interference zones, blocked plans, and failed CAD gates.

### Neutral
- **Drafting Paper** (`#f1f3f6`): Cool neutral workspace canvas behind all inspection sheets.
- **Inspection Sheet** (`#ffffff`): Primary surface for every parameter rail, clearance gauge, 3D plate, and verification certificate.
- **Sheet Tint / Subtle** (`#e7ecf2` / `#f7f9fc`): Segmented control tracks, input fills, table headers, and metric chips.
- **Carbon Ink / Graphite Body / Slate Muted** (`#181a1d` / `#2c3138` / `#56606d`): Dark utility bar ground, primary headings, body text, secondary actions, and metadata labels.
- **Hairline Rule / Caliper Rule Strong** (`#cfd6df` / `#adb7c5`): `1px` sheet dividers, table borders, and form input strokes.

### Named Rules
**The Semantic Ink Rule.** Emerald, ochre, and vermilion are never decorative; they appear only on deterministic gate outcomes, clearance risk intervals, and workflow readiness states.

**The Single Cobalt Action Rule.** Keep at most one solid Calibrated Cobalt button active in the workspace rail (`Build & Gate Coupons`); secondary commitment actions (`Save Physical Observation`) use Carbon Ink (`#181a1d`) so primary actions never compete.

## Typography

**Display & Body Font:** `IBM Plex Sans` (self-hosted `.woff2` weights `400`, `500`, `600`, `700`; fallback `"Helvetica Neue", Arial, sans-serif`)
**Label & Numeric Font:** `IBM Plex Mono` (self-hosted `.woff2` weights `400`, `500`, `600`; fallback `Consolas, monospace`)

**Character:** Precision industrial neo-grotesk paired with technical monospace, shipped 100% offline under `static/fonts/` with zero external CDN requests.

### Hierarchy
- **Display / Stage Heading** (`700`, `1.04rem`, `1.25` line-height, `-0.015em`): Active part title and build ID on the readiness header.
- **Headline / Sheet Title** (`600`, `0.9rem`, `1.3` line-height, `-0.01em`): Inspection sheet headers (`Signed Clearance Band`, `3D Inspection Plate`, `Pre-Print Verification Certificate`).
- **Title / Rail Heading** (`600`, `0.88rem`, `1.3` line-height): Parameter rail section titles and stage titles (`0.84rem`).
- **Body** (`400`, `15px` root / `0.83rem` guidance prose, `1.42` line-height, max `72ch`): Engineering guidance, checklists, and alert text.
- **Label / Metrology Data** (`500–600`, `0.72rem–0.82rem`, `IBM Plex Mono`, `font-variant-numeric: tabular-nums`): Numeric inputs, uncertainty `±u` pairs, SVG axis ticks, `[C_min, C_max]` bounds, canvas scale bars, and gate-certificate cells.

### Named Rules
**The Tabular Millimeter Rule.** Every physical dimension, tolerance bound, bounding box, and build identifier uses `IBM Plex Mono` with `font-variant-numeric: tabular-nums` so columns align vertically to the decimal point.

## Layout

The workbench uses a centered `1480px` max-width container topped by a full-bleed `48px` Carbon Ink utility bar and a horizontal 4-stage workflow stepper (`padding: 7px 24px`). Below the stepper, desktop (`> 1024px`) divides into a two-column grid (`368px` fixed parameter/trial rail on the left spanning rows `1 / span 10`, paired with a `minmax(0, 1fr)` inspection stage on the right with `12px` vertical and `18px` horizontal gaps).

Below `1024px`, the grid collapses into a single flex column ordered for mobile triage: Readiness Header (`order: 1`), Signed Clearance Band (`order: 2`), Parameter Rail (`order: 3`), 3D Inspection Plate (`order: 4`), and Pre-Print Verification Certificate (`order: 5`), while the 4-stage workflow rail switches to an unclipped `2×2` grid. Below `640px`, the printer profile pill wraps into a full-width compact bar beneath the top utility row, and verification certificate rows stack into key-value metrology blocks so zero tokens clip or wrap mid-word.

## Elevation & Depth

Spider Forge is strictly flat and uses tonal contrast plus `1px` architectural hairlines (`#cfd6df`) rather than drop shadows. Pure white sheets (`#ffffff`) step forward from the cool drafting ground (`#f1f3f6`), while recessed technical surfaces—segmented tracks, input fields, and metric chips—step inward via Sheet Subtle (`#f7f9fc`) and Sheet Tint (`#e7ecf2`).

### Named Rules
**The Zero-Shadow Sheet Rule.** Never add `box-shadow` elevation or glassmorphism blur to sheets, cards, or popovers; establish hierarchy strictly through `1px` hairline borders and surface value contrast.

## Shapes

Sharp architectural corner radii reinforce the drafting-sheet metaphor: `3px` (`--radius-sheet`) on primary inspection sheets, the parameter rail, segmented tracks, and workflow steps; `2px` (`--radius-control`) on buttons, numeric inputs, badges, metric chips, notices, and the 3D canvas frame. Only numeric step counters and nav counts use full pill circles (`999px`) to separate ordinal markers from rectangular controls.

## Components

Every component favors tactile precision, clear state feedback, and zero ornamental noise.

### Buttons
- **Shape:** Crisp architectural rectangle (`2px` radius).
- **Primary:** Calibrated Cobalt (`#1d4ed8`) fill, white text, `7px 12px` padding; deepens to `#1e40af` on hover.
- **Ink (Secondary Commitment):** Carbon Ink (`#181a1d`) fill, white text; shifts to `#2c3138` on hover (`Save Physical Observation`).
- **Secondary:** White fill (`#ffffff`), Carbon Ink text, `1px` `#adb7c5` border; shifts to `#e7ecf2` on hover.
- **Tiny / Camera Preset:** `4px 9px` padding in `IBM Plex Mono` (`0.74rem`); active preset highlights with Cobalt Wash (`#edf2fa`), `1px` `#1d4ed8` border, and `#1d4ed8` text.

### Badges & Chips
- **Status Badges:** `IBM Plex Mono` (`0.72rem`, `600`), `2px 7px` padding, `2px` radius, tinted background + matching `1px` semantic border (`ok` emerald, `warn` ochre, `err` vermilion, `neutral` tint).
- **Metric Chips:** `IBM Plex Mono` (`0.73rem`), `2px 7px` padding, `#f7f9fc` fill with `1px` `#cfd6df` border.

### Inspection Sheets
- **Corner Style:** Sharp drafting sheet (`3px` radius).
- **Background:** Pure white (`#ffffff`).
- **Shadow Strategy:** None; flat `1px` `#cfd6df` border over `#f1f3f6` drafting ground.
- **Internal Padding:** `12px 16px` desktop (`7px 10px` below `640px`).

### Inputs & Selects
- **Style:** `1px` `#adb7c5` stroke, `#f7f9fc` background, `2px` radius, `5px 8px` padding (`26px` right padding on `<select>`), `IBM Plex Mono` tabular numerals.
- **Focus:** Shifts background to `#ffffff`, border to `#1d4ed8`, and displays a `2px` `#1d4ed8` `:focus-visible` outline (`2px` offset).

### Navigation & Workflow Stepper
- **Top Utility Bar:** `48px` Carbon Ink (`#181a1d`) bar holding brand mark, `Workbench` / `Fit History & Trials` view toggle with count badge, and monospace active printer profile readout.
- **4-Stage Workflow Rail:** Full-width white band under the topbar; completed stages fill their circular index in Verified Emerald (`#0f7b47`), active stages highlight in Cobalt Wash (`#edf2fa`), and stages requiring physical bench action highlight in Caution Ochre (`#fef4e6`).

### Signed Clearance Band Gauge (Signature Component)
- Inline responsive SVG plotting every coupon variant's signed worst-case interval `[C_min, C_max]` and nominal marker against a dashed vermilion `0.00 mm` bind threshold, shaded interference zone (`#fdecec`), and target clearance band (`#eef8f2`). Never collapses signed bounds into a scalar tightness slider.

### 3D Inspection Plate (Signature Component)
- HiDPI offline binary-STL `<canvas>` over `#f8fafc` with a drafted orthographic reference grid, center datum crosshair, corner registration ticks, bottom-left XYZ triad, calibrated real-millimeter scale bar, and `260ms` cubic ease-out camera preset transitions (`Iso`, `Top`, `Front`, `Reset`, respecting `prefers-reduced-motion`).

## Do's and Don'ts

### Do:
- **Do** separate `CAD Gates` from `Fit Readiness` visually at all times so a passing mesh check never implies verified physical fit.
- **Do** self-host all font assets (`IBM Plex Sans`, `IBM Plex Mono`) under `static/fonts/` to guarantee 100% offline reliability.
- **Do** use `IBM Plex Mono` with `tabular-nums` for every millimeter value, tolerance interval, bounding box, and certificate check.
- **Do** construct all dynamic DOM and SVG elements strictly with `createElement`, `createElementNS`, `textContent`, and `replaceChildren`.

### Don't:
- **Don't** fall back to warm cream (`#f5f3ee`) grounds, dark-slate dev dashboards, drop shadows, or `10px+` rounded SaaS cards.
- **Don't** hide signed clearance direction behind a generic tight/standard/loose slider or duplicate warning text verbatim across stacked banners.
- **Don't** use `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, or external CDN links anywhere in `static/`.
- **Don't** hide critical calibration context (active printer profile, clearance metrics, or workflow stages) with `display: none` on mobile viewports.
