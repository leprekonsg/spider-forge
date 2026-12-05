"""Tests for printer-free Virtual Judge: 4-view STL plate, assembly check, CLI, and Workbench API."""

from __future__ import annotations

import io
import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from spider_forge.cli import main as cli_main
from spider_forge.config import default_printer_profile, load_contract
from spider_forge.schemas import CradleShimInput, DShaftKnobInput
from spider_forge.templates.cradle_shim import build_cradle_shim_bundle
from spider_forge.templates.d_shaft_knob import build_d_shaft_knob_bundle
from spider_forge.virtual_judge import (
    RubricItem,
    VirtualJudgeOutput,
    judge_artifact,
    render_stl_plate,
    run_virtual_assembly_check,
)
from spider_forge.web import create_app


def test_virtual_judge_renders_plates_and_passes_assembly_for_both_templates(tmp_path: Path):
    policy = load_contract()
    profile = default_printer_profile(policy)

    # 1. cradle_shim (full part with bottom charging cutout)
    shim_inp = CradleShimInput(
        usable_opening_mm=17.0,
        device_thickness_mm=11.4,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
        charging_required=True,
        bottom_cable_cutout_width_mm=16.0,
    )
    shim_manifest = build_cradle_shim_bundle(
        shim_inp,
        profile,
        policy,
        out_dir=tmp_path / "shim",
        coupons_only=False,
    )
    full_shim = next(a for a in shim_manifest.artifacts if a.role == "full_part")
    shim_png = render_stl_plate(full_shim.stl_path, manifest=shim_manifest, artifact=full_shim)
    assert shim_png.startswith(b"\x89PNG\r\n\x1a\n")
    im = Image.open(io.BytesIO(shim_png))
    assert im.size == (1200, 900)

    shim_asm = run_virtual_assembly_check(full_shim.stl_path, shim_manifest, full_shim)
    assert shim_asm.passed is True
    shim_check_names = {c.name for c in shim_asm.checks}
    assert {
        "virtual_slot_envelope_fit",
        "virtual_device_depth_clearance",
        "virtual_cable_cutout_clear",
        "virtual_bed_contact_flat_front",
    } <= shim_check_names

    # 2. d_shaft_knob (full part with blind D-bore)
    knob_inp = DShaftKnobInput(
        shaft_diameter_mm=6.0,
        shaft_flat_thickness_mm=4.5,
        shaft_length_mm=12.0,
        knob_outer_diameter_mm=22.0,
        knob_height_mm=16.0,
    )
    knob_manifest = build_d_shaft_knob_bundle(
        knob_inp,
        profile,
        policy,
        out_dir=tmp_path / "knob",
        coupons_only=False,
    )
    full_knob = next(a for a in knob_manifest.artifacts if a.role == "full_part")
    knob_png = render_stl_plate(full_knob.stl_path, manifest=knob_manifest, artifact=full_knob)
    assert knob_png.startswith(b"\x89PNG\r\n\x1a\n")
    im2 = Image.open(io.BytesIO(knob_png))
    assert im2.size == (1200, 900)

    knob_asm = run_virtual_assembly_check(full_knob.stl_path, knob_manifest, full_knob)
    assert knob_asm.passed is True
    knob_check_names = {c.name for c in knob_asm.checks}
    assert {
        "virtual_d_shaft_no_collision",
        "virtual_d_flat_engagement",
        "virtual_bed_contact_cap_down",
    } <= knob_check_names


def test_virtual_judge_never_overrides_failed_deterministic_cad_gate(tmp_path: Path):
    policy = load_contract()
    profile = default_printer_profile(policy)
    shim_inp = CradleShimInput(
        usable_opening_mm=17.0,
        device_thickness_mm=11.4,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
    )
    manifest = build_cradle_shim_bundle(
        shim_inp, profile, policy, out_dir=tmp_path / "shim_fail", coupons_only=True
    )
    art = manifest.artifacts[0]
    # Simulate a deterministic CAD gate failure on this artifact
    failed_art = art.model_copy(
        update={
            "gate_report": art.gate_report.model_copy(
                update={"passed": False, "failure_reasons": ["simulated_wall_violation"]}
            )
        }
    )
    optimistic_vlm = VirtualJudgeOutput(
        verdict="PASS",
        intent_alignment=RubricItem(status="PASS", note="Looks like a cradle shim."),
        feature_placement=RubricItem(status="PASS", note="Chamfer and lip present."),
        visual_clearance=RubricItem(status="PASS", note="Clear gap shown."),
        printability_orientation=RubricItem(status="PASS", note="Flat front bed contact."),
        ergonomics_safety=RubricItem(status="PASS", note="Clean geometry."),
        flags=[],
        summary="Looks good visually.",
        cannot_verify_without_printer=["Real FDM print shrinkage"],
    )
    res = judge_artifact(manifest, failed_art, replay_verdict=optimistic_vlm)
    assert res.critique.advisory_only is True
    assert res.critique.verdict == "FAIL"
    assert any("Downgraded from PASS" in f for f in res.critique.flags)

    # A model WARN must also be downgraded to FAIL when deterministic checks failed
    warn_vlm = optimistic_vlm.model_copy(update={"verdict": "WARN"})
    res_warn = judge_artifact(manifest, failed_art, replay_verdict=warn_vlm)
    assert res_warn.critique.advisory_only is True
    assert res_warn.critique.verdict == "FAIL"
    assert any("Downgraded from WARN" in f for f in res_warn.critique.flags)


def test_cli_judge_build_and_web_api_preserve_fit_readiness_and_serve_plate(tmp_path: Path, capsys):
    # 1. CLI build-shim -> judge-build --offline
    out_dir = tmp_path / "cli_build"
    db_path = out_dir / "forge.db"
    rc_build = cli_main(
        [
            "build-shim",
            "--opening-mm", "17.0",
            "--device-thickness-mm", "11.4",
            "--slot-width-mm", "78.0",
            "--insertion-depth-mm", "28.0",
            "--out-dir", str(out_dir),
            "--db", str(db_path),
            "--coupons-only",
        ]
    )
    assert rc_build == 0
    manifest_out = json.loads(capsys.readouterr().out)
    build_id = manifest_out["build_id"]
    assert manifest_out["fit_readiness"] == "COUPON_REQUIRED"

    rc_judge = cli_main(
        [
            "judge-build",
            "--db", str(db_path),
            "--build-id", build_id,
            "--offline",
        ]
    )
    assert rc_judge == 0
    judge_out = json.loads(capsys.readouterr().out)
    assert judge_out["critique"]["advisory_only"] is True
    assert judge_out["critique"]["verdict"] == "PASS"
    assert Path(judge_out["render_plate_path"]).is_file()

    # Persisted manifest must keep COUPON_REQUIRED intact (virtual judge never mints READY_FROM_COUPON)
    disk_manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert disk_manifest["fit_readiness"] == "COUPON_REQUIRED"
    assert disk_manifest["artifacts"][0]["gate_report"]["visual_critique"]["verdict"] == "PASS"

    # 2. FastAPI Workbench POST /api/builds/{build_id}/judge + GET plate PNG
    client = TestClient(create_app(data_dir=tmp_path / "web_data"))
    b_resp = client.post(
        "/api/build/knob",
        json={
            "shaft_diameter_mm": 6.0,
            "shaft_flat_thickness_mm": 4.5,
            "shaft_length_mm": 12.0,
            "knob_outer_diameter_mm": 22.0,
            "knob_height_mm": 16.0,
            "coupons_only": True,
        },
    )
    assert b_resp.status_code == 200
    web_build = b_resp.json()
    web_bid = web_build["build_id"]
    target_label = web_build["artifacts"][0]["label"]

    j_resp = client.post(
        f"/api/builds/{web_bid}/judge",
        json={"artifact_label": target_label, "offline": True},
    )
    assert j_resp.status_code == 200
    j_body = j_resp.json()
    assert j_body["critique"]["advisory_only"] is True
    assert j_body["critique"]["verdict"] == "PASS"
    assert j_body["build"]["fit_readiness"] == "COUPON_REQUIRED"
    plate_url = j_body["render_plate_url"]
    assert plate_url and plate_url.endswith("_plate.png")

    png_resp = client.get(plate_url)
    assert png_resp.status_code == 200
    assert png_resp.headers["content-type"] == "image/png"
    assert png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")
