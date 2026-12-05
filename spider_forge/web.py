"""Minimal local FastAPI workbench for Spider Forge.

Serves a static single-page UI (zero CDN scripts, zero innerHTML) for:
  - Explicit signed clearance planning (cradle_shim and d_shaft_knob)
  - Gated coupon & full-part building with interactive 3D STL preview
  - One-click downloads of .stl, .step, and manifest.json (strictly allowlisted)
  - Physical print-trial logging, unified coupon promotion, and trial-report view
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError

from spider_forge.config import REPO_ROOT, default_printer_profile, load_contract
from spider_forge.db import (
    connect,
    get_part_build,
    get_print_trial,
    list_print_trials,
    paired_trial_report,
    record_print_trial,
    save_part_build,
)
from spider_forge.schemas import (
    ArtifactRole,
    BuildManifest,
    CradleShimInput,
    DShaftKnobInput,
    PrintTrialRecord,
    TrialVerdict,
    derive_trial_verdict,
    upgrade_manifest_dict,
)
from spider_forge.templates.cradle_shim import (
    build_cradle_shim_bundle,
    build_full_shim_from_trial,
)
from spider_forge.templates.d_shaft_knob import (
    build_d_shaft_knob_bundle,
    build_full_knob_from_trial,
)
from spider_forge.tolerance import plan_cradle_shim, plan_d_shaft_knob

STATIC_DIR = REPO_ROOT / "static"
BUILD_ID_RE = re.compile(r"^bld_[a-f0-9]{12}$")


class ShimBuildRequest(CradleShimInput):
    coupons_only: bool = True


class KnobBuildRequest(DShaftKnobInput):
    coupons_only: bool = True


class TrialCreateRequest(BaseModel):
    part_build_id: str
    artifact_role: ArtifactRole
    variant_label: str
    printer_profile_id: str | None = None
    material: str | None = None
    print_orientation: str | None = None
    slicer_profile: str | None = None
    slicer_estimate_seconds: int | None = Field(default=None, ge=0)
    seats_fully: bool
    play_removed: bool
    removable_by_hand: bool
    verdict: TrialVerdict | None = None
    verdict_override_reason: str = ""
    notes: str = ""


class PromoteRequest(BaseModel):
    trial_id: str
    printer_profile_id: str | None = None
    material: str | None = None
    print_orientation: str | None = None
    slicer_profile: str | None = None


def _media_type_for(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".stl"):
        return "application/octet-stream"
    if lower.endswith(".step") or lower.endswith(".stp"):
        return "application/step"
    if lower.endswith(".json"):
        return "application/json"
    return "application/octet-stream"


def _allowed_files_for_manifest(manifest: BuildManifest, base_dir: Path) -> dict[str, Path]:
    """Return strict `{basename: resolved_path}` allowlist contained inside `base_dir`."""
    allowed: dict[str, Path] = {}
    root = base_dir.resolve()
    manifest_dir: Path | None = None

    for art in manifest.artifacts:
        for raw_path in (art.stl_path, art.step_path):
            if not raw_path:
                continue
            p = Path(raw_path).resolve()
            if p.is_file() and p.is_relative_to(root):
                allowed[p.name] = p
                if manifest_dir is None:
                    manifest_dir = p.parent

    if manifest_dir is not None:
        mp = (manifest_dir / "manifest.json").resolve()
        if mp.is_file() and mp.is_relative_to(root):
            allowed["manifest.json"] = mp

    return allowed


def _serialize_build_for_ui(manifest: BuildManifest, base_dir: Path) -> dict:
    allowed = _allowed_files_for_manifest(manifest, base_dir)
    data = manifest.model_dump(mode="json")
    for art in data["artifacts"]:
        stl_name = Path(art["stl_path"]).name
        art["stl_url"] = (
            f"/api/artifacts/{manifest.build_id}/{stl_name}" if stl_name in allowed else None
        )
        if art.get("step_path"):
            step_name = Path(art["step_path"]).name
            art["step_url"] = (
                f"/api/artifacts/{manifest.build_id}/{step_name}" if step_name in allowed else None
            )
        else:
            art["step_url"] = None
    data["manifest_url"] = (
        f"/api/artifacts/{manifest.build_id}/manifest.json"
        if "manifest.json" in allowed
        else None
    )
    return data


def create_app(data_dir: str | Path | None = None) -> FastAPI:
    """Create an isolated local FastAPI workbench instance rooted at `data_dir`."""
    resolved_dir = Path(
        data_dir
        or os.environ.get("SPIDER_FORGE_DATA_DIR")
        or (REPO_ROOT / "exports" / "workbench")
    ).resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    db_path = resolved_dir / "forge.db"
    builds_dir = resolved_dir / "builds"
    builds_dir.mkdir(parents=True, exist_ok=True)

    app = FastAPI(title="Spider Forge Local Workbench", version="0.2.0")

    # Static assets — each file explicitly routed
    @app.get("/", include_in_schema=False)
    def serve_index():
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    @app.get("/static/app.js", include_in_schema=False)
    def serve_js():
        return FileResponse(STATIC_DIR / "app.js", media_type="application/javascript")

    @app.get("/static/style.css", include_in_schema=False)
    def serve_css():
        return FileResponse(STATIC_DIR / "style.css", media_type="text/css")

    @app.get("/api/state")
    def get_state():
        policy = load_contract()
        profile = default_printer_profile(policy)
        conn = connect(db_path)
        try:
            rows = conn.execute(
                "SELECT manifest_json FROM part_builds ORDER BY created_at DESC, rowid DESC LIMIT 25"
            ).fetchall()
            builds = [
                _serialize_build_for_ui(
                    BuildManifest.model_validate(upgrade_manifest_dict(json.loads(r["manifest_json"]))),
                    resolved_dir,
                )
                for r in rows
            ]
            trials = [t.model_dump(mode="json") for t in list_print_trials(conn)]
            report = paired_trial_report(conn)
        finally:
            conn.close()
        return {
            "printer_profile": profile.model_dump(mode="json"),
            "builds": builds,
            "trials": trials,
            "trial_report": report,
        }

    @app.post("/api/plan/shim")
    def api_plan_shim(req: CradleShimInput):
        policy = load_contract()
        profile = default_printer_profile(policy)
        plan = plan_cradle_shim(req, profile, policy)
        return JSONResponse(plan.model_dump(mode="json"))

    @app.post("/api/build/shim")
    def api_build_shim(req: ShimBuildRequest):
        policy = load_contract()
        profile = default_printer_profile(policy)
        out_dir = builds_dir / f"run_{uuid.uuid4().hex[:10]}"
        inputs = CradleShimInput.model_validate(req.model_dump(exclude={"coupons_only"}))
        try:
            manifest = build_cradle_shim_bundle(
                inputs,
                profile,
                policy,
                out_dir,
                coupons_only=req.coupons_only,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        conn = connect(db_path)
        try:
            save_part_build(conn, manifest)
        finally:
            conn.close()
        return JSONResponse(_serialize_build_for_ui(manifest, resolved_dir))

    @app.post("/api/plan/knob")
    def api_plan_knob(req: DShaftKnobInput):
        policy = load_contract()
        profile = default_printer_profile(policy)
        plan = plan_d_shaft_knob(req, profile, policy)
        return JSONResponse(plan.model_dump(mode="json"))

    @app.post("/api/build/knob")
    def api_build_knob(req: KnobBuildRequest):
        policy = load_contract()
        profile = default_printer_profile(policy)
        out_dir = builds_dir / f"run_{uuid.uuid4().hex[:10]}"
        inputs = DShaftKnobInput.model_validate(req.model_dump(exclude={"coupons_only"}))
        try:
            manifest = build_d_shaft_knob_bundle(
                inputs,
                profile,
                policy,
                out_dir,
                coupons_only=req.coupons_only,
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        conn = connect(db_path)
        try:
            save_part_build(conn, manifest)
        finally:
            conn.close()
        return JSONResponse(_serialize_build_for_ui(manifest, resolved_dir))

    @app.post("/api/trials")
    def api_record_trial(req: TrialCreateRequest):
        policy = load_contract()
        profile = default_printer_profile(policy)
        verdict = req.verdict or derive_trial_verdict(
            seats_fully=req.seats_fully,
            play_removed=req.play_removed,
            removable_by_hand=req.removable_by_hand,
        )
        conn = connect(db_path)
        try:
            source_manifest = get_part_build(conn, req.part_build_id)
            orientation = req.print_orientation or (
                source_manifest.intended_print_orientation
                if source_manifest is not None
                else "flat_front"
            )
            trial = PrintTrialRecord(
                id=f"trl_{uuid.uuid4().hex[:12]}",
                part_build_id=req.part_build_id,
                artifact_role=req.artifact_role,
                variant_label=req.variant_label,
                printer_profile_id=req.printer_profile_id or profile.id,
                material=req.material or profile.material,
                print_orientation=orientation,
                slicer_profile=req.slicer_profile or profile.slicer_profile,
                slicer_estimate_seconds=req.slicer_estimate_seconds,
                seats_fully=req.seats_fully,
                play_removed=req.play_removed,
                removable_by_hand=req.removable_by_hand,
                verdict=verdict,
                verdict_override_reason=req.verdict_override_reason,
                notes=req.notes,
            )
            record_print_trial(conn, trial)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            conn.close()
        return JSONResponse(trial.model_dump(mode="json"))

    @app.post("/api/promote")
    def api_promote_coupon(req: PromoteRequest):
        policy = load_contract()
        out_dir = builds_dir / f"run_{uuid.uuid4().hex[:10]}"
        conn = connect(db_path)
        try:
            trial = get_print_trial(conn, req.trial_id)
            if trial is None:
                raise ValueError(f"Print trial '{req.trial_id}' not found.")
            source_manifest = get_part_build(conn, trial.part_build_id)
            if source_manifest is None:
                raise ValueError(f"Source build '{trial.part_build_id}' not found.")

            intended_profile = None
            if any(
                x is not None
                for x in (req.printer_profile_id, req.material, req.slicer_profile)
            ):
                base = source_manifest.printer_profile
                updates = {}
                if req.printer_profile_id is not None:
                    updates["id"] = req.printer_profile_id
                if req.material is not None:
                    updates["material"] = req.material
                if req.slicer_profile is not None:
                    updates["slicer_profile"] = req.slicer_profile
                intended_profile = base.model_copy(update=updates)

            if source_manifest.template_name == "d_shaft_knob":
                manifest = build_full_knob_from_trial(
                    conn,
                    trial_id=req.trial_id,
                    out_dir=out_dir,
                    policy=policy,
                    intended_profile=intended_profile,
                    intended_orientation=req.print_orientation,
                )
            else:
                manifest = build_full_shim_from_trial(
                    conn,
                    trial_id=req.trial_id,
                    out_dir=out_dir,
                    policy=policy,
                    intended_profile=intended_profile,
                    intended_orientation=req.print_orientation,
                )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            conn.close()
        return JSONResponse(_serialize_build_for_ui(manifest, resolved_dir))

    @app.get("/api/artifacts/{build_id}/{filename}")
    def api_download_artifact(build_id: str, filename: str):
        if BUILD_ID_RE.fullmatch(build_id) is None:
            raise HTTPException(status_code=400, detail="Invalid build_id format.")
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename.")

        conn = connect(db_path)
        try:
            manifest = get_part_build(conn, build_id)
        finally:
            conn.close()
        if manifest is None:
            raise HTTPException(status_code=404, detail="Build not found.")

        allowed = _allowed_files_for_manifest(manifest, resolved_dir)
        target = allowed.get(filename)
        if target is None:
            raise HTTPException(status_code=404, detail="Artifact file not found for build.")
        return FileResponse(target, media_type=_media_type_for(filename), filename=filename)

    return app


app = create_app()
