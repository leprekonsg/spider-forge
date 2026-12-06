"""Minimal local FastAPI workbench for Spider Forge.

Serves a static single-page UI (zero CDN scripts, zero innerHTML) for:
  - Explicit signed clearance planning (cradle_shim and d_shaft_knob)
  - Gated coupon & full-part building with interactive 3D STL preview
  - One-click downloads of .stl, .step, and manifest.json (strictly allowlisted)
  - Physical print-trial logging, unified coupon promotion, and trial-report view
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from spider_forge.config import (
    REPO_ROOT,
    decide_model,
    default_printer_profile,
    extract_model,
    gemini_api_key,
    judge_model,
    load_contract,
    maybe_load_local_env,
    offline_replay,
    thinking_extract,
    thinking_judge,
)
from spider_forge.db import (
    connect,
    get_intake_session,
    get_part_build,
    get_print_trial,
    get_printer_profile,
    list_print_trials,
    list_printer_profiles,
    list_unsupported_requests,
    log_unsupported_request,
    paired_trial_report,
    record_measurement_evidence,
    record_print_trial,
    save_intake_session,
    save_part_build,
    update_part_build_manifest,
    upsert_printer_profile,
)
from spider_forge.decision_gate import PhotoPreGateResult, run_photo_pre_gate
from spider_forge.intake import (
    MAX_PHOTO_UPLOAD_BYTES,
    PhotoIntakeExtract,
    PhotoUploadError,
    _redact_secrets,
    advance_intake_session,
    extract_from_photo_bytes,
    extract_intake_turn,
    gate_intake_extract,
)
from spider_forge.spec_lookup import (
    SpecLookupResult,
    lookup_manufacturer_specs,
    record_manufacturer_specs,
)
from spider_forge.virtual_judge import judge_artifact, stream_judge_artifact
from spider_forge.router import route_request
from spider_forge.schemas import (
    ArtifactRole,
    BuildManifest,
    CradleShimInput,
    DShaftKnobInput,
    PartRequest,
    PrintTrialRecord,
    PrinterProfile,
    RouteDecision,
    TrialVerdict,
    VisualCritiqueNote,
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
FONTS_DIR = STATIC_DIR / "fonts"
SAMPLE_PHOTO_REPLAY_PATH = REPO_ROOT / "benchmarks" / "sample_photo_replay.json"
BUILD_ID_RE = re.compile(r"^bld_[a-f0-9]{12}$")
FONT_FILE_RE = re.compile(r"^[a-z0-9-]+\.woff2$")
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
MAX_BASE64_CHARS = ((MAX_PHOTO_UPLOAD_BYTES + 2) // 3) * 4 + 64


class ShimPlanRequest(CradleShimInput):
    printer_profile_id: str | None = None


class ShimBuildRequest(CradleShimInput):
    coupons_only: bool = True
    printer_profile_id: str | None = None


class KnobPlanRequest(DShaftKnobInput):
    printer_profile_id: str | None = None


class KnobBuildRequest(DShaftKnobInput):
    coupons_only: bool = True
    printer_profile_id: str | None = None


class RouteWebRequest(BaseModel):
    description: str = ""
    part_type: str | None = None
    charging_required: bool = False
    measurements: dict[str, float] = Field(default_factory=dict)


class IntakeWebRequest(BaseModel):
    description: str = ""
    part_type: str | None = None
    charging_required: bool = False
    image_base64: str | None = None
    image_mime_type: str | None = None
    replay_extract: PhotoIntakeExtract | None = None
    use_sample_replay: bool = False
    followup_answers: dict[str, float] = Field(default_factory=dict)
    session_id: str | None = None
    start_session: bool = False
    hardware_query: str | None = None
    enable_code_execution: bool = False
    run_pre_gate: bool = False


class SpecLookupRequest(BaseModel):
    hardware_query: str
    part_type: str | None = None
    model: str | None = None
    replay_payload: dict | None = None


class PrinterProfileRequest(BaseModel):
    id: str
    name: str
    nozzle_diameter_mm: float = Field(gt=0, le=2.0)
    min_wall_perimeters: int = Field(default=3, ge=1, le=12)
    min_wall_mm: float = Field(default=1.2, gt=0, le=10.0)
    u_print_mm: float = Field(default=0.2, ge=0.0, le=2.0)
    material: str = Field(default="PLA", min_length=1, max_length=40)
    slicer_profile: str = Field(default="0.20mm_standard", min_length=1, max_length=64)
    layer_height_mm: float = Field(default=0.2, gt=0, le=1.2)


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


class JudgeBuildRequest(BaseModel):
    artifact_label: str | None = None
    offline: bool = False


def _media_type_for(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".stl"):
        return "application/octet-stream"
    if lower.endswith(".step") or lower.endswith(".stp"):
        return "application/step"
    if lower.endswith(".json"):
        return "application/json"
    if lower.endswith(".png"):
        return "image/png"
    return "application/octet-stream"


def _allowed_files_for_manifest(manifest: BuildManifest, base_dir: Path) -> dict[str, Path]:
    """Return strict `{basename: resolved_path}` allowlist contained inside `base_dir`."""
    allowed: dict[str, Path] = {}
    root = base_dir.resolve()
    manifest_dir: Path | None = None

    for art in manifest.artifacts:
        plate_path = (
            art.gate_report.visual_critique.render_plate_path
            if art.gate_report.visual_critique is not None
            else None
        )
        candidate_plate = (
            str(Path(art.stl_path).with_name(f"{Path(art.stl_path).stem}_plate.png"))
            if art.stl_path
            else None
        )
        for raw_path in (art.stl_path, art.step_path, plate_path, candidate_plate):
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
        vc = (art.get("gate_report") or {}).get("visual_critique")
        plate_path = vc.get("render_plate_path") if isinstance(vc, dict) else None
        if plate_path:
            plate_name = Path(plate_path).name
            art["render_plate_url"] = (
                f"/api/artifacts/{manifest.build_id}/{plate_name}" if plate_name in allowed else None
            )
        else:
            art["render_plate_url"] = None
    data["manifest_url"] = (
        f"/api/artifacts/{manifest.build_id}/manifest.json"
        if "manifest.json" in allowed
        else None
    )
    return data


def create_app(data_dir: str | Path | None = None) -> FastAPI:
    """Create an isolated local FastAPI workbench instance rooted at `data_dir`."""
    maybe_load_local_env()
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

    @app.get("/static/fonts/{filename}", include_in_schema=False)
    def serve_font(filename: str):
        if FONT_FILE_RE.fullmatch(filename) is None:
            raise HTTPException(status_code=404, detail="Font not found.")
        target = (FONTS_DIR / filename).resolve()
        if not target.is_file() or not target.is_relative_to(FONTS_DIR.resolve()):
            raise HTTPException(status_code=404, detail="Font not found.")
        return FileResponse(target, media_type="font/woff2")

    def _resolve_profile(conn, policy: dict, profile_id: str | None) -> PrinterProfile:
        default_prof = default_printer_profile(policy)
        if not profile_id or profile_id == default_prof.id:
            if get_printer_profile(conn, default_prof.id) is None:
                upsert_printer_profile(conn, default_prof)
            return get_printer_profile(conn, default_prof.id) or default_prof
        found = get_printer_profile(conn, profile_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"Printer profile '{profile_id}' not found.")
        return found

    def _serialize_profile(p: PrinterProfile) -> dict:
        data = p.model_dump(mode="json")
        data["effective_min_wall_mm"] = round(p.effective_min_wall_mm, 6)
        return data

    @app.get("/api/health")
    def api_health():
        return {
            "ok": True,
            "live_intake_configured": bool(gemini_api_key()) and not offline_replay(),
            "offline_replay": offline_replay(),
            "extract_model": extract_model(),
            "thinking_level": thinking_extract(),
            "decide_model": decide_model(),
            "judge_model": judge_model(),
            "judge_thinking_level": thinking_judge(),
        }

    @app.get("/api/state")
    def get_state():
        policy = load_contract()
        default_prof = default_printer_profile(policy)
        conn = connect(db_path)
        try:
            profiles = list_printer_profiles(conn, default_profile=default_prof)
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
            unsupported = list_unsupported_requests(conn, limit=25)
        finally:
            conn.close()
        active_prof = next((p for p in profiles if p.id == default_prof.id), profiles[0])
        return {
            "printer_profile": _serialize_profile(active_prof),
            "printer_profiles": [_serialize_profile(p) for p in profiles],
            "builds": builds,
            "trials": trials,
            "trial_report": report,
            "unsupported_requests": unsupported,
        }

    @app.get("/api/printer-profiles")
    def api_list_printer_profiles():
        policy = load_contract()
        default_prof = default_printer_profile(policy)
        conn = connect(db_path)
        try:
            profiles = list_printer_profiles(conn, default_profile=default_prof)
        finally:
            conn.close()
        return {"printer_profiles": [_serialize_profile(p) for p in profiles]}

    @app.post("/api/printer-profiles")
    def api_upsert_printer_profile(req: PrinterProfileRequest):
        clean_id = req.id.strip().lower()
        if PROFILE_ID_RE.fullmatch(clean_id) is None:
            raise HTTPException(
                status_code=400,
                detail="Profile id must match ^[a-z0-9][a-z0-9_-]{1,47}$.",
            )
        try:
            profile = PrinterProfile(
                id=clean_id,
                name=req.name.strip(),
                nozzle_diameter_mm=req.nozzle_diameter_mm,
                min_wall_perimeters=req.min_wall_perimeters,
                min_wall_mm=req.min_wall_mm,
                u_print_mm=req.u_print_mm,
                material=req.material.strip(),
                slicer_profile=req.slicer_profile.strip(),
                layer_height_mm=req.layer_height_mm,
            )
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        conn = connect(db_path)
        try:
            upsert_printer_profile(conn, profile)
        finally:
            conn.close()
        return JSONResponse(_serialize_profile(profile))

    @app.post("/api/route")
    def api_route_request(req: RouteWebRequest):
        policy = load_contract()
        part_req = PartRequest(
            description=req.description.strip(),
            part_type=req.part_type.strip() if req.part_type else None,
            measurements=dict(req.measurements),
            charging_required=req.charging_required,
        )
        decision = route_request(part_req, policy)
        logged_id: str | None = None
        if decision.should_log_unsupported:
            conn = connect(db_path)
            try:
                logged_id = log_unsupported_request(
                    conn,
                    part_type=part_req.part_type,
                    description=part_req.description or "(no description)",
                    measurements=part_req.measurements,
                    reason=decision.reason,
                )
            finally:
                conn.close()
        return JSONResponse(
            {
                "route_decision": decision.model_dump(mode="json"),
                "unsupported_request_id": logged_id,
            }
        )

    @app.post("/api/spec-lookup")
    def api_spec_lookup(req: SpecLookupRequest):
        try:
            result = lookup_manufacturer_specs(
                req.hardware_query,
                part_type=req.part_type,
                model=req.model,
                replay_payload=req.replay_payload,
            )
        except (ValueError, RuntimeError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        conn = connect(db_path)
        try:
            evidence_by_key = record_manufacturer_specs(
                conn,
                result,
                template_hint=(
                    req.part_type.strip()
                    if req.part_type and req.part_type.strip()
                    else "unspecified"
                ),
            )
        finally:
            conn.close()

        payload = result.model_dump(mode="json")
        payload["evidence_by_key"] = evidence_by_key
        payload["evidence_ids"] = list(evidence_by_key.values())
        return JSONResponse(payload)

    @app.post("/api/intake")
    def api_photo_intake(req: IntakeWebRequest):
        policy = load_contract()
        source_kind = "USER_MEASUREMENT"
        read_label = "workbench_intake"

        clean_answers: dict[str, float] = {}
        for k, v in req.followup_answers.items():
            key = k.strip()
            if not key or v <= 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Follow-up measurement '{k}' must be a positive number in mm.",
                )
            clean_answers[key] = float(v)

        img_bytes: bytes | None = None
        mime = req.image_mime_type or ""
        if req.replay_extract is None and not req.use_sample_replay and req.image_base64 is not None:
            raw_b64 = req.image_base64.strip()
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            if len(raw_b64) > MAX_BASE64_CHARS:
                raise HTTPException(
                    status_code=413,
                    detail=f"Uploaded image exceeds {MAX_PHOTO_UPLOAD_BYTES}-byte limit.",
                )
            try:
                img_bytes = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(status_code=400, detail="Invalid base64 image payload.") from exc

        existing_session: dict | None = None
        if req.session_id is not None:
            conn_check = connect(db_path)
            try:
                existing_session = get_intake_session(conn_check, req.session_id.strip())
            finally:
                conn_check.close()
            if existing_session is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Intake session '{req.session_id}' not found.",
                )

        pre_gate: PhotoPreGateResult | None = None
        if req.run_pre_gate and img_bytes is not None:
            try:
                pre_gate = run_photo_pre_gate(
                    img_bytes,
                    mime,
                    description=req.description.strip(),
                )
            except PhotoUploadError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if pre_gate.should_block_out_of_scope:
                blocked_decision = RouteDecision(
                    outcome="OUT_OF_SCOPE",
                    template_name=None,
                    reason=(
                        "Visual pre-gate flagged this part as safety-excluded or out of scope "
                        f"(safety_excluded_p={pre_gate.safety_excluded_p:.2f})."
                    ),
                    should_log_unsupported=False,
                )
                empty_extract = PhotoIntakeExtract(
                    part_type=None,
                    description=req.description.strip(),
                    charging_required=req.charging_required,
                )
                return JSONResponse(
                    {
                        "part_type": None,
                        "description": req.description.strip(),
                        "charging_required": req.charging_required,
                        "extract": empty_extract.model_dump(mode="json"),
                        "accepted_from_photo": {},
                        "accepted_measurements": {},
                        "accepted_uncertainties_mm": {},
                        "rejected_from_photo": [],
                        "rejected_candidates": [],
                        "user_followup_answers": {},
                        "followup_answers": {},
                        "accepted_from_spec": {},
                        "merged_measurements": {},
                        "merged_uncertainties_mm": {},
                        "evidence_ids": [],
                        "evidence_by_key": {},
                        "discrepancies": [],
                        "route_decision": blocked_decision.model_dump(mode="json"),
                        "unsupported_request_id": None,
                        "notes": "",
                        "session_id": existing_session["id"] if existing_session is not None else None,
                        "turn_count": existing_session["turn_count"] if existing_session is not None else 0,
                        "last_interaction_id": (
                            existing_session["last_interaction_id"]
                            if existing_session is not None
                            else None
                        ),
                        "pre_gate": pre_gate.model_dump(mode="json"),
                        "spec_lookup": None,
                    }
                )

        resolved_replay: PhotoIntakeExtract | None = None
        if req.replay_extract is not None:
            resolved_replay = req.replay_extract
            source_kind = "PHOTO_REPLAY"
            read_label = "replay_fixture"
        elif req.use_sample_replay:
            if not SAMPLE_PHOTO_REPLAY_PATH.is_file():
                raise HTTPException(status_code=404, detail="Sample photo replay fixture not found.")
            raw = json.loads(SAMPLE_PHOTO_REPLAY_PATH.read_text(encoding="utf-8"))
            resolved_replay = PhotoIntakeExtract.model_validate(raw)
            source_kind = "PHOTO_REPLAY"
            read_label = "sample_photo_replay"

        spec_lookup: SpecLookupResult | None = None
        accepted_from_spec: dict[str, float] = {}
        session_id: str | None = None
        turn_count: int | None = None
        last_interaction_id: str | None = None
        discrepancies: list[dict] = []

        if req.session_id is not None or req.start_session:
            if req.hardware_query and req.hardware_query.strip():
                lookup_part_type = (
                    (req.part_type.strip() if req.part_type and req.part_type.strip() else None)
                    or (existing_session["part_type"] if existing_session else None)
                    or (resolved_replay.part_type if resolved_replay is not None else None)
                )
                try:
                    spec_lookup = lookup_manufacturer_specs(
                        req.hardware_query.strip(),
                        part_type=lookup_part_type,
                    )
                except (ValueError, RuntimeError, TypeError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

            conn = connect(db_path)
            try:
                if req.session_id is not None:
                    existing = get_intake_session(conn, req.session_id.strip())
                    if existing is None:
                        raise HTTPException(
                            status_code=404,
                            detail=f"Intake session '{req.session_id}' not found.",
                        )
                try:
                    turn = advance_intake_session(
                        conn,
                        policy,
                        session_id=req.session_id,
                        image_bytes=img_bytes if resolved_replay is None else None,
                        image_mime=mime if (img_bytes is not None and resolved_replay is None) else None,
                        description=req.description,
                        part_type=req.part_type,
                        charging_required=True if req.charging_required else None,
                        followup_answers=clean_answers,
                        replay_extract=resolved_replay,
                        enable_code_execution=req.enable_code_execution,
                    )
                except PhotoUploadError as exc:
                    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
                except (ValueError, RuntimeError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

                extract = turn.extract
                gated = turn.gated
                merged = dict(turn.merged_measurements)
                merged_u = dict(turn.merged_uncertainties_mm)
                evidence_by_key = dict(turn.evidence_by_key)
                evidence_ids = list(turn.evidence_ids)
                discrepancies = list(turn.discrepancies)
                decision = turn.route_decision
                unsupported_id = turn.unsupported_request_id
                session_id = turn.session_id
                turn_count = turn.turn_count
                last_interaction_id = turn.last_interaction_id

                if spec_lookup is not None:
                    spec_ev = record_manufacturer_specs(
                        conn,
                        spec_lookup,
                        template_hint=extract.part_type or req.part_type or "unspecified",
                    )
                    for spec in spec_lookup.accepted_specs:
                        if spec.key not in clean_answers and spec.key not in merged:
                            accepted_from_spec[spec.key] = spec.value_mm
                            merged[spec.key] = spec.value_mm
                            merged_u[spec.key] = spec.uncertainty_mm
                            evidence_by_key[spec.key] = spec_ev[spec.key]
                    evidence_ids = list(dict.fromkeys(evidence_by_key.values()))
                    merged_req = PartRequest(
                        description=extract.description,
                        part_type=extract.part_type,
                        measurements=merged,
                        uncertainties_mm=merged_u,
                        charging_required=extract.charging_required,
                        evidence_ids=evidence_ids,
                    )
                    decision = route_request(merged_req, policy)
                    if decision.should_log_unsupported and unsupported_id is None:
                        unsupported_id = log_unsupported_request(
                            conn,
                            part_type=merged_req.part_type,
                            description=merged_req.description or "(no description)",
                            measurements=merged_req.measurements,
                            reason=decision.reason,
                        )
                    persisted = get_intake_session(conn, session_id)
                    save_intake_session(
                        conn,
                        session_id=session_id,
                        last_interaction_id=last_interaction_id,
                        model=persisted["model"] if persisted else extract_model(),
                        turn_count=turn_count,
                        part_type=extract.part_type,
                        description=extract.description,
                        charging_required=extract.charging_required,
                        accepted_measurements=merged,
                        accepted_uncertainties_mm=merged_u,
                        evidence_ids=evidence_ids,
                        evidence_by_key=evidence_by_key,
                        last_route=decision.model_dump(mode="json"),
                    )
            finally:
                conn.close()
        else:
            if resolved_replay is not None:
                extract = resolved_replay
            elif img_bytes is not None:
                prompt_text = (
                    f"Extract visible ruler-backed part dimensions and list obscured mating features. "
                    f"User description: {req.description.strip() or 'unspecified'}"
                )
                try:
                    if req.enable_code_execution:
                        extract, last_interaction_id = extract_intake_turn(
                            image_bytes=img_bytes,
                            mime_type=mime,
                            prompt=prompt_text,
                            enable_code_execution=True,
                        )
                    else:
                        extract = extract_from_photo_bytes(
                            img_bytes,
                            mime,
                            prompt=prompt_text,
                        )
                except PhotoUploadError as exc:
                    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
                except (ValueError, RuntimeError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                source_kind = "PHOTO_INTAKE"
                read_label = "gemini_photo_intake"
            else:
                extract = PhotoIntakeExtract(
                    part_type=req.part_type.strip() if req.part_type else None,
                    description=req.description.strip(),
                    charging_required=req.charging_required,
                )

            # Allow explicit UI metadata overrides without inventing dimensions
            if req.description.strip() and not extract.description.strip():
                extract = extract.model_copy(update={"description": req.description.strip()})
            if req.part_type and req.part_type.strip():
                extract = extract.model_copy(update={"part_type": req.part_type.strip()})
            if req.charging_required and not extract.charging_required:
                extract = extract.model_copy(update={"charging_required": True})

            gated = gate_intake_extract(extract, policy)
            merged = dict(gated.accepted_measurements)
            merged_u = dict(gated.accepted_uncertainties_mm)
            for k, val_mm in clean_answers.items():
                merged[k] = val_mm
                merged_u.setdefault(k, 0.2)

            if req.hardware_query and req.hardware_query.strip():
                try:
                    spec_lookup = lookup_manufacturer_specs(
                        req.hardware_query.strip(),
                        part_type=extract.part_type or req.part_type,
                    )
                except (ValueError, RuntimeError, TypeError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

            evidence_ids = []
            evidence_by_key = {}
            unsupported_id = None
            conn = connect(db_path)
            try:
                for k, val_mm in gated.accepted_measurements.items():
                    eid = record_measurement_evidence(
                        conn,
                        predicate=k,
                        dependencies={"template_hint": extract.part_type or "unspecified"},
                        value_mm=val_mm,
                        uncertainty_mm=gated.accepted_uncertainties_mm.get(k),
                        source=source_kind,
                        read_label=read_label,
                    )
                    evidence_ids.append(eid)
                    evidence_by_key[k] = eid
                if spec_lookup is not None:
                    spec_ev = record_manufacturer_specs(
                        conn,
                        spec_lookup,
                        template_hint=extract.part_type or "unspecified",
                    )
                    for spec in spec_lookup.accepted_specs:
                        if spec.key not in clean_answers and spec.key not in merged:
                            accepted_from_spec[spec.key] = spec.value_mm
                            merged[spec.key] = spec.value_mm
                            merged_u[spec.key] = spec.uncertainty_mm
                            evidence_by_key[spec.key] = spec_ev[spec.key]
                            evidence_ids.append(spec_ev[spec.key])
                for k, val_mm in clean_answers.items():
                    eid = record_measurement_evidence(
                        conn,
                        predicate=k,
                        dependencies={"template_hint": extract.part_type or "unspecified"},
                        value_mm=val_mm,
                        uncertainty_mm=merged_u.get(k),
                        source="USER_MEASUREMENT",
                        read_label="workbench_followup",
                    )
                    evidence_ids.append(eid)
                    evidence_by_key[k] = eid

                merged_req = PartRequest(
                    description=extract.description,
                    part_type=extract.part_type,
                    measurements=merged,
                    uncertainties_mm=merged_u,
                    charging_required=extract.charging_required,
                    evidence_ids=evidence_ids,
                )
                decision = route_request(merged_req, policy)
                if decision.should_log_unsupported:
                    unsupported_id = log_unsupported_request(
                        conn,
                        part_type=merged_req.part_type,
                        description=merged_req.description or "(no description)",
                        measurements=merged_req.measurements,
                        reason=decision.reason,
                    )
            finally:
                conn.close()

        return JSONResponse(
            {
                "part_type": extract.part_type,
                "description": extract.description,
                "charging_required": extract.charging_required,
                "extract": extract.model_dump(mode="json"),
                "accepted_from_photo": gated.accepted_measurements,
                "accepted_measurements": gated.accepted_measurements,
                "accepted_uncertainties_mm": gated.accepted_uncertainties_mm,
                "rejected_from_photo": [r.model_dump(mode="json") for r in gated.rejected_candidates],
                "rejected_candidates": [r.model_dump(mode="json") for r in gated.rejected_candidates],
                "user_followup_answers": clean_answers,
                "followup_answers": clean_answers,
                "accepted_from_spec": accepted_from_spec,
                "merged_measurements": merged,
                "merged_uncertainties_mm": merged_u,
                "evidence_ids": evidence_ids,
                "evidence_by_key": evidence_by_key,
                "discrepancies": discrepancies,
                "route_decision": decision.model_dump(mode="json"),
                "unsupported_request_id": unsupported_id,
                "notes": extract.notes,
                "session_id": session_id,
                "turn_count": turn_count,
                "last_interaction_id": last_interaction_id,
                "pre_gate": pre_gate.model_dump(mode="json") if pre_gate is not None else None,
                "spec_lookup": spec_lookup.model_dump(mode="json") if spec_lookup is not None else None,
            }
        )

    @app.post("/api/plan/shim")
    def api_plan_shim(req: ShimPlanRequest):
        policy = load_contract()
        conn = connect(db_path)
        try:
            profile = _resolve_profile(conn, policy, req.printer_profile_id)
        finally:
            conn.close()
        inputs = CradleShimInput.model_validate(req.model_dump(exclude={"printer_profile_id"}))
        plan = plan_cradle_shim(inputs, profile, policy)
        return JSONResponse(plan.model_dump(mode="json"))

    @app.post("/api/build/shim")
    def api_build_shim(req: ShimBuildRequest):
        policy = load_contract()
        conn = connect(db_path)
        try:
            profile = _resolve_profile(conn, policy, req.printer_profile_id)
            out_dir = builds_dir / f"run_{uuid.uuid4().hex[:10]}"
            inputs = CradleShimInput.model_validate(
                req.model_dump(exclude={"coupons_only", "printer_profile_id"})
            )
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
            save_part_build(conn, manifest)
        finally:
            conn.close()
        return JSONResponse(_serialize_build_for_ui(manifest, resolved_dir))

    @app.post("/api/plan/knob")
    def api_plan_knob(req: KnobPlanRequest):
        policy = load_contract()
        conn = connect(db_path)
        try:
            profile = _resolve_profile(conn, policy, req.printer_profile_id)
        finally:
            conn.close()
        inputs = DShaftKnobInput.model_validate(req.model_dump(exclude={"printer_profile_id"}))
        plan = plan_d_shaft_knob(inputs, profile, policy)
        return JSONResponse(plan.model_dump(mode="json"))

    @app.post("/api/build/knob")
    def api_build_knob(req: KnobBuildRequest):
        policy = load_contract()
        conn = connect(db_path)
        try:
            profile = _resolve_profile(conn, policy, req.printer_profile_id)
            out_dir = builds_dir / f"run_{uuid.uuid4().hex[:10]}"
            inputs = DShaftKnobInput.model_validate(
                req.model_dump(exclude={"coupons_only", "printer_profile_id"})
            )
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
            save_part_build(conn, manifest)
        finally:
            conn.close()
        return JSONResponse(_serialize_build_for_ui(manifest, resolved_dir))

    @app.post("/api/trials")
    def api_record_trial(req: TrialCreateRequest):
        policy = load_contract()
        verdict = req.verdict or derive_trial_verdict(
            seats_fully=req.seats_fully,
            play_removed=req.play_removed,
            removable_by_hand=req.removable_by_hand,
        )
        conn = connect(db_path)
        try:
            source_manifest = get_part_build(conn, req.part_build_id)
            profile = _resolve_profile(
                conn,
                policy,
                req.printer_profile_id
                or (source_manifest.printer_profile.id if source_manifest is not None else None),
            )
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
                if req.printer_profile_id is not None:
                    base = _resolve_profile(conn, policy, req.printer_profile_id)
                else:
                    base = source_manifest.printer_profile
                updates = {}
                if req.material is not None:
                    updates["material"] = req.material
                if req.slicer_profile is not None:
                    updates["slicer_profile"] = req.slicer_profile
                intended_profile = base.model_copy(update=updates) if updates else base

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

    @app.post("/api/builds/{build_id}/judge")
    def api_judge_build(build_id: str, req: JudgeBuildRequest):
        if BUILD_ID_RE.fullmatch(build_id) is None:
            raise HTTPException(status_code=400, detail="Invalid build_id format.")
        conn = connect(db_path)
        try:
            manifest = get_part_build(conn, build_id)
            if manifest is None:
                raise HTTPException(status_code=404, detail="Build not found.")
            if req.artifact_label:
                target = next((a for a in manifest.artifacts if a.label == req.artifact_label), None)
                if target is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Artifact '{req.artifact_label}' not found in build '{build_id}'.",
                    )
            else:
                if not manifest.artifacts:
                    raise HTTPException(status_code=400, detail="Build has no compiled artifacts.")
                target = manifest.artifacts[0]

            use_offline = req.offline or not gemini_api_key() or offline_replay()
            try:
                res = judge_artifact(manifest, target, offline=use_offline)
            except (ValueError, RuntimeError, FileNotFoundError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            updated_artifacts = [
                art.model_copy(
                    update={
                        "gate_report": art.gate_report.model_copy(
                            update={"visual_critique": res.critique}
                        )
                    }
                )
                if art.label == target.label
                else art
                for art in manifest.artifacts
            ]
            updated_manifest = manifest.model_copy(update={"artifacts": updated_artifacts})
            update_part_build_manifest(conn, updated_manifest)
            manifest_disk = Path(target.stl_path).parent / "manifest.json"
            if manifest_disk.parent.is_dir():
                manifest_disk.write_text(
                    updated_manifest.model_dump_json(indent=2), encoding="utf-8"
                )
        finally:
            conn.close()

        serialized = _serialize_build_for_ui(updated_manifest, resolved_dir)
        judged_art = next(
            (a for a in serialized["artifacts"] if a["label"] == target.label),
            serialized["artifacts"][0],
        )
        return JSONResponse(
            {
                "build": serialized,
                "artifact_label": target.label,
                "offline_used": use_offline,
                "critique": res.critique.model_dump(mode="json"),
                "render_plate_url": judged_art.get("render_plate_url"),
            }
        )

    @app.post("/api/builds/{build_id}/judge/stream")
    def api_judge_build_stream(build_id: str, req: JudgeBuildRequest):
        if BUILD_ID_RE.fullmatch(build_id) is None:
            raise HTTPException(status_code=400, detail="Invalid build_id format.")
        conn = connect(db_path)
        try:
            manifest = get_part_build(conn, build_id)
        finally:
            conn.close()
        if manifest is None:
            raise HTTPException(status_code=404, detail="Build not found.")
        if req.artifact_label:
            target = next((a for a in manifest.artifacts if a.label == req.artifact_label), None)
            if target is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Artifact '{req.artifact_label}' not found in build '{build_id}'.",
                )
        else:
            if not manifest.artifacts:
                raise HTTPException(status_code=400, detail="Build has no compiled artifacts.")
            target = manifest.artifacts[0]

        use_offline = req.offline or not gemini_api_key() or offline_replay()

        def _event_stream():
            try:
                for ev in stream_judge_artifact(manifest, target, offline=use_offline):
                    ev_name = ev.get("event")
                    if ev_name == "plate_ready":
                        plate_name = Path(ev["render_plate_path"]).name
                        out = {
                            **ev,
                            "render_plate_url": f"/api/artifacts/{build_id}/{plate_name}",
                        }
                        yield f"data: {json.dumps(out)}\n\n"
                    elif ev_name == "completed":
                        critique = VisualCritiqueNote.model_validate(ev["result"]["critique"])
                        c = connect(db_path)
                        try:
                            latest = get_part_build(c, build_id) or manifest
                            updated_artifacts = [
                                art.model_copy(
                                    update={
                                        "gate_report": art.gate_report.model_copy(
                                            update={"visual_critique": critique}
                                        )
                                    }
                                )
                                if art.label == target.label
                                else art
                                for art in latest.artifacts
                            ]
                            updated_manifest = latest.model_copy(
                                update={"artifacts": updated_artifacts}
                            )
                            update_part_build_manifest(c, updated_manifest)
                            manifest_disk = Path(target.stl_path).parent / "manifest.json"
                            if manifest_disk.parent.is_dir():
                                manifest_disk.write_text(
                                    updated_manifest.model_dump_json(indent=2), encoding="utf-8"
                                )
                        finally:
                            c.close()

                        serialized = _serialize_build_for_ui(updated_manifest, resolved_dir)
                        judged_art = next(
                            (a for a in serialized["artifacts"] if a["label"] == target.label),
                            serialized["artifacts"][0],
                        )
                        out = {
                            **ev,
                            "build": serialized,
                            "artifact_label": target.label,
                            "critique": critique.model_dump(mode="json"),
                            "render_plate_url": judged_art.get("render_plate_url"),
                        }
                        yield f"data: {json.dumps(out)}\n\n"
                    else:
                        yield f"data: {json.dumps(ev)}\n\n"
            except Exception as exc:  # noqa: BLE001 - redact secrets before streaming error
                yield f"data: {json.dumps({'event': 'error', 'detail': _redact_secrets(str(exc))})}\n\n"

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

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
