"""Tests for Compatibility Passport (`spec-pass`) bridge and full 12-case Phase-0 benchmark."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from spider_forge.cli import main as cli_main
from spider_forge.db import PASSPORT_SCHEMA

REPO_ROOT = Path(__file__).resolve().parent.parent


def _create_spec_pass_db(path: Path) -> dict[str, str]:
    """Create a realistic Compatibility Passport SQLite DB with two configs & listings."""
    conn = sqlite3.connect(path)
    conn.executescript(PASSPORT_SCHEMA)
    with conn:
        conn.execute(
            "INSERT INTO objects (id, name, object_type, variant) VALUES "
            "('dev_phone', 'Pixel 9', 'device', 'std'),"
            "('case_rugged', 'Rugged Case', 'case_boot', 'rugged'),"
            "('case_slim', 'Slim Case', 'case_boot', 'slim'),"
            "('cradle_1', 'Desk Dock', 'cradle', 'std')"
        )
        conn.execute(
            "INSERT INTO configurations "
            "(id, label, units, device_id, case_boot_id, cable_id, cradle_id, orientation, charging_required, is_active_desk, revision) "
            "VALUES "
            "('cfg_rugged', 'Desk Rugged Dock', 1, 'dev_phone', 'case_rugged', 'c1', 'cradle_1', 'portrait', 1, 1, 1),"
            "('cfg_slim', 'Slim Nightstand', 1, 'dev_phone', 'case_slim', 'c1', 'cradle_1', 'portrait', 0, 0, 1)"
        )
        conn.execute(
            "INSERT INTO listings (id, revision, title, source_kind, extracted_json) VALUES "
            "('lst_primary', 1, 'Desk Dock 17mm', 'replay', '{}'),"
            "('lst_alt', 1, 'Wide Dock 19.5mm', 'replay', '{}')"
        )
        # Superseded thickness row (must be ignored!)
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) VALUES "
            "('ev_old_thick', 'total_thickness_mm', '{\"case_boot_id\":\"case_rugged\",\"device_id\":\"dev_phone\"}', "
            "'14.9', 'mm', 0.5, 'USER_MEASUREMENT', 'old', 'SUPERSEDED', 1)"
        )
        # Valid thickness rows for rugged & slim configs
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) VALUES "
            "('ev_rugged_thick', 'total_thickness_mm', '{\"case_boot_id\":\"case_rugged\",\"device_id\":\"dev_phone\"}', "
            "'11.4', 'mm', 0.3, 'USER_MEASUREMENT', 'caliper', 'VALID', 2),"
            "('ev_slim_thick', 'total_thickness_mm', '{\"case_boot_id\":\"case_slim\",\"device_id\":\"dev_phone\"}', "
            "'9.2', 'mm', 0.25, 'USER_MEASUREMENT', 'caliper', 'VALID', 3)"
        )
        # Valid usable_opening_mm rows for primary and alt listings
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, applied_source_bound_mm, source, read_label, status, seq) VALUES "
            "('ev_lst_primary_open', 'usable_opening_mm', '{\"listing_id\":\"lst_primary\"}', "
            "'17.0', 'mm', 0.5, NULL, 'SELLER_CLAIM', 'listing', 'VALID', 4),"
            "('ev_lst_alt_open', 'usable_opening_mm', '{\"listing_id\":\"lst_alt\"}', "
            "'19.5', 'mm', 0.4, 0.6, 'SELLER_CLAIM', 'listing', 'VALID', 5)"
        )
    conn.close()
    return {
        "rugged_thick": "ev_rugged_thick",
        "slim_thick": "ev_slim_thick",
        "primary_open": "ev_lst_primary_open",
        "alt_open": "ev_lst_alt_open",
    }


def test_import_passport_hydrates_missing_evidence_and_builds_with_provenance(tmp_path: Path, capsys):
    src_db = tmp_path / "spec_pass.db"
    forge_db = tmp_path / "forge.db"
    ev_ids = _create_spec_pass_db(src_db)

    # 1. Import active desk config (cfg_rugged, charging_required=1) with --listing-id lst_primary -> MISSING_EVIDENCE
    rc1 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--listing-id", "lst_primary",
            "--build-out-dir", str(tmp_path / "blocked_out"),
        ]
    )
    assert rc1 == 2
    out1 = json.loads(capsys.readouterr().out)
    assert out1["imported"]["configurations"] == 2
    assert out1["hydration"]["config_id"] == "cfg_rugged"
    assert out1["hydration"]["charging_required"] is True
    assert out1["hydration"]["measurements"]["device_thickness_mm"] == 11.4
    assert out1["hydration"]["measurements"]["usable_opening_mm"] == 17.0
    assert set(out1["hydration"]["route_decision"]["missing_keys"]) == {
        "slot_width_mm",
        "insertion_depth_mm",
        "bottom_cable_cutout_width_mm",
    }
    assert out1["build_manifest"] is None

    # 2. Supply the three missing measurements -> TEMPLATE_MATCH + gated coupon bundle carrying original Passport evidence_ids
    rc2 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--listing-id", "lst_primary",
            "--answer", "slot_width_mm=78.0",
            "--answer", "insertion_depth_mm=28.0",
            "--answer", "bottom_cable_cutout_width_mm=16.0",
            "--build-out-dir", str(tmp_path / "built_out"),
            "--coupons-only",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["hydration"]["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    manifest = out2["build_manifest"]
    assert manifest is not None
    assert manifest["all_gates_passed"] is True
    assert manifest["inputs"]["charging_required"] is True
    assert manifest["inputs"]["bottom_cable_cutout_width_mm"] == 16.0
    assert ev_ids["rugged_thick"] in manifest["evidence_ids"]
    assert ev_ids["primary_open"] in manifest["evidence_ids"]
    assert len(manifest["evidence_ids"]) == 5

    # 3. Target secondary config (cfg_slim, charging_required=0) + lst_alt (uses applied_source_bound_mm=0.6)
    rc3 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(tmp_path / "forge_slim.db"),
            "--config-id", "cfg_slim",
            "--listing-id", "lst_alt",
        ]
    )
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["hydration"]["config_id"] == "cfg_slim"
    assert out3["hydration"]["charging_required"] is False
    assert out3["hydration"]["measurements"]["device_thickness_mm"] == 9.2
    assert out3["hydration"]["measurements"]["usable_opening_mm"] == 19.5
    assert out3["hydration"]["uncertainties_mm"]["usable_opening_mm"] == 0.6
    assert "bottom_cable_cutout_width_mm" not in out3["hydration"]["route_decision"]["missing_keys"]

    # 4. Unknown --config-id or --listing-id exits cleanly with code 1
    assert cli_main(["import-passport", "--source-db", str(src_db), "--db", str(forge_db), "--config-id", "nope"]) == 1
    assert cli_main(["import-passport", "--source-db", str(src_db), "--db", str(forge_db), "--listing-id", "nope"]) == 1


def test_phase0_twelve_case_benchmark_pack_scores_perfect_abstention_and_routing(capsys):
    rc = cli_main(
        [
            "eval-intake",
            "--cases", str(REPO_ROOT / "benchmarks" / "phase0_cases.json"),
            "--predictions", str(REPO_ROOT / "benchmarks" / "phase0_predictions_replay.json"),
            "--fail-on-unsupported",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["cases_evaluated"] == 12
    assert summary["photo_variants_evaluated"] == 17
    assert summary["total_hidden_features"] >= 14
    assert summary["total_unsupported_accepted"] == 0
    assert summary["unsupported_dimension_acceptance_rate"] == 0.0
    assert summary["route_accuracy"] == 1.0
    assert summary["followup_question_recall"] == 1.0
    assert summary["visible_dimension_mae_mm"] is not None
    assert summary["visible_dimension_mae_mm"] < 0.05


def test_phase0_real_pilot_photos_are_valid_and_attributed():
    from spider_forge.benchmark import load_cases
    from spider_forge.intake import validate_photo_bytes

    cases = load_cases(REPO_ROOT / "benchmarks" / "phase0_real_pilot_cases.json")
    sources_md = (REPO_ROOT / "benchmarks" / "SOURCES.md").read_text(encoding="utf-8")
    assert len(cases) == 10

    checked = 0
    for case in cases:
        for pair in case.photo_pairs:
            img_path = REPO_ROOT / "benchmarks" / pair.image_ref
            assert img_path.is_file(), f"Missing pilot photo: {img_path}"
            validate_photo_bytes(img_path.read_bytes(), "image/jpeg")
            assert pair.image_ref in sources_md, f"Missing attribution in SOURCES.md for {pair.image_ref}"
            checked += 1
    assert checked == 12
