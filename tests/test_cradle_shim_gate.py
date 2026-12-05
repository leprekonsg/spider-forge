"""Tests for cradle shim geometry export, feature-level cad_gate, and CLI."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from spider_forge.cad_gate import evaluate_shim_artifact
from spider_forge.cli import main as cli_main
from spider_forge.config import default_printer_profile, load_contract
from spider_forge.schemas import CradleShimInput, VisualCritiqueNote
from spider_forge.templates.base import ShimGeometrySpec
from spider_forge.templates.cradle_shim import (
    _export_with_stdlib_stl,
    build_cradle_shim_bundle,
    has_build123d,
)

POLICY = load_contract()
PROFILE = default_printer_profile(POLICY)


def test_build_bundle_passes_all_gates_and_writes_manifest(tmp_path: Path):
    inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.2,
        device_thickness_mm=11.4,
        device_u_mm=0.2,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
        charging_required=True,
        bottom_cable_cutout_width_mm=16.0,
        evidence_ids=["ev_open_1", "ev_thick_1"],
    )
    manifest = build_cradle_shim_bundle(inp, PROFILE, POLICY, tmp_path / "shim_out")
    assert manifest.all_gates_passed is True
    # 3 printable coupon variants + 1 full shim
    assert len(manifest.artifacts) == 4

    manifest_file = tmp_path / "shim_out" / "manifest.json"
    assert manifest_file.exists()
    loaded = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert loaded["template_name"] == "cradle_shim"
    assert loaded["template_version"] == "1.1.0"
    assert loaded["evidence_ids"] == ["ev_open_1", "ev_thick_1"]

    for art in manifest.artifacts:
        assert Path(art.stl_path).exists()
        if has_build123d():
            assert art.cad_backend == "build123d"
            assert art.step_path is not None and Path(art.step_path).stat().st_size > 0
        assert art.gate_report.passed is True
        assert art.gate_report.mesh_check.is_watertight is True
        assert art.gate_report.mesh_check.is_volume is True
        assert art.gate_report.mesh_check.bbox_within_tolerance is True
        chamfer_checks = [c for c in art.gate_report.feature_checks if c.name == "lead_in_chamfer"]
        assert len(chamfer_checks) == 1 and chamfer_checks[0].passed is True


def test_stdlib_stl_fallback_also_builds_and_passes_chamfer_and_cutout(tmp_path: Path):
    inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.2,
        device_thickness_mm=11.4,
        device_u_mm=0.2,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
        charging_required=True,
        bottom_cable_cutout_width_mm=16.0,
    )
    manifest = build_cradle_shim_bundle(
        inp, PROFILE, POLICY, tmp_path / "stdlib_out", force_stdlib_cad=True
    )
    assert manifest.all_gates_passed is True
    for art in manifest.artifacts:
        assert art.cad_backend == "stdlib_manifold_stl"
        assert art.gate_report.passed is True
        chamfer_checks = [c for c in art.gate_report.feature_checks if c.name == "lead_in_chamfer"]
        assert len(chamfer_checks) == 1 and chamfer_checks[0].passed is True


def test_gate_catches_missing_lead_in_chamfer_on_square_edge_stl(tmp_path: Path):
    square_spec = ShimGeometrySpec(
        label="coupon_nominal",
        role="coupon",
        width_mm=18.0,
        height_mm=27.1,
        mating_thickness_mm=5.2,
        retainer_lip_height_mm=2.0,
        retainer_lip_depth_mm=2.0,
        lead_in_chamfer_mm=0.0,
    )
    stl_path = tmp_path / "square_edge.stl"
    _export_with_stdlib_stl(square_spec, stl_path)

    chamfer_spec = ShimGeometrySpec(
        label="coupon_nominal",
        role="coupon",
        width_mm=18.0,
        height_mm=27.1,
        mating_thickness_mm=5.2,
        retainer_lip_height_mm=2.0,
        retainer_lip_depth_mm=2.0,
        lead_in_chamfer_mm=0.6,
    )
    report = evaluate_shim_artifact(
        spec=chamfer_spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
    )
    assert report.mesh_check.is_watertight is True
    assert report.mesh_check.bbox_within_tolerance is True
    assert report.passed is False
    assert any("feature:lead_in_chamfer" in r for r in report.failure_reasons)


def test_gate_catches_watertight_part_with_blocked_cable_cutout(tmp_path: Path):
    """A watertight, bbox-matching solid that forgot the cable cutout MUST fail cad_gate."""
    # Build an STL WITHOUT the cable cutout
    solid_without_cutout = ShimGeometrySpec(
        label="full_shim",
        role="full_part",
        width_mm=77.4,
        height_mm=28.0,
        mating_thickness_mm=5.2,
        retainer_lip_height_mm=2.0,
        retainer_lip_depth_mm=2.0,
        cable_cutout_width_mm=None,
        cable_cutout_height_mm=0.0,
    )
    stl_path = tmp_path / "sabotaged_no_cutout.stl"
    _export_with_stdlib_stl(solid_without_cutout, stl_path)

    # Evaluate against the spec that REQUIRES a 16 mm cable cutout
    required_spec = ShimGeometrySpec(
        label="full_shim",
        role="full_part",
        width_mm=77.4,
        height_mm=28.0,
        mating_thickness_mm=5.2,
        retainer_lip_height_mm=2.0,
        retainer_lip_depth_mm=2.0,
        cable_cutout_width_mm=16.0,
        cable_cutout_height_mm=9.8,
    )
    advisory = VisualCritiqueNote(
        advisory_only=True,
        model="gemini-decision-1",
        flags=[],
        summary="Exterior renders look fine.",
    )
    report = evaluate_shim_artifact(
        spec=required_spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
        visual_critique=advisory,
    )
    # Mesh checks pass (watertight + volume + bbox), yet the functional feature gate catches it!
    assert report.mesh_check.is_watertight is True
    assert report.mesh_check.bbox_within_tolerance is True
    assert report.passed is False
    assert any("feature:cable_cutout_clearance" in r for r in report.failure_reasons)
    assert report.visual_critique is not None and report.visual_critique.advisory_only is True


def test_gate_catches_non_watertight_stl(tmp_path: Path):
    spec = ShimGeometrySpec(
        label="coupon_nominal",
        role="coupon",
        width_mm=18.0,
        height_mm=28.0,
        mating_thickness_mm=5.2,
        retainer_lip_height_mm=2.0,
        retainer_lip_depth_mm=2.0,
    )
    stl_path = tmp_path / "broken_hole.stl"
    _export_with_stdlib_stl(spec, stl_path)

    # Remove the last triangle from the binary STL to open a hole in the mesh
    raw = bytearray(stl_path.read_bytes())
    tri_count = struct.unpack_from("<I", raw, 80)[0]
    struct.pack_into("<I", raw, 80, tri_count - 1)
    stl_path.write_bytes(bytes(raw[:-50]))

    report = evaluate_shim_artifact(
        spec=spec,
        stl_path=stl_path,
        profile=PROFILE,
        policy=POLICY,
    )
    assert report.mesh_check.is_watertight is False
    assert report.passed is False
    assert "mesh:not_watertight" in report.failure_reasons


def test_cli_end_to_end_coupon_trial_promotes_exact_thickness_to_full_shim(tmp_path: Path, capsys):
    coupon_dir = tmp_path / "cli_coupons"
    final_dir = tmp_path / "cli_final"
    db_path = tmp_path / "forge.db"

    rc_route = cli_main(
        ["route", "--part-type", "cradle_shim", "--opening-mm", "17.0"]
    )
    assert rc_route == 2  # MISSING_EVIDENCE
    route_out = json.loads(capsys.readouterr().out)
    assert route_out["outcome"] == "MISSING_EVIDENCE"

    # Build coupons with wide ruler uncertainty -> CAD gates pass, fit_readiness=COUPON_REQUIRED
    rc_build = cli_main(
        [
            "build-shim",
            "--opening-mm", "17.0", "--opening-u-mm", "0.5",
            "--device-thickness-mm", "11.4", "--device-u-mm", "0.3",
            "--slot-width-mm", "78.0", "--slot-width-u-mm", "0.5",
            "--insertion-depth-mm", "28.0", "--insertion-depth-u-mm", "0.5",
            "--coupons-only",
            "--out-dir", str(coupon_dir),
            "--db", str(db_path),
        ]
    )
    assert rc_build == 0
    captured = capsys.readouterr()
    manifest_out = json.loads(captured.out)
    build_id = manifest_out["build_id"]
    assert manifest_out["all_gates_passed"] is True
    assert manifest_out["fit_readiness"] == "COUPON_REQUIRED"
    assert len(manifest_out["artifacts"]) == 3  # coupons only
    assert "COUPON_REQUIRED" in captured.err
    assert "-0.60 mm" in captured.err

    # Contradictory trial fails cleanly via CLI
    rc_bad_trial = cli_main(
        [
            "record-trial",
            "--db", str(db_path),
            "--build-id", build_id,
            "--role", "coupon",
            "--variant", "nonexistent",
            "--verdict", "PASS",
        ]
    )
    assert rc_bad_trial == 1
    capsys.readouterr()

    # Record PASS on the 4.8 mm coupon (`looser_0p4mm`)
    rc_trial = cli_main(
        [
            "record-trial",
            "--db", str(db_path),
            "--build-id", build_id,
            "--role", "coupon",
            "--variant", "looser_0p4mm",
            "--slicer-seconds", "410",
            "--seats-fully",
            "--play-removed",
            "--removable-by-hand",
        ]
    )
    assert rc_trial == 0
    trial_out = json.loads(capsys.readouterr().out)
    trial_id = trial_out["id"]
    assert trial_out["verdict"] == "PASS"
    assert trial_out["artifact_role"] == "coupon"

    # Promote the winning 4.8 mm coupon directly to the final full_shim
    rc_promote = cli_main(
        [
            "promote-coupon",
            "--db", str(db_path),
            "--trial-id", trial_id,
            "--out-dir", str(final_dir),
        ]
    )
    assert rc_promote == 0
    promoted_out = json.loads(capsys.readouterr().out)
    assert promoted_out["all_gates_passed"] is True
    assert promoted_out["fit_readiness"] == "READY_FROM_COUPON"
    assert promoted_out["source_coupon_trial_id"] == trial_id
    assert promoted_out["selected_coupon_variant"] == "looser_0p4mm"
    assert len(promoted_out["artifacts"]) == 1
    assert promoted_out["artifacts"][0]["role"] == "full_part"
    assert promoted_out["artifacts"][0]["shim_thickness_mm"] == 4.8
    assert Path(promoted_out["artifacts"][0]["stl_path"]).exists()
    assert (final_dir / "manifest.json").exists()

    # Record final full_part trial against the promoted build
    rc_full_trial = cli_main(
        [
            "record-trial",
            "--db", str(db_path),
            "--build-id", promoted_out["build_id"],
            "--role", "full_part",
            "--variant", "full_shim",
            "--slicer-seconds", "1380",
            "--seats-fully",
            "--play-removed",
            "--removable-by-hand",
        ]
    )
    assert rc_full_trial == 0
    full_trial_out = json.loads(capsys.readouterr().out)
    assert full_trial_out["verdict"] == "PASS"
    assert full_trial_out["artifact_role"] == "full_part"

    # Promoting a full_part trial (not a coupon) must be rejected
    rc_bad_promote = cli_main(
        [
            "promote-coupon",
            "--db", str(db_path),
            "--trial-id", full_trial_out["id"],
            "--out-dir", str(tmp_path / "should_not_build"),
        ]
    )
    assert rc_bad_promote == 1
    assert "only a 'coupon' trial" in capsys.readouterr().err


def test_promote_coupon_withholds_ready_on_print_condition_mismatch(tmp_path: Path, capsys):
    """A coupon tested under PETG + on_edge must NOT grant READY_FROM_COUPON for PLA + flat_front."""
    coupon_dir = tmp_path / "coupons"
    db_path = tmp_path / "forge.db"

    rc_build = cli_main(
        [
            "build-shim",
            "--opening-mm", "17.0", "--opening-u-mm", "0.5",
            "--device-thickness-mm", "11.4", "--device-u-mm", "0.3",
            "--slot-width-mm", "78.0", "--slot-width-u-mm", "0.5",
            "--insertion-depth-mm", "28.0", "--insertion-depth-u-mm", "0.5",
            "--coupons-only",
            "--out-dir", str(coupon_dir),
            "--db", str(db_path),
        ]
    )
    assert rc_build == 0
    build_id = json.loads(capsys.readouterr().out)["build_id"]

    # Record a PASS coupon trial under DIFFERENT print conditions (PETG + on_edge + different slicer)
    rc_trial = cli_main(
        [
            "record-trial",
            "--db", str(db_path),
            "--build-id", build_id,
            "--role", "coupon",
            "--variant", "looser_0p4mm",
            "--material", "PETG",
            "--orientation", "on_edge",
            "--slicer-profile", "0.16mm_quality",
            "--seats-fully",
            "--play-removed",
            "--removable-by-hand",
        ]
    )
    assert rc_trial == 0
    trial_id = json.loads(capsys.readouterr().out)["id"]

    # Promote with default full-part settings (PLA / flat_front / 0.20mm_standard) -> MUST withhold READY_FROM_COUPON
    rc_mismatch = cli_main(
        [
            "promote-coupon",
            "--db", str(db_path),
            "--trial-id", trial_id,
            "--out-dir", str(tmp_path / "promoted_mismatch"),
        ]
    )
    assert rc_mismatch == 0
    cap = capsys.readouterr()
    mismatched_manifest = json.loads(cap.out)
    assert mismatched_manifest["all_gates_passed"] is True
    assert mismatched_manifest["artifacts"][0]["shim_thickness_mm"] == 4.8
    assert mismatched_manifest["fit_readiness"] == "COUPON_REQUIRED"
    assert len(mismatched_manifest["print_condition_mismatches"]) == 3
    joined = " ".join(mismatched_manifest["print_condition_mismatches"])
    assert "material" in joined and "PETG" in joined and "PLA" in joined
    assert "print_orientation" in joined and "on_edge" in joined and "flat_front" in joined
    assert "slicer_profile" in joined and "0.16mm_quality" in joined
    assert "print_condition_mismatches" in cap.err

    # Promoting when intended full-part settings MATCH the trial grants READY_FROM_COUPON
    rc_matched = cli_main(
        [
            "promote-coupon",
            "--db", str(db_path),
            "--trial-id", trial_id,
            "--out-dir", str(tmp_path / "promoted_matched"),
            "--material", "PETG",
            "--orientation", "on_edge",
            "--slicer-profile", "0.16mm_quality",
        ]
    )
    assert rc_matched == 0
    matched_manifest = json.loads(capsys.readouterr().out)
    assert matched_manifest["print_condition_mismatches"] == []
    assert matched_manifest["fit_readiness"] == "READY_FROM_COUPON"


def test_plan_shim_cli_handles_missing_cutout_cleanly(capsys):
    rc = cli_main(
        [
            "plan-shim",
            "--opening-mm", "17.0",
            "--device-thickness-mm", "11.4",
            "--slot-width-mm", "78.0",
            "--insertion-depth-mm", "28.0",
            "--charging-required",
        ]
    )
    assert rc == 1
    assert "ERROR:" in capsys.readouterr().err


def test_promote_coupon_withholds_ready_when_source_coupon_gate_failed(tmp_path: Path):
    """Even if a physical trial says PASS, a coupon whose own CAD gate failed must NOT grant READY_FROM_COUPON."""
    from spider_forge.db import connect, record_print_trial, save_part_build
    from spider_forge.schemas import PrintTrialRecord
    from spider_forge.templates.cradle_shim import build_full_shim_from_trial

    inp = CradleShimInput(
        usable_opening_mm=17.0,
        opening_u_mm=0.5,
        device_thickness_mm=11.4,
        device_u_mm=0.3,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
    )
    manifest = build_cradle_shim_bundle(
        inp, PROFILE, POLICY, tmp_path / "coupons", coupons_only=True, force_stdlib_cad=True
    )
    # Mark the selected coupon artifact as having failed its own CAD gate
    target_art = next(a for a in manifest.artifacts if a.label == "coupon_looser_0p4mm")
    target_art.gate_report.passed = False
    target_art.gate_report.failure_reasons = ["mesh:not_watertight"]
    manifest.all_gates_passed = False

    conn = connect(tmp_path / "forge.db")
    try:
        save_part_build(conn, manifest)
        record_print_trial(
            conn,
            PrintTrialRecord(
                id="trl_gate_failed_coupon",
                part_build_id=manifest.build_id,
                artifact_role="coupon",
                variant_label="looser_0p4mm",
                printer_profile_id=PROFILE.id,
                material=PROFILE.material,
                print_orientation="flat_front",
                slicer_profile=PROFILE.slicer_profile,
                seats_fully=True,
                play_removed=True,
                removable_by_hand=True,
                verdict="PASS",
            ),
        )
        promoted = build_full_shim_from_trial(
            conn,
            trial_id="trl_gate_failed_coupon",
            out_dir=tmp_path / "promoted_from_failed_gate",
            policy=POLICY,
            force_stdlib_cad=True,
        )
        assert promoted.all_gates_passed is True
        assert promoted.fit_readiness == "COUPON_REQUIRED"
        assert any(
            "source_coupon_gate_failed" in m and "mesh:not_watertight" in m
            for m in promoted.geometry_mismatches
        )
    finally:
        conn.close()
