# Spider Forge Architecture

## Pipeline (Weekend 1 — Deterministic Core)

```mermaid
flowchart TD
  M["Measured Hardware Inputs / Compatibility Passport SQLite"] --> R["4-Way Deterministic Router (router.py)"]
  R -->|OUT_OF_SCOPE| OOS["Refuse with plain-language reason"]
  R -->|UNSUPPORTED_GEOMETRY| LOG["Log to SQLite unsupported_requests"]
  R -->|MISSING_EVIDENCE| ASK["Return exact follow-up measurement questions"]
  R -->|TEMPLATE_MATCH| TOL["Signed Interface Clearance Engine (tolerance.py)"]
  TOL -->|Binding or Thin-Wall Block| BLOCK["Block build with worst-case bounds"]
  TOL -->|Valid| TPL["Parametric Template (templates/cradle_shim.py)"]
  TPL --> ART["Export full part + claim-backed coupon (.stl, .step, manifest.json)"]
  ART --> GATE["Pre-Print Gate (cad_gate.py): Feature checks + Reconciled Wall + Mesh checks"]
  GATE --> DB["SQLite Passport (part_builds + separate coupon/full print_trials)"]
```

## Control vs. Execution

- **Deterministic hot path:** Routing, signed clearance math, template geometry generation, feature checks, and mesh gating run 100% locally and offline with zero LLM calls.
- **Future multimodal intake (Phase 0 / Weekend 2):** An LLM intake adapter will produce candidate dimensions tagged with source evidence; it feeds into `router.py` and `tolerance.py`, never bypassing `MISSING_EVIDENCE` abstention or deterministic clearance bounds.
- **Visual render critique:** Strictly advisory; cannot override a failing feature check or mesh gate.
- **Tier-2 Python synthesis:** Disabled until `unsupported_requests` data justifies it and an OS-enforced sandbox exists.

## Signed Clearance Math (`cradle_shim`)

Given:
- Cradle inner opening $D \pm u_D$ (`total` dimension, mm)
- Device + case thickness $T \pm u_T$ (`total` dimension, mm)
- Printer dimensional uncertainty $u_{\text{print}}$ (`total` thickness tolerance on printed shim, mm)
- Desired remaining clearance band $[c_{\text{min\_safe}}, c_{\text{target}}, c_{\text{max\_play}}]$ (all total gap remaining after inserting device + shim, mm)

Equations:
- Nominal gap: $G_{\text{nom}} = D - T$
- Smallest plausible gap: $G_{\min} = (D - u_D) - (T + u_T)$
- Largest plausible gap: $G_{\max} = (D + u_D) - (T - u_T)$
- Nominal shim thickness: $S_{\text{nom}} = G_{\text{nom}} - c_{\text{target}}$
- Remaining clearance for any candidate shim thickness $S$:
  - Nominal: $C_{\text{nom}} = G_{\text{nom}} - S$
  - Worst-case tightest (smallest gap vs. thickest printed shim): $C_{\min} = G_{\min} - (S + u_{\text{print}})$
  - Worst-case loosest (largest gap vs. thinnest printed shim): $C_{\max} = G_{\max} - (S - u_{\text{print}})$

Coupon variants express explicit signed shim-thickness deltas (e.g. `0.0 mm`, `-0.2 mm`, `-0.4 mm`), which correspond to `0.0 mm`, `+0.2 mm`, and `+0.4 mm` of additional remaining clearance.

## Shared SQLite Schema (`spider_forge/db.py`)

Reuses Compatibility Passport's exact tables:
- `objects`
- `evidence`
- `configurations`
- `listings`
- `meta`

Adds Spider Forge tables:
- `printer_profiles`: calibrated printer + nozzle + material + slicer profile + `u_print_mm` + `min_wall_mm`
- `part_builds`: template name/version, manifest JSON, clearance report JSON, gate report JSON, artifact paths, linked `evidence_ids_json`
- `print_trials`: separate records for `artifact_role = 'coupon'` and `artifact_role = 'full_part'`, recording orientation, slicer estimate, and physical fit criteria (`seats_fully`, `play_removed`, `removable_by_hand`)
- `unsupported_requests`: logged template misses to guide future template investment
