"""Tests for shared SQLite Passport schema, separate trial logging, and unsupported logs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from spider_forge.config import default_printer_profile, load_contract
from spider_forge.db import (
    CURRENT_DB_SCHEMA_VERSION,
    PASSPORT_SCHEMA,
    connect,
    get_part_build,
    import_compatibility_passport,
    latest_valid_evidence_mm,
    list_print_trials,
    log_unsupported_request,
    record_measurement_evidence,
    record_print_trial,
    save_part_build,
    upsert_object,
)
from spider_forge.schemas import CradleShimInput, PrintTrialRecord
from spider_forge.templates.cradle_shim import (
    build_cradle_shim_bundle,
    build_full_shim_from_trial,
)

POLICY = load_contract()
PROFILE = default_printer_profile(POLICY)


def test_import_from_compatibility_passport_sqlite(tmp_path: Path):
    # Create a Compatibility Passport-compatible source DB
    src_path = tmp_path / "passport_source.db"
    src = sqlite3.connect(src_path)
    src.executescript(PASSPORT_SCHEMA)
    with src:
        src.execute(
            "INSERT INTO objects (id, name, object_type, variant) VALUES (?, ?, ?, ?)",
            ("phone_a", "Phone A", "device", "std"),
        )
        src.execute(
            "INSERT INTO objects (id, name, object_type, variant) VALUES (?, ?, ?, ?)",
            ("cradle_desk", "Desk cradle", "cradle", "desk"),
        )
        src.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, status, seq) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "ev_thick_1",
                "total_thickness_mm",
                '{"case_boot_id":"case_rugged","device_id":"phone_a"}',
                "11.4",
                "mm",
                0.3,
                "USER_MEASUREMENT",
                "VALID",
                1,
            ),
        )
        src.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, status, seq) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "ev_open_1",
                "usable_opening_mm",
                '{"listing_id":"lst_1"}',
                "17.0",
                "mm",
                0.5,
                "USER_MEASUREMENT",
                "VALID",
                2,
            ),
        )
    src.close()

    forge_conn = connect(tmp_path / "forge.db")
    try:
        counts = import_compatibility_passport(forge_conn, src_path)
        assert counts["objects"] == 2
        assert counts["evidence"] == 2

        val_t, u_t, eid_t = latest_valid_evidence_mm(forge_conn, predicate="total_thickness_mm")
        assert (val_t, u_t, eid_t) == (11.4, 0.3, "ev_thick_1")

        val_d, u_d, eid_d = latest_valid_evidence_mm(forge_conn, predicate="usable_opening_mm")
        assert (val_d, u_d, eid_d) == (17.0, 0.5, "ev_open_1")
    finally:
        forge_conn.close()


def test_import_passport_handles_missing_file_and_minimal_tables(tmp_path: Path):
    forge_conn = connect(tmp_path / "forge.db")
    try:
        missing = tmp_path / "does_not_exist.db"
        with pytest.raises(FileNotFoundError):
            import_compatibility_passport(forge_conn, missing)
        assert not missing.exists()

        # Minimal DB with only objects + evidence (no configurations/listings tables)
        min_db = tmp_path / "minimal_passport.db"
        raw = sqlite3.connect(min_db)
        with raw:
            raw.execute(
                "CREATE TABLE objects (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "object_type TEXT NOT NULL, variant TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1)"
            )
            raw.execute(
                "INSERT INTO objects (id, name, object_type, variant) VALUES ('o1', 'Phone', 'device', 'std')"
            )
        raw.close()

        counts = import_compatibility_passport(forge_conn, min_db)
        assert counts == {"objects": 1, "configurations": 0, "listings": 0, "evidence": 0}
    finally:
        forge_conn.close()


def test_coupon_and_full_part_trials_recorded_separately(tmp_path: Path):
    conn = connect(tmp_path / "forge.db")
    try:
        upsert_object(conn, object_id="cradle_1", name="Desk Cradle", object_type="cradle")
        eid = record_measurement_evidence(
            conn,
            predicate="usable_opening_mm",
            dependencies={"cradle_id": "cradle_1"},
            value_mm=17.0,
            uncertainty_mm=0.2,
        )

        inp = CradleShimInput(
            usable_opening_mm=17.0,
            opening_u_mm=0.2,
            device_thickness_mm=11.4,
            device_u_mm=0.2,
            slot_width_mm=78.0,
            insertion_depth_mm=28.0,
            evidence_ids=[eid],
        )
        manifest = build_cradle_shim_bundle(
            inp, PROFILE, POLICY, tmp_path / "out", force_stdlib_cad=True
        )
        save_part_build(conn, manifest)

        # Record coupon passing while full part needs adjustment (proving separation)
        coupon_trial = PrintTrialRecord(
            id="trl_coupon_1",
            part_build_id=manifest.build_id,
            artifact_role="coupon",
            variant_label="looser_0p2mm",
            printer_profile_id=PROFILE.id,
            material="PLA",
            print_orientation="flat_front",
            slicer_profile="0.20mm_standard",
            slicer_estimate_seconds=360,
            seats_fully=True,
            play_removed=True,
            removable_by_hand=True,
            verdict="PASS",
            notes="Coupon slid cleanly over full 28 mm depth.",
        )
        full_trial = PrintTrialRecord(
            id="trl_full_1",
            part_build_id=manifest.build_id,
            artifact_role="full_part",
            variant_label="full_shim",
            printer_profile_id=PROFILE.id,
            material="PLA",
            print_orientation="flat_front",
            slicer_profile="0.20mm_standard",
            slicer_estimate_seconds=1420,
            seats_fully=True,
            play_removed=True,
            removable_by_hand=False,
            verdict="NEEDS_ADJUSTMENT",
            notes="Full width slightly tight on side wall; coupon did not test width.",
        )
        record_print_trial(conn, coupon_trial)
        record_print_trial(conn, full_trial)

        coupons = list_print_trials(conn, part_build_id=manifest.build_id, artifact_role="coupon")
        fulls = list_print_trials(conn, part_build_id=manifest.build_id, artifact_role="full_part")
        assert len(coupons) == 1 and coupons[0].verdict == "PASS"
        assert len(fulls) == 1 and fulls[0].verdict == "NEEDS_ADJUSTMENT"

        # Invalid artifact_role is rejected by SQLite CHECK constraint
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO print_trials (id, part_build_id, artifact_role, variant_label, "
                "printer_profile_id, material, print_orientation, slicer_profile, "
                "seats_fully, play_removed, removable_by_hand, verdict) "
                "VALUES ('bad', ?, 'prototype', 'v1', 'p', 'PLA', 'flat', 'std', 1, 1, 1, 'PASS')",
                (manifest.build_id,),
            )
    finally:
        conn.close()


def test_trial_validation_rejects_nonexistent_variant_and_contradictory_verdict(tmp_path: Path):
    conn = connect(tmp_path / "forge.db")
    try:
        inp = CradleShimInput(
            usable_opening_mm=17.0,
            opening_u_mm=0.2,
            device_thickness_mm=11.4,
            device_u_mm=0.2,
            slot_width_mm=78.0,
            insertion_depth_mm=28.0,
        )
        manifest = build_cradle_shim_bundle(
            inp, PROFILE, POLICY, tmp_path / "coupons", coupons_only=True, force_stdlib_cad=True
        )
        save_part_build(conn, manifest)

        # 1. Contradictory verdict (PASS when all observations False) rejected at schema level
        with pytest.raises(ValueError, match="Contradictory trial verdict"):
            PrintTrialRecord(
                id="trl_bad_1",
                part_build_id=manifest.build_id,
                artifact_role="coupon",
                variant_label="nominal",
                printer_profile_id=PROFILE.id,
                material="PLA",
                print_orientation="flat_front",
                slicer_profile="0.20mm_standard",
                seats_fully=False,
                play_removed=False,
                removable_by_hand=False,
                verdict="PASS",
            )

        # 2. Even with an override reason, PASS with seats_fully=False is forbidden
        with pytest.raises(ValueError, match="Cannot override verdict to PASS"):
            PrintTrialRecord(
                id="trl_bad_2",
                part_build_id=manifest.build_id,
                artifact_role="coupon",
                variant_label="nominal",
                printer_profile_id=PROFILE.id,
                material="PLA",
                print_orientation="flat_front",
                slicer_profile="0.20mm_standard",
                seats_fully=False,
                play_removed=False,
                removable_by_hand=False,
                verdict="PASS",
                verdict_override_reason="forcing pass anyway",
            )

        # 3. Nonexistent coupon variant rejected against build manifest
        bad_variant = PrintTrialRecord(
            id="trl_bad_3",
            part_build_id=manifest.build_id,
            artifact_role="coupon",
            variant_label="nonexistent",
            printer_profile_id=PROFILE.id,
            material="PLA",
            print_orientation="flat_front",
            slicer_profile="0.20mm_standard",
            seats_fully=True,
            play_removed=True,
            removable_by_hand=True,
            verdict="PASS",
        )
        with pytest.raises(ValueError, match="does not exist in build"):
            record_print_trial(conn, bad_variant)

        # 4. Recording a full_part trial against a coupons-only build is rejected
        wrong_role = PrintTrialRecord(
            id="trl_bad_4",
            part_build_id=manifest.build_id,
            artifact_role="full_part",
            variant_label="full_shim",
            printer_profile_id=PROFILE.id,
            material="PLA",
            print_orientation="flat_front",
            slicer_profile="0.20mm_standard",
            seats_fully=True,
            play_removed=True,
            removable_by_hand=True,
            verdict="PASS",
        )
        with pytest.raises(ValueError, match="does not exist in build"):
            record_print_trial(conn, wrong_role)

        # 5. Valid override with explicit reason succeeds (e.g. downgrading to FAIL)
        override_ok = PrintTrialRecord(
            id="trl_override_1",
            part_build_id=manifest.build_id,
            artifact_role="coupon",
            variant_label="nominal",
            printer_profile_id=PROFILE.id,
            material="PLA",
            print_orientation="flat_front",
            slicer_profile="0.20mm_standard",
            seats_fully=True,
            play_removed=True,
            removable_by_hand=False,
            verdict="FAIL",
            verdict_override_reason="Lip cracked during removal",
        )
        record_print_trial(conn, override_ok)
        saved = list_print_trials(conn, part_build_id=manifest.build_id)
        assert len(saved) == 1
        assert saved[0].verdict == "FAIL"
        assert saved[0].verdict_override_reason == "Lip cracked during removal"
    finally:
        conn.close()


def test_upgrade_from_3684f61_schema_and_pre_upgrade_manifest(tmp_path: Path):
    """Existing 3684f61 forge.db migrates cleanly and reads pre-upgrade v0.1.0 manifests."""
    import json

    db_path = tmp_path / "legacy_3684f61.db"
    raw = sqlite3.connect(db_path)
    # Exact schema from commit 3684f61 (no source_coupon_trial_id, no verdict_override_reason, user_version=0)
    raw.executescript(PASSPORT_SCHEMA)
    raw.executescript(
        """
        CREATE TABLE printer_profiles (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, nozzle_diameter_mm REAL NOT NULL,
            min_wall_perimeters INTEGER NOT NULL, min_wall_mm REAL NOT NULL,
            u_print_mm REAL NOT NULL, material TEXT NOT NULL,
            slicer_profile TEXT NOT NULL, layer_height_mm REAL NOT NULL,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE part_builds (
            id TEXT PRIMARY KEY, template_name TEXT NOT NULL, template_version TEXT NOT NULL,
            params_hash TEXT NOT NULL, printer_profile_id TEXT NOT NULL,
            all_gates_passed INTEGER NOT NULL, manifest_json TEXT NOT NULL,
            evidence_ids_json TEXT NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE print_trials (
            id TEXT PRIMARY KEY, part_build_id TEXT NOT NULL,
            artifact_role TEXT NOT NULL CHECK (artifact_role IN ('coupon', 'full_part')),
            variant_label TEXT NOT NULL, printer_profile_id TEXT NOT NULL,
            material TEXT NOT NULL, print_orientation TEXT NOT NULL,
            slicer_profile TEXT NOT NULL, slicer_estimate_seconds INTEGER,
            seats_fully INTEGER NOT NULL, play_removed INTEGER NOT NULL,
            removable_by_hand INTEGER NOT NULL,
            verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'FAIL', 'NEEDS_ADJUSTMENT')),
            notes TEXT NOT NULL DEFAULT '', recorded_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (part_build_id) REFERENCES part_builds(id)
        );
        CREATE TABLE unsupported_requests (
            id TEXT PRIMARY KEY, part_type TEXT, description TEXT NOT NULL,
            measurements_json TEXT NOT NULL, reason TEXT NOT NULL,
            logged_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        """
    )

    # Pre-upgrade v0.1.0 manifest JSON (missing lateral/depth margins, fit_readiness, next_step)
    legacy_manifest = {
        "schema_version": "0.1.0",
        "build_id": "bld_legacy_001",
        "template_name": "cradle_shim",
        "template_version": "1.0.0",
        "created_at_utc": "2026-12-05T07:40:00+00:00",
        "params_hash": "deadbeef01234567",
        "printer_profile": PROFILE.model_dump(mode="json"),
        "inputs": {
            "usable_opening_mm": 17.0,
            "opening_u_mm": 0.5,
            "device_thickness_mm": 11.4,
            "device_u_mm": 0.3,
            "slot_width_mm": 78.0,
            "slot_width_u_mm": 0.5,
            "insertion_depth_mm": 28.0,
            "insertion_depth_u_mm": 0.5,
            "charging_required": False,
            "bottom_cable_cutout_width_mm": None,
            "retainer_lip": True,
            "target_clearance_mm": None,
            "evidence_ids": ["ev_legacy_1"],
        },
        "clearance_plan": {
            "interface_name": "cradle_depth_shim",
            "basis": "total",
            "sign_convention": "remaining_clearance_mm = measured_gap_mm - printed_shim_thickness_mm",
            "gap_nom_mm": 5.6,
            "gap_min_mm": 4.8,
            "gap_max_mm": 6.4,
            "target_clearance_mm": 0.4,
            "min_safe_clearance_mm": 0.1,
            "max_acceptable_play_mm": 1.5,
            "effective_min_wall_mm": 1.2,
            "u_print_mm": 0.2,
            "nominal_shim_thickness_mm": 5.2,
            "remaining_clearance_nom_mm": 0.4,
            "remaining_clearance_min_mm": -0.6,
            "remaining_clearance_max_mm": 1.4,
            "worst_case_guaranteed_clear": False,
            "binding_risk": True,
            "shim_width_mm": 77.4,
            "shim_height_mm": 28.0,
            "cable_cutout_width_mm": None,
            "retainer_lip_height_mm": 2.0,
            "retainer_lip_depth_mm": 2.0,
            "lead_in_chamfer_mm": 0.6,
            "feasible": True,
            "blocking_reasons": [],
            "warnings": [],
            "coupon_variants": [],
            "coupon_claim": {
                "template_name": "cradle_shim",
                "reproduced_features": ["full_mating_shim_thickness"],
                "non_reproduced_features": ["full_slot_width_lateral_fit"],
                "print_orientation": "flat_front",
                "insertion_length_mm": 28.0,
                "coupon_width_mm": 18.0,
                "claim_statement": "legacy claim",
                "slicer_estimate_required": True,
            },
        },
        "artifacts": [
            {
                "label": "coupon_looser_0p4mm",
                "role": "coupon",
                "shim_thickness_mm": 4.8,
                "stl_path": "/tmp/coupon_looser_0p4mm.stl",
                "step_path": None,
                "cad_backend": "build123d",
                "gate_report": {
                    "artifact_label": "coupon_looser_0p4mm",
                    "artifact_role": "coupon",
                    "passed": True,
                    "effective_min_wall_mm": 1.2,
                    "feature_checks": [],
                    "mesh_check": {
                        "engine": "trimesh",
                        "is_watertight": True,
                        "is_winding_consistent": True,
                        "is_volume": True,
                        "volume_mm3": 2500.0,
                        "bbox_mm": [18.0, 28.0, 6.8],
                        "expected_bbox_mm": [18.0, 28.0, 6.8],
                        "bbox_within_tolerance": True,
                        "triangle_count": 28,
                    },
                    "visual_critique": None,
                    "failure_reasons": [],
                },
            }
        ],
        "evidence_ids": ["ev_legacy_1"],
        "all_gates_passed": True,
    }
    with raw:
        raw.execute(
            "INSERT INTO part_builds (id, template_name, template_version, params_hash, "
            "printer_profile_id, all_gates_passed, manifest_json, evidence_ids_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "bld_legacy_001",
                "cradle_shim",
                "1.0.0",
                "deadbeef01234567",
                PROFILE.id,
                1,
                json.dumps(legacy_manifest),
                '["ev_legacy_1"]',
            ),
        )
        raw.execute(
            "INSERT INTO print_trials (id, part_build_id, artifact_role, variant_label, "
            "printer_profile_id, material, print_orientation, slicer_profile, "
            "slicer_estimate_seconds, seats_fully, play_removed, removable_by_hand, verdict, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "trl_legacy_coupon",
                "bld_legacy_001",
                "coupon",
                "looser_0p4mm",
                PROFILE.id,
                PROFILE.material,
                "flat_front",
                PROFILE.slicer_profile,
                380,
                1,
                1,
                1,
                "PASS",
                "Recorded before upgrade",
            ),
        )
        # Contradictory legacy row accepted by 3684f61 (PASS with seats_fully=False)
        raw.execute(
            "INSERT INTO print_trials (id, part_build_id, artifact_role, variant_label, "
            "printer_profile_id, material, print_orientation, slicer_profile, "
            "slicer_estimate_seconds, seats_fully, play_removed, removable_by_hand, verdict, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "trl_legacy_contradictory",
                "bld_legacy_001",
                "coupon",
                "looser_0p4mm",
                PROFILE.id,
                PROFILE.material,
                "flat_front",
                PROFILE.slicer_profile,
                380,
                0,
                0,
                0,
                "PASS",
                "Contradictory pre-upgrade row",
            ),
        )
    raw.close()

    # Open through Spider Forge connect() -> migrates schema and reads pre-upgrade manifest
    conn = connect(db_path)
    try:
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        assert user_ver == CURRENT_DB_SCHEMA_VERSION

        loaded = get_part_build(conn, "bld_legacy_001")
        assert loaded is not None
        assert loaded.fit_readiness == "COUPON_REQUIRED"
        # Backfilled lateral clearance exposes the legacy -0.1 mm interference
        assert loaded.clearance_plan.lateral_clearance_min_mm == -0.1
        assert loaded.clearance_plan.lateral_binding_risk is True

        # Both legacy trials remain readable; the contradictory row exposes its inconsistency
        trials = list_print_trials(conn, part_build_id="bld_legacy_001")
        assert len(trials) == 2
        by_id = {t.id: t for t in trials}
        assert by_id["trl_legacy_coupon"].legacy_unvalidated is False
        assert by_id["trl_legacy_coupon"].consistency_issues == []

        bad_legacy = by_id["trl_legacy_contradictory"]
        assert bad_legacy.verdict == "PASS"
        assert bad_legacy.seats_fully is False
        assert bad_legacy.legacy_unvalidated is True
        assert bad_legacy.consistency_issues

        # Contradictory legacy trial is ineligible for promotion
        with pytest.raises(ValueError, match="ineligible for promotion"):
            build_full_shim_from_trial(
                conn,
                trial_id="trl_legacy_contradictory",
                out_dir=tmp_path / "should_not_promote",
                policy=POLICY,
                force_stdlib_cad=True,
            )

        # New build saves cleanly into the migrated table
        new_inp = CradleShimInput(
            usable_opening_mm=17.0,
            device_thickness_mm=11.4,
            slot_width_mm=78.0,
            insertion_depth_mm=28.0,
        )
        new_manifest = build_cradle_shim_bundle(
            new_inp, PROFILE, POLICY, tmp_path / "post_upgrade", force_stdlib_cad=True
        )
        save_part_build(conn, new_manifest)

        # Promoting the legacy 28.0 mm square-edged coupon retains history but withholds READY_FROM_COUPON
        promoted = build_full_shim_from_trial(
            conn,
            trial_id="trl_legacy_coupon",
            out_dir=tmp_path / "promoted_from_legacy",
            policy=POLICY,
            force_stdlib_cad=True,
        )
        assert promoted.source_coupon_trial_id == "trl_legacy_coupon"
        assert promoted.artifacts[0].shim_thickness_mm == 4.8
        assert promoted.fit_readiness == "COUPON_REQUIRED"
        joined_geom = " ".join(promoted.geometry_mismatches)
        assert "insertion_length" in joined_geom and "28.00 mm" in joined_geom and "27.10 mm" in joined_geom
        assert "lead_in_chamfer" in joined_geom and "square/unverified" in joined_geom
    finally:
        conn.close()


def test_unsupported_requests_logged(tmp_path: Path):
    conn = connect(tmp_path / "forge.db")
    try:
        rid = log_unsupported_request(
            conn,
            part_type="d_shaft_knob",
            description="6 mm D-shaft replacement stove knob",
            measurements={"shaft_diameter_mm": 6.0},
            reason="No verified template yet",
        )
        row = conn.execute(
            "SELECT part_type, description FROM unsupported_requests WHERE id = ?", (rid,)
        ).fetchone()
        assert row["part_type"] == "d_shaft_knob"
        assert "D-shaft" in row["description"]
    finally:
        conn.close()
