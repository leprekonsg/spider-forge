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
    assert loaded["template_version"] == "1.0.0"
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


def test_cli_end_to_end_build_and_record_trial(tmp_path: Path, capsys):
    out_dir = tmp_path / "cli_shim"
    db_path = out_dir / "forge.db"

    rc_route = cli_main(
        ["route", "--part-type", "cradle_shim", "--opening-mm", "17.0"]
    )
    assert rc_route == 2  # MISSING_EVIDENCE
    route_out = json.loads(capsys.readouterr().out)
    assert route_out["outcome"] == "MISSING_EVIDENCE"

    rc_build = cli_main(
        [
            "build-shim",
            "--opening-mm", "17.0",
            "--device-thickness-mm", "11.4",
            "--slot-width-mm", "78.0",
            "--insertion-depth-mm", "28.0",
            "--out-dir", str(out_dir),
            "--db", str(db_path),
        ]
    )
    assert rc_build == 0
    manifest_out = json.loads(capsys.readouterr().out)
    build_id = manifest_out["build_id"]
    assert manifest_out["all_gates_passed"] is True

    rc_trial = cli_main(
        [
            "record-trial",
            "--db", str(db_path),
            "--build-id", build_id,
            "--role", "coupon",
            "--variant", "nominal",
            "--slicer-seconds", "410",
            "--seats-fully",
            "--play-removed",
            "--removable-by-hand",
        ]
    )
    assert rc_trial == 0
    trial_out = json.loads(capsys.readouterr().out)
    assert trial_out["verdict"] == "PASS"
    assert trial_out["artifact_role"] == "coupon"
