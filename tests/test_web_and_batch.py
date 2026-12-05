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

    # Static assets served cleanly (including allowlisted offline fonts)
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200
    r_font = client.get("/static/fonts/ibm-plex-sans-400.woff2")
    assert r_font.status_code == 200 and len(r_font.content) > 1000
    assert client.get("/static/fonts/not-a-font.txt").status_code == 404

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


def test_web_intake_routes_all_four_outcomes_and_enforces_upload_safety(tmp_path: Path):
    import base64
    from spider_forge.intake import MAX_PHOTO_UPLOAD_BYTES

    data_dir = tmp_path / "wb"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    # 1. Sample photo replay -> MISSING_EVIDENCE with persisted SQLite evidence_ids
    r_miss = client.post("/api/intake", json={"use_sample_replay": True})
    assert r_miss.status_code == 200
    d_miss = r_miss.json()
    assert d_miss["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert d_miss["accepted_from_photo"]["usable_opening_mm"] == 17.0
    assert d_miss["accepted_from_photo"]["slot_width_mm"] == 78.0
    assert len(d_miss["evidence_ids"]) == 2
    assert set(d_miss["route_decision"]["missing_keys"]) == {"device_thickness_mm", "insertion_depth_mm"}

    # 2. Sample replay + follow-up answers -> TEMPLATE_MATCH + propagate evidence_ids into build
    r_match = client.post(
        "/api/intake",
        json={
            "use_sample_replay": True,
            "followup_answers": {"device_thickness_mm": 11.4, "insertion_depth_mm": 28.0},
        },
    )
    assert r_match.status_code == 200
    d_match = r_match.json()
    assert d_match["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert len(d_match["evidence_ids"]) == 4

    r_build = client.post(
        "/api/build/shim",
        json={
            "usable_opening_mm": 17.0,
            "device_thickness_mm": 11.4,
            "slot_width_mm": 78.0,
            "insertion_depth_mm": 28.0,
            "coupons_only": True,
            "evidence_ids": d_match["evidence_ids"],
        },
    )
    assert r_build.status_code == 200
    assert r_build.json()["evidence_ids"] == d_match["evidence_ids"]

    # 3. OUT_OF_SCOPE refused and NOT logged to unsupported_requests
    r_oos = client.post("/api/intake", json={"description": "3D printed replacement spur gear"})
    assert r_oos.status_code == 200
    assert r_oos.json()["route_decision"]["outcome"] == "OUT_OF_SCOPE"
    assert r_oos.json()["unsupported_request_id"] is None

    # 4. UNSUPPORTED_GEOMETRY logged to SQLite and surfaced via /api/state
    r_unsup = client.post("/api/intake", json={"description": "custom hexagonal router dust shoe"})
    assert r_unsup.status_code == 200
    assert r_unsup.json()["route_decision"]["outcome"] == "UNSUPPORTED_GEOMETRY"
    assert r_unsup.json()["unsupported_request_id"] is not None

    st = client.get("/api/state").json()
    assert any("dust shoe" in u["description"] for u in st["unsupported_requests"])

    # 5. Upload safety: disallowed MIME (415), spoofed magic bytes (415), invalid base64 (400), oversized (413)
    bad_html = base64.b64encode(b"<html><body>bad</body></html>").decode("ascii")
    assert client.post("/api/intake", json={"image_base64": bad_html, "image_mime_type": "text/html"}).status_code == 415
    assert client.post("/api/intake", json={"image_base64": bad_html, "image_mime_type": "image/png"}).status_code == 415
    assert client.post("/api/intake", json={"image_base64": "!!!not-base64!!!", "image_mime_type": "image/jpeg"}).status_code == 400
    oversized_b64 = "A" * (((MAX_PHOTO_UPLOAD_BYTES + 1024) * 4) // 3)
    assert client.post("/api/intake", json={"image_base64": oversized_b64, "image_mime_type": "image/jpeg"}).status_code == 413

    # Uploads must stay strictly in memory (no uploaded image files on disk)
    assert list(data_dir.rglob("*.jpg")) == []
    assert list(data_dir.rglob("*.png")) == []


def test_web_printer_profiles_persist_and_affect_planning_and_builds(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    # Reject invalid profile ID slug
    r_bad = client.post(
        "/api/printer-profiles",
        json={"id": "../bad", "name": "Bad", "nozzle_diameter_mm": 0.6},
    )
    assert r_bad.status_code == 400

    # Create custom 0.6 mm PETG profile (3 perimeters * 0.6 mm = 1.8 mm effective min wall)
    r_prof = client.post(
        "/api/printer-profiles",
        json={
            "id": "fdm_06_petg",
            "name": "0.6 mm PETG Draft",
            "nozzle_diameter_mm": 0.6,
            "min_wall_perimeters": 3,
            "min_wall_mm": 1.2,
            "u_print_mm": 0.35,
            "material": "PETG",
            "slicer_profile": "0.30mm_draft",
            "layer_height_mm": 0.3,
        },
    )
    assert r_prof.status_code == 200
    prof = r_prof.json()
    assert prof["effective_min_wall_mm"] == 1.8

    # Plan under default profile vs 0.6 mm PETG profile: wider u_print shrinks worst-case C_min
    base_req = {
        "usable_opening_mm": 17.0,
        "opening_u_mm": 0.5,
        "device_thickness_mm": 11.4,
        "device_u_mm": 0.3,
        "slot_width_mm": 78.0,
        "slot_width_u_mm": 0.5,
        "insertion_depth_mm": 28.0,
        "insertion_depth_u_mm": 0.5,
    }
    p_def = client.post("/api/plan/shim", json=base_req).json()
    p_petg = client.post("/api/plan/shim", json={**base_req, "printer_profile_id": "fdm_06_petg"}).json()
    assert p_petg["remaining_clearance_min_mm"] < p_def["remaining_clearance_min_mm"]
    assert p_petg["shim_width_mm"] < p_def["shim_width_mm"]

    # Unknown profile ID returns 404
    assert client.post("/api/plan/shim", json={**base_req, "printer_profile_id": "missing_prof"}).status_code == 404

    # Build under custom profile preserves profile in manifest
    r_build = client.post(
        "/api/build/shim",
        json={**base_req, "coupons_only": True, "printer_profile_id": "fdm_06_petg"},
    )
    assert r_build.status_code == 200
    assert r_build.json()["printer_profile"]["id"] == "fdm_06_petg"
    assert r_build.json()["printer_profile"]["material"] == "PETG"


def test_promote_resolves_target_profile_without_overwriting_saved_calibration(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    # 1. Build coupon under default profile A (fdm_04_pla_std: 0.4 mm PLA, u_print=0.20) and pass it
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
    build_a = client.post("/api/build/shim", json=shim_req).json()
    trial_a = client.post(
        "/api/trials",
        json={
            "part_build_id": build_a["build_id"],
            "artifact_role": "coupon",
            "variant_label": "looser_0p2mm",
            "slicer_estimate_seconds": 300,
            "seats_fully": True,
            "play_removed": True,
            "removable_by_hand": True,
        },
    ).json()

    # 2. Save calibrated profile B (fdm_06_petg: 0.6 mm PETG, u_print=0.35)
    r_prof = client.post(
        "/api/printer-profiles",
        json={
            "id": "fdm_06_petg",
            "name": "0.6 mm PETG",
            "nozzle_diameter_mm": 0.6,
            "min_wall_perimeters": 3,
            "min_wall_mm": 1.6,
            "u_print_mm": 0.35,
            "material": "PETG",
            "slicer_profile": "0.30mm_draft",
            "layer_height_mm": 0.3,
        },
    )
    assert r_prof.status_code == 200

    # 3. Unknown profile on promote returns 404
    assert (
        client.post(
            "/api/promote",
            json={"trial_id": trial_a["id"], "printer_profile_id": "nonexistent_prof"},
        ).status_code
        == 404
    )

    # 4. Promote trial A targeting saved profile B -> uses B's real settings & does NOT overwrite B
    r_promo = client.post(
        "/api/promote",
        json={"trial_id": trial_a["id"], "printer_profile_id": "fdm_06_petg"},
    )
    assert r_promo.status_code == 200
    promo = r_promo.json()
    assert promo["printer_profile"]["id"] == "fdm_06_petg"
    assert promo["printer_profile"]["nozzle_diameter_mm"] == 0.6
    assert promo["printer_profile"]["u_print_mm"] == 0.35
    assert promo["printer_profile"]["material"] == "PETG"
    assert promo["fit_readiness"] == "COUPON_REQUIRED"
    assert promo["print_condition_mismatches"]

    # 5. One-off material override on promote must NOT overwrite default profile A in registry
    r_override = client.post(
        "/api/promote",
        json={"trial_id": trial_a["id"], "material": "ASA"},
    )
    assert r_override.status_code == 200
    assert r_override.json()["printer_profile"]["material"] == "ASA"

    profiles = {
        p["id"]: p for p in client.get("/api/printer-profiles").json()["printer_profiles"]
    }
    assert profiles["fdm_06_petg"]["nozzle_diameter_mm"] == 0.6
    assert profiles["fdm_06_petg"]["u_print_mm"] == 0.35
    assert profiles["fdm_06_petg"]["material"] == "PETG"
    assert profiles["fdm_04_pla_std"]["material"] == "PLA"

    # 6. Recalibrating profile A under the SAME ID (0.4 mm -> 0.6 mm nozzle) must withhold READY_FROM_COUPON
    r_recal = client.post(
        "/api/printer-profiles",
        json={
            "id": "fdm_04_pla_std",
            "name": "Standard 0.4 mm FDM (PLA)",
            "nozzle_diameter_mm": 0.6,
            "min_wall_perimeters": 3,
            "min_wall_mm": 1.2,
            "u_print_mm": 0.2,
            "material": "PLA",
            "slicer_profile": "0.20mm_standard",
            "layer_height_mm": 0.2,
        },
    )
    assert r_recal.status_code == 200
    r_same_id = client.post(
        "/api/promote",
        json={"trial_id": trial_a["id"], "printer_profile_id": "fdm_04_pla_std"},
    )
    assert r_same_id.status_code == 200
    same_id_manifest = r_same_id.json()
    assert same_id_manifest["printer_profile"]["nozzle_diameter_mm"] == 0.6
    assert same_id_manifest["fit_readiness"] == "COUPON_REQUIRED"
    assert any("nozzle_diameter_mm" in m for m in same_id_manifest["print_condition_mismatches"])

    # 7. CLI promote-coupon rejects an unknown --printer-profile-id and never saves the typo
    rc_typo = cli_main(
        [
            "promote-coupon",
            "--db", str(tmp_path / "wb" / "forge.db"),
            "--trial-id", trial_a["id"],
            "--printer-profile-id", "typo_profile_id",
            "--out-dir", str(tmp_path / "cli_typo_out"),
        ]
    )
    assert rc_typo == 1
    after_ids = {p["id"] for p in client.get("/api/printer-profiles").json()["printer_profiles"]}
    assert "typo_profile_id" not in after_ids
