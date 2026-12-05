## Agent conventions

### Issue tracker

Local working notes, specs, and design issues live under `.scratch/<feature-slug>/` (gitignored if under `.local/`).

### Domain docs

Single-context: architecture decisions live in `docs/adr/` and the reconciled roadmap lives in `docs/PLAN.md`.

### Frozen seams

- `spider_forge/schemas.py` and `contract.json` are frozen seams. Change them deliberately and in one place, never as an incidental side effect.
- `spider_forge/tolerance.py` and `spider_forge/router.py` are pure deterministic modules (no I/O, no LLM calls).
- Every exported CAD artifact must be accompanied by its regenerable `manifest.json` and pass `spider_forge/cad_gate.py`.
