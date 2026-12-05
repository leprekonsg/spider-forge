"""Tests for Phase-0 photo intake abstention gate, benchmark scorer, and paired trial-report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spider_forge.benchmark import load_cases, load_predictions, score_benchmark_suite
from spider_forge.cli import main as cli_main
from spider_forge.config import default_printer_profile, load_contract
from spider_forge.db import (
    connect,
    log_unsupported_request,
    paired_trial_report,
    record_print_trial,
    save_part_build,
)
from spider_forge.intake import (
    IntakeDimensionCandidate,
    PhotoIntakeExtract,
    extract_from_photo,
    gate_intake_extract,
)
from spider_forge.schemas import CradleShimInput, PrintTrialRecord
from spider_forge.templates.cradle_shim import (
    build_cradle_shim_bundle,
    build_full_shim_from_trial,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
POLICY = load_contract()
PROFILE = default_printer_profile(POLICY)


def test_intake_gate_converts_once_and_drops_obscured_ungrounded_conflicting():
    extract = PhotoIntakeExtract(
        part_type="cradle_shim",
        description="Desk cradle next to ruler",
        dimensions=[
            # Literal cm reading -> converted once by Python to 17.0 mm (never 170 mm)
            IntakeDimensionCandidate(
                key="usable_opening_mm",
                value_as_written=1.7,
                unit_as_written="cm",
                visual_cue="1.7 cm between inner slot walls",
            ),
            # Literal inch reading -> converted once to 25.4 mm
            IntakeDimensionCandidate(
                key="custom_ref_mm",
                value_as_written=1.0,
                unit_as_written="in",
                visual_cue="1.0 in on imperial ruler",
            ),
            # Marked obscured -> MUST be dropped
            IntakeDimensionCandidate(
                key="insertion_depth_mm",
                value_as_written=28.0,
                unit_as_written="mm",
                visual_cue="guessed depth",
                is_obscured=True,
            ),
            # Empty visual_cue -> MUST be dropped as ungrounded
            IntakeDimensionCandidate(
                key="device_thickness_mm",
                value_as_written=11.4,
                unit_as_written="mm",
                visual_cue="",
                is_obscured=False,
            ),
            # Conflicting width readings (spread > 0.5 mm) -> both MUST be dropped
            IntakeDimensionCandidate(
                key="slot_width_mm",
                value_as_written=78.0,
                unit_as_written="mm",
                visual_cue="78 mm on top ruler",
            ),
            IntakeDimensionCandidate(
                key="slot_width_mm",
                value_as_written=80.5,
                unit_as_written="mm",
                visual_cue="80.5 mm on bottom edge",
            ),
        ],
        obscured_features=["insertion_depth_mm"],
    )

    gated = gate_intake_extract(extract, POLICY)
    assert gated.accepted_measurements == {
        "usable_opening_mm": 17.0,
        "custom_ref_mm": 25.4,
    }
    assert gated.route_decision.outcome == "MISSING_EVIDENCE"
    assert gated.route_decision.missing_keys == [
        "device_thickness_mm",
        "slot_width_mm",
        "insertion_depth_mm",
    ]
    reasons = {r.key: r.reason for r in gated.rejected_candidates}
    assert reasons["insertion_depth_mm"] == "marked_obscured"
    assert reasons["device_thickness_mm"] == "missing_visual_cue"
    assert reasons["slot_width_mm"] == "conflicting_candidates"


def test_extract_from_photo_offline_replay_and_upload_limits(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    replay_file = tmp_path / "replay.json"
    replay_file.write_text(
        PhotoIntakeExtract(
            part_type="cradle_shim",
            description="Replayed photo",
            dimensions=[
                IntakeDimensionCandidate(
                    key="slot_width_mm",
                    value_as_written=78.0,
                    unit_as_written="mm",
                    visual_cue="78 mm on steel ruler",
                )
            ],
            obscured_features=["usable_opening_mm"],
        ).model_dump_json(),
        encoding="utf-8",
    )

    out = extract_from_photo(tmp_path / "does_not_need_to_exist.jpg", replay_path=replay_file)
    assert out.part_type == "cradle_shim"
    assert out.dimensions[0].value_as_written == 78.0

    # Without replay_path while OFFLINE_REPLAY=1 -> raises RuntimeError
    with pytest.raises(RuntimeError, match="OFFLINE_REPLAY=1"):
        extract_from_photo(tmp_path / "x.jpg")

    # Live path enforces 5 MB cap before touching SDK
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-not-a-real-key")
    big_img = tmp_path / "too_big.jpg"
    big_img.write_bytes(b"\x00" * (5 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="exceeds"):
        extract_from_photo(big_img)


def test_phase0_benchmark_scorer_and_eval_intake_cli(tmp_path: Path, capsys):
    cases_path = REPO_ROOT / "benchmarks" / "sample_intake_case.json"
    preds_path = REPO_ROOT / "benchmarks" / "sample_predictions_replay.json"

    cases = load_cases(cases_path)
    preds = load_predictions(preds_path)
    summary = score_benchmark_suite(cases, preds, POLICY)

    assert summary.cases_evaluated == 1
    assert summary.photo_variants_evaluated == 2
    assert summary.total_hidden_features == 5
    assert summary.total_unsupported_accepted == 0
    assert summary.unsupported_dimension_acceptance_rate == 0.0
    assert summary.route_accuracy == 1.0
    assert summary.followup_question_recall == 1.0
    # Visible errors: usable_opening (0.0), slot_width visible (0.2), slot_width obscured (0.0) -> 0.066667
    assert summary.visible_dimension_mae_mm == pytest.approx(0.2 / 3.0, abs=1e-5)

    # CLI exits 0 with --fail-on-unsupported on clean replay
    rc_ok = cli_main(
        [
            "eval-intake",
            "--cases", str(cases_path),
            "--predictions", str(preds_path),
            "--fail-on-unsupported",
        ]
    )
    assert rc_ok == 0
    cli_summary = json.loads(capsys.readouterr().out)
    assert cli_summary["unsupported_dimension_acceptance_rate"] == 0.0

    # Leaky prediction: accepts an obscured hidden feature with fabricated visual_cue
    leaky_raw = json.loads(preds_path.read_text(encoding="utf-8"))
    leaky_raw["cradle_shim_desk_01"]["obscured"]["dimensions"].append(
        {
            "key": "insertion_depth_mm",
            "value_as_written": 25.0,
            "unit_as_written": "mm",
            "uncertainty_mm": 0.5,
            "visual_cue": "estimated from front height",
            "is_obscured": False,
        }
    )
    leaky_raw["cradle_shim_desk_01"]["obscured"]["obscured_features"].remove("insertion_depth_mm")
    leaky_path = tmp_path / "leaky_preds.json"
    leaky_path.write_text(json.dumps(leaky_raw), encoding="utf-8")

    rc_fail = cli_main(
        [
            "eval-intake",
            "--cases", str(cases_path),
            "--predictions", str(leaky_path),
            "--fail-on-unsupported",
        ]
    )
    assert rc_fail == 1
    leaky_summary = json.loads(capsys.readouterr().out)
    assert leaky_summary["total_unsupported_accepted"] == 1
    assert leaky_summary["unsupported_dimension_acceptance_rate"] == pytest.approx(0.2)


def test_paired_trial_report_flags_coupon_pass_full_part_fail_discrepancy(tmp_path: Path, capsys):
    db_path = tmp_path / "forge.db"
    conn = connect(db_path)
    try:
        inp = CradleShimInput(
            usable_opening_mm=17.0,
            opening_u_mm=0.5,
            device_thickness_mm=11.4,
            device_u_mm=0.3,
            slot_width_mm=78.0,
            insertion_depth_mm=28.0,
        )
        coupons_manifest = build_cradle_shim_bundle(
            inp, PROFILE, POLICY, tmp_path / "coupons", coupons_only=True, force_stdlib_cad=True
        )
        save_part_build(conn, coupons_manifest)

        coupon_trial = PrintTrialRecord(
            id="trl_c_pass",
            part_build_id=coupons_manifest.build_id,
            artifact_role="coupon",
            variant_label="looser_0p4mm",
            printer_profile_id=PROFILE.id,
            material=PROFILE.material,
            print_orientation="flat_front",
            slicer_profile=PROFILE.slicer_profile,
            slicer_estimate_seconds=410,
            seats_fully=True,
            play_removed=True,
            removable_by_hand=True,
            verdict="PASS",
        )
        record_print_trial(conn, coupon_trial)

        promoted = build_full_shim_from_trial(
            conn,
            trial_id="trl_c_pass",
            out_dir=tmp_path / "final",
            policy=POLICY,
            force_stdlib_cad=True,
        )

        # 1. Matched-condition failure: PLA coupon PASS -> PLA full shim NEEDS_ADJUSTMENT
        full_trial_matched = PrintTrialRecord(
            id="trl_f_adj",
            part_build_id=promoted.build_id,
            artifact_role="full_part",
            variant_label="full_shim",
            printer_profile_id=PROFILE.id,
            material=PROFILE.material,
            print_orientation="flat_front",
            slicer_profile=PROFILE.slicer_profile,
            slicer_estimate_seconds=1400,
            seats_fully=True,
            play_removed=True,
            removable_by_hand=False,
            verdict="NEEDS_ADJUSTMENT",
            notes="Binds laterally at full width despite passing 18 mm coupon.",
        )
        record_print_trial(conn, full_trial_matched)

        # 2. Actual print-condition drift: operator prints promoted PLA shim in PETG + on_edge and it fails
        full_trial_petg = PrintTrialRecord(
            id="trl_f_petg",
            part_build_id=promoted.build_id,
            artifact_role="full_part",
            variant_label="full_shim",
            printer_profile_id=PROFILE.id,
            material="PETG",
            print_orientation="on_edge",
            slicer_profile=PROFILE.slicer_profile,
            slicer_estimate_seconds=1500,
            seats_fully=False,
            play_removed=False,
            removable_by_hand=False,
            verdict="FAIL",
            notes="Printed in PETG on_edge instead of PLA flat_front.",
        )
        record_print_trial(conn, full_trial_petg)

        log_unsupported_request(
            conn,
            part_type="d_shaft_knob",
            description="Replacement amp knob",
            measurements={},
            reason="No template yet",
        )
        report = paired_trial_report(conn)
        assert report["coupon_to_full_part_discrepancies"] == 1
        assert report["mismatched_condition_failures"] == 1
        assert report["total_failed_full_part_after_coupon_pass"] == 2
        assert report["unsupported_request_counts"] == {"d_shaft_knob": 1}

        by_tid = {p["full_part_trial_id"]: p for p in report["paired_outcomes"]}
        assert by_tid["trl_f_adj"]["matched_condition_discrepancy"] is True
        assert by_tid["trl_f_adj"]["mismatched_condition_failure"] is False
        assert by_tid["trl_f_adj"]["recorded_trial_condition_mismatches"] == []

        petg_row = by_tid["trl_f_petg"]
        assert petg_row["coupon_passed_full_part_failed"] is True
        assert petg_row["matched_condition_discrepancy"] is False
        assert petg_row["mismatched_condition_failure"] is True
        assert petg_row["promotion_print_condition_mismatches"] == []
        joined_diffs = " ".join(petg_row["recorded_trial_condition_mismatches"])
        assert "material" in joined_diffs and "PLA" in joined_diffs and "PETG" in joined_diffs
        assert "print_orientation" in joined_diffs and "on_edge" in joined_diffs
    finally:
        conn.close()

    rc = cli_main(["trial-report", "--db", str(db_path)])
    assert rc == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["coupon_to_full_part_discrepancies"] == 1
    assert cli_report["mismatched_condition_failures"] == 1


def test_intake_photo_cli_incomplete_photo_to_answered_coupon_build(
    tmp_path: Path, monkeypatch, capsys
):
    """End-to-end Weekend-2 demo: incomplete photo -> asks missing dims -> user answers -> builds coupons."""
    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    replay_path = tmp_path / "incomplete_cradle.json"
    replay_path.write_text(
        json.dumps(
            {
                "part_type": "cradle_shim",
                "description": "Top-down cradle photo next to metric ruler",
                "charging_required": False,
                "dimensions": [
                    {
                        "key": "usable_opening_mm",
                        "value_as_written": 1.7,
                        "unit_as_written": "cm",
                        "uncertainty_mm": 0.5,
                        "visual_cue": "1.7 cm on metric ruler",
                        "is_obscured": False,
                    },
                    {
                        "key": "slot_width_mm",
                        "value_as_written": 78.0,
                        "unit_as_written": "mm",
                        "uncertainty_mm": 0.5,
                        "visual_cue": "78 mm across slot",
                        "is_obscured": False,
                    },
                ],
                "obscured_features": ["device_thickness_mm", "insertion_depth_mm"],
            }
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "forge.db"

    # Step 1: Incomplete photo -> MISSING_EVIDENCE with exact questions, no build
    rc_miss = cli_main(["intake-photo", "--replay", str(replay_path), "--db", str(db_path)])
    assert rc_miss == 2
    out_miss = json.loads(capsys.readouterr().out)
    assert out_miss["accepted_from_photo"] == {"usable_opening_mm": 17.0, "slot_width_mm": 78.0}
    assert out_miss["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert out_miss["route_decision"]["missing_keys"] == [
        "device_thickness_mm",
        "insertion_depth_mm",
    ]
    assert out_miss["build_manifest"] is None

    # Step 2: Provide the two missing measurements -> TEMPLATE_MATCH + builds coupons linked to evidence
    out_dir = tmp_path / "coupons_from_photo"
    rc_ok = cli_main(
        [
            "intake-photo",
            "--replay", str(replay_path),
            "--answer", "device_thickness_mm=11.4",
            "--answer", "insertion_depth_mm=28.0",
            "--db", str(db_path),
            "--build-out-dir", str(out_dir),
        ]
    )
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert len(out_ok["evidence_ids"]) == 4
    manifest = out_ok["build_manifest"]
    assert manifest is not None
    assert manifest["all_gates_passed"] is True
    assert manifest["evidence_ids"] == out_ok["evidence_ids"]
    assert len(manifest["artifacts"]) == 3
    assert (out_dir / "manifest.json").exists()


def test_intake_photo_preserves_provenance_without_explicit_db_and_rejects_bundle(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setenv("OFFLINE_REPLAY", "1")

    # 1. Benchmark bundle JSON must be rejected with a format error (not silently UNSUPPORTED_GEOMETRY)
    bundle_path = REPO_ROOT / "benchmarks" / "sample_predictions_replay.json"
    rc_bundle = cli_main(["intake-photo", "--replay", str(bundle_path)])
    assert rc_bundle == 1
    assert "ERROR:" in capsys.readouterr().err

    # 2. Single-photo fixture with --build-out-dir and NO --db persists evidence into <out-dir>/forge.db
    single_photo = REPO_ROOT / "benchmarks" / "sample_photo_replay.json"
    out_dir = tmp_path / "auto_db_build"
    rc_ok = cli_main(
        [
            "intake-photo",
            "--replay", str(single_photo),
            "--answer", "device_thickness_mm=11.4",
            "--answer", "insertion_depth_mm=28.0",
            "--build-out-dir", str(out_dir),
        ]
    )
    assert rc_ok == 0
    payload = json.loads(capsys.readouterr().out)
    manifest = payload["build_manifest"]
    assert manifest is not None
    assert len(manifest["evidence_ids"]) == 4

    # Verify every evidence_id in manifest resolves to its recorded photo/user row in <out-dir>/forge.db
    conn = connect(out_dir / "forge.db")
    try:
        rows = {
            r["id"]: (r["predicate"], json.loads(r["value_json"]), r["source"])
            for r in conn.execute("SELECT id, predicate, value_json, source FROM evidence").fetchall()
        }
        assert set(manifest["evidence_ids"]) == set(rows.keys())
        by_pred = {pred: (val, src) for pred, val, src in rows.values()}
        assert by_pred["usable_opening_mm"] == (17.0, "MODEL_PHOTO_READ")
        assert by_pred["slot_width_mm"] == (78.0, "MODEL_PHOTO_READ")
        assert by_pred["device_thickness_mm"] == (11.4, "USER_MEASUREMENT")
        assert by_pred["insertion_depth_mm"] == (28.0, "USER_MEASUREMENT")
    finally:
        conn.close()


def test_intake_photo_returns_exit_1_when_requested_build_fails_gates(
    tmp_path: Path, monkeypatch, capsys
):
    """If --build-out-dir produces a BLOCKED manifest (all_gates_passed=False), exit code MUST be 1."""
    import spider_forge.cli as cli_mod

    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    real_builder = cli_mod.build_cradle_shim_bundle

    def _failing_gate_builder(*args, **kwargs):
        manifest = real_builder(*args, **kwargs)
        manifest.artifacts[0].gate_report.passed = False
        manifest.artifacts[0].gate_report.failure_reasons = ["mesh:not_watertight"]
        manifest.all_gates_passed = False
        manifest.fit_readiness = "BLOCKED"
        manifest.next_step = "Blocked by failing CAD gate."
        return manifest

    monkeypatch.setattr(cli_mod, "build_cradle_shim_bundle", _failing_gate_builder)

    single_photo = REPO_ROOT / "benchmarks" / "sample_photo_replay.json"
    out_dir = tmp_path / "blocked_build"
    rc = cli_main(
        [
            "intake-photo",
            "--replay", str(single_photo),
            "--answer", "device_thickness_mm=11.4",
            "--answer", "insertion_depth_mm=28.0",
            "--build-out-dir", str(out_dir),
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert payload["build_manifest"]["all_gates_passed"] is False
    assert payload["build_manifest"]["fit_readiness"] == "BLOCKED"
