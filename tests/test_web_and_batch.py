"""Tests for the local FastAPI workbench, strict artifact download safety, and batch-intake CLI."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from spider_forge.cli import main as cli_main
from spider_forge.web import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_web_workbench_end_to_end_shim_and_knob_loops(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    # Static assets served cleanly
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200

    # Initial state
    st = client.get("/api/state")
    assert st.status_code == 200
    assert st.json()["builds"] == []

    # Plan & build cradle_shim coupons
    shim_req = {
        "usable_opening_mm": 17.0,
        "opening_u_mm": 0.5,
        "device_thickness_mm": 11.4,
        "device_u_mm": 0.3,
        "slot_width_mm": 78.0,
        "slot_width_u_mm": 0.5,
        "insertion_depth_mm": 28.0,
        "insertion_depth_u_mm": 0.5,
        "coupons_only": True,
    }
    r_plan = client.post("/api/plan/shim", json=shim_req)
    assert r_plan.status_code == 200
    assert r_plan.json()["shim_width_mm"] == 77.1

    r_build = client.post("/api/build/shim", json=shim_req)
    assert r_build.status_code == 200
    shim_manifest = r_build.json()
    assert shim_manifest["all_gates_passed"] is True
    assert shim_manifest["fit_readiness"] == "COUPON_REQUIRED"
    assert len(shim_manifest["artifacts"]) == 3

    # Download STL, STEP, and manifest.json via allowlisted artifact route
    art0 = shim_manifest["artifacts"][0]
    r_stl = client.get(art0["stl_url"])
    assert r_stl.status_code == 200 and len(r_stl.content) > 84
    r_step = client.get(art0["step_url"])
    assert r_step.status_code == 200 and len(r_step.content) > 100
    r_man = client.get(shim_manifest["manifest_url"])
    assert r_man.status_code == 200 and r_man.json()["build_id"] == shim_manifest["build_id"]

    # Build d_shaft_knob coupons -> record trial (default orientation) -> promote -> full_part trial
    knob_req = {
        "shaft_diameter_mm": 6.0,
        "shaft_flat_thickness_mm": 4.5,
        "shaft_length_mm": 12.0,
        "knob_outer_diameter_mm": 22.0,
        "knob_height_mm": 16.0,
        "coupons_only": True,
    }
    r_kbuild = client.post("/api/build/knob", json=knob_req)
    assert r_kbuild.status_code == 200
    knob_manifest = r_kbuild.json()
    assert knob_manifest["template_name"] == "d_shaft_knob"
    assert knob_manifest["all_gates_passed"] is True

    r_trial = client.post(
        "/api/trials",
        json={
            "part_build_id": knob_manifest["build_id"],
            "artifact_role": "coupon",
            "variant_label": "looser_0p2mm",
            "slicer_estimate_seconds": 300,
            "seats_fully": True,
            "play_removed": True,
            "removable_by_hand": True,
        },
    )
    assert r_trial.status_code == 200
    trial = r_trial.json()
    assert trial["print_orientation"] == "cap_down_bore_up"
    assert trial["verdict"] == "PASS"

    r_promote = client.post("/api/promote", json={"trial_id": trial["id"]})
    assert r_promote.status_code == 200
    promoted = r_promote.json()
    assert promoted["fit_readiness"] == "READY_FROM_COUPON"
    assert promoted["artifacts"][0]["bore_diameter_mm"] == 6.45


def test_web_artifact_download_blocks_path_traversal_and_invalid_ids(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    # Invalid build_id format rejected
    assert client.get("/api/artifacts/../../etc/passwd").status_code in (400, 404)
    assert client.get("/api/artifacts/not-a-build/manifest.json").status_code == 400
    assert client.get("/api/artifacts/bld_0123456789ab/forge.db").status_code == 404

    # Even for a real build, files outside the build's allowlist (e.g. forge.db) are rejected
    r_build = client.post(
        "/api/build/shim",
        json={
            "usable_opening_mm": 17.0,
            "device_thickness_mm": 11.4,
            "slot_width_mm": 78.0,
            "insertion_depth_mm": 28.0,
            "coupons_only": True,
        },
    )
    bid = r_build.json()["build_id"]
    assert client.get(f"/api/artifacts/{bid}/forge.db").status_code == 404
    assert client.get(f"/api/artifacts/{bid}/..%2Fforge.db").status_code in (400, 404)

    # Contradictory trial rejected with 400
    r_bad = client.post(
        "/api/trials",
        json={
            "part_build_id": bid,
            "artifact_role": "coupon",
            "variant_label": "nominal",
            "seats_fully": False,
            "play_removed": False,
            "removable_by_hand": False,
            "verdict": "PASS",
        },
    )
    assert r_bad.status_code == 400


def test_batch_intake_cli_replay_saves_and_scores_cleanly(tmp_path: Path, capsys):
    out_preds = tmp_path / "captured_preds.json"
    rc = cli_main(
        [
            "batch-intake",
            "--cases", str(REPO_ROOT / "benchmarks" / "sample_intake_case.json"),
            "--replay", str(REPO_ROOT / "benchmarks" / "sample_predictions_replay.json"),
            "--out", str(out_preds),
            "--score",
            "--fail-on-unsupported",
        ]
    )
    assert rc == 0
    assert out_preds.is_file()
    summary = json.loads(capsys.readouterr().out)
    assert summary["unsupported_dimension_acceptance_rate"] == 0.0
    assert summary["route_accuracy"] == 1.0
