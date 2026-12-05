"""Tests for shared SQLite Passport schema, separate trial logging, and unsupported logs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from spider_forge.config import default_printer_profile, load_contract
from spider_forge.db import (
    PASSPORT_SCHEMA,
    connect,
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
from spider_forge.templates.cradle_shim import build_cradle_shim_bundle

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
