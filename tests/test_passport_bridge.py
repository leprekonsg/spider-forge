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

    # 3. Target secondary config (cfg_slim, charging_required=0) + lst_alt IN THE SAME forge_db:
    #    must NOT leak slot_width_mm, insertion_depth_mm, or bottom_cable_cutout_width_mm from cfg_rugged/lst_primary!
    rc3 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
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
    assert "slot_width_mm" not in out3["hydration"]["measurements"]
    assert "insertion_depth_mm" not in out3["hydration"]["measurements"]
    assert "bottom_cable_cutout_width_mm" not in out3["hydration"]["measurements"]
    assert out3["hydration"]["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert set(out3["hydration"]["route_decision"]["missing_keys"]) == {
        "slot_width_mm",
        "insertion_depth_mm",
    }
    assert "bottom_cable_cutout_width_mm" not in out3["hydration"]["route_decision"]["missing_keys"]

    # 3b. Re-requesting cfg_rugged + lst_primary in the same forge_db still finds its own scoped follow-ups
    rc3b = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
        ]
    )
    assert rc3b == 0
    out3b = json.loads(capsys.readouterr().out)
    assert out3b["hydration"]["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert out3b["hydration"]["measurements"]["slot_width_mm"] == 78.0
    assert out3b["hydration"]["measurements"]["insertion_depth_mm"] == 28.0
    assert out3b["hydration"]["measurements"]["bottom_cable_cutout_width_mm"] == 16.0

    # 4. Unknown --config-id or --listing-id exits cleanly with code 1
    assert cli_main(["import-passport", "--source-db", str(src_db), "--db", str(forge_db), "--config-id", "nope"]) == 1
    assert cli_main(["import-passport", "--source-db", str(src_db), "--db", str(forge_db), "--listing-id", "nope"]) == 1


def test_passport_missing_thickness_never_falls_back_to_another_config(tmp_path: Path, capsys):
    src_db = tmp_path / "spec_pass.db"
    forge_db = tmp_path / "forge.db"
    _create_spec_pass_db(src_db)

    # Mark slim case's thickness SUPERSEDED while rugged case's 11.4 mm remains VALID
    with sqlite3.connect(src_db) as conn:
        conn.execute("UPDATE evidence SET status = 'SUPERSEDED' WHERE id = 'ev_slim_thick'")

    rc = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_slim",
            "--listing-id", "lst_alt",
            "--answer", "slot_width_mm=76.0",
            "--answer", "insertion_depth_mm=26.0",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    hydration = out["hydration"]
    assert "device_thickness_mm" not in hydration["measurements"]
    assert "ev_rugged_thick" not in hydration["evidence_ids"]
    assert hydration["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert hydration["route_decision"]["missing_keys"] == ["device_thickness_mm"]


def test_passport_opening_honors_current_revision_hull_and_disjoint_conflicts(tmp_path: Path, capsys):
    src_db = tmp_path / "spec_pass.db"
    forge_db = tmp_path / "forge.db"
    _create_spec_pass_db(src_db)

    # 1. Advance lst_primary to revision 2 with NO rev-2 opening claim -> must NOT use rev-1 claim!
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "UPDATE evidence SET dependencies_json = '{\"listing_id\":\"lst_primary\",\"revision\":1}' "
            "WHERE id = 'ev_lst_primary_open'"
        )
        conn.execute(
            "INSERT INTO listings (id, revision, title, source_kind, extracted_json) VALUES "
            "('lst_primary', 2, 'Desk Dock edited', 'replay', '{}')"
        )

    rc1 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
            "--answer", "slot_width_mm=78.0",
            "--answer", "insertion_depth_mm=28.0",
            "--answer", "bottom_cable_cutout_width_mm=16.0",
        ]
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    h1 = out1["hydration"]
    assert h1["listing_revision"] == 2
    assert "usable_opening_mm" not in h1["measurements"]
    assert "ev_lst_primary_open" not in h1["evidence_ids"]
    assert h1["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert h1["route_decision"]["missing_keys"] == ["usable_opening_mm"]

    # 2. Add two overlapping VALID claims on rev 2: 17.0 ± 0.5 ([16.5, 17.5]) and 17.4 ± 0.5 ([16.9, 17.9])
    #    Combined hull: [16.5, 17.9] -> midpoint 17.2 mm, half-width 0.7 mm, BOTH evidence IDs carried.
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) VALUES "
            "('ev_rev2_c1', 'usable_opening_mm', '{\"listing_id\":\"lst_primary\",\"revision\":2,\"origin\":\"extraction\"}', "
            "'17.0', 'mm', 0.5, 'SELLER_CLAIM', 'listing', 'VALID', 10),"
            "('ev_rev2_c2', 'usable_opening_mm', '{\"listing_id\":\"lst_primary\",\"revision\":2,\"origin\":\"reply\"}', "
            "'17.4', 'mm', 0.5, 'SELLER_CLAIM', 'reply', 'VALID', 11)"
        )

    rc2 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    h2 = out2["hydration"]
    assert h2["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert h2["measurements"]["usable_opening_mm"] == 17.2
    assert h2["uncertainties_mm"]["usable_opening_mm"] == 0.7
    assert h2["opening_evidence_ids"] == ["ev_rev2_c1", "ev_rev2_c2"]
    assert "ev_rev2_c1" in h2["evidence_ids"]
    assert "ev_rev2_c2" in h2["evidence_ids"]
    assert h2["opening_conflict"] is None

    # 3. Advance to rev 3 with DISJOINT claims: 17.0 ± 0.5 ([16.5, 17.5]) and 19.0 ± 0.5 ([18.5, 19.5])
    #    Must refuse to accept either claim and ask for usable_opening_mm directly!
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "INSERT INTO listings (id, revision, title, source_kind, extracted_json) VALUES "
            "('lst_primary', 3, 'Desk Dock conflicting reply', 'replay', '{}')"
        )
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) VALUES "
            "('ev_rev3_c1', 'usable_opening_mm', '{\"listing_id\":\"lst_primary\",\"revision\":3,\"origin\":\"extraction\"}', "
            "'17.0', 'mm', 0.5, 'SELLER_CLAIM', 'listing', 'VALID', 20),"
            "('ev_rev3_c2', 'usable_opening_mm', '{\"listing_id\":\"lst_primary\",\"revision\":3,\"origin\":\"reply\"}', "
            "'19.0', 'mm', 0.5, 'SELLER_CLAIM', 'reply', 'VALID', 21)"
        )

    rc3 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
        ]
    )
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    h3 = out3["hydration"]
    assert h3["listing_revision"] == 3
    assert "usable_opening_mm" not in h3["measurements"]
    # Rev-2 cradle dimensions must NOT leak forward into rev 3 either!
    assert "slot_width_mm" not in h3["measurements"]
    assert "insertion_depth_mm" not in h3["measurements"]
    assert "bottom_cable_cutout_width_mm" not in h3["measurements"]
    assert h3["opening_conflict"] is not None
    assert h3["conflicting_evidence_ids"] == ["ev_rev3_c1", "ev_rev3_c2"]
    assert h3["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert set(h3["route_decision"]["missing_keys"]) == {
        "usable_opening_mm",
        "slot_width_mm",
        "insertion_depth_mm",
        "bottom_cable_cutout_width_mm",
    }

    # 4. Direct bench measurements for rev 3 resolve the conflict & complete rev 3 cleanly
    rc4 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
            "--answer", "usable_opening_mm=17.3",
            "--answer", "slot_width_mm=79.0",
            "--answer", "insertion_depth_mm=29.0",
            "--answer", "bottom_cable_cutout_width_mm=17.0",
        ]
    )
    assert rc4 == 0
    out4 = json.loads(capsys.readouterr().out)
    h4 = out4["hydration"]
    assert h4["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert h4["measurements"]["usable_opening_mm"] == 17.3
    assert h4["measurements"]["slot_width_mm"] == 79.0
    assert h4["opening_conflict"] is None
    assert "ev_rev3_c1" not in h4["evidence_ids"]
    assert "ev_rev3_c2" not in h4["evidence_ids"]


def test_passport_case_change_listing_revision_and_bare_device_scoping(tmp_path: Path, capsys):
    src_db = tmp_path / "spec_pass.db"
    forge_db = tmp_path / "forge.db"
    _create_spec_pass_db(src_db)

    # 1. Record a 12.0 mm thickness follow-up + cradle dims for cfg_rugged (case_rugged) at lst_primary rev 1
    rc1 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
            "--answer", "device_thickness_mm=12.0",
            "--answer", "slot_width_mm=78.0",
            "--answer", "insertion_depth_mm=28.0",
            "--answer", "bottom_cable_cutout_width_mm=16.0",
        ]
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    old_thick_eid = out1["hydration"]["evidence_by_key"]["device_thickness_mm"]
    assert out1["hydration"]["route_decision"]["outcome"] == "TEMPLATE_MATCH"

    # 2. P1: Change case_boot_id under the SAME config_id (cfg_rugged -> case_armor) and re-import:
    #    must NOT reuse the 12.0 mm evidence from case_rugged!
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "INSERT INTO objects (id, name, object_type, variant) VALUES "
            "('case_armor', 'Armor Case', 'case_boot', 'armor')"
        )
        conn.execute(
            "UPDATE configurations SET case_boot_id = 'case_armor', revision = 2 "
            "WHERE id = 'cfg_rugged'"
        )

    rc2 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    h2 = out2["hydration"]
    assert "device_thickness_mm" not in h2["measurements"]
    assert old_thick_eid not in h2["evidence_ids"]
    assert h2["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert h2["route_decision"]["missing_keys"] == ["device_thickness_mm"]

    # 3. P1: Advance lst_primary to rev 2 for a replacement dock with ONLY a new opening claim:
    #    must NOT inherit rev 1's slot_width_mm (78), insertion_depth_mm (28), or cable cutout (16)!
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "INSERT INTO listings (id, revision, title, source_kind, extracted_json) VALUES "
            "('lst_primary', 2, 'Replacement Dock Rev2', 'replay', '{}')"
        )
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) VALUES "
            "('ev_armor_thick', 'total_thickness_mm', '{\"case_boot_id\":\"case_armor\",\"device_id\":\"dev_phone\"}', "
            "'13.2', 'mm', 0.3, 'USER_MEASUREMENT', 'caliper', 'VALID', 30),"
            "('ev_lst_p_rev2_open', 'usable_opening_mm', '{\"listing_id\":\"lst_primary\",\"revision\":2}', "
            "'18.5', 'mm', 0.4, 'SELLER_CLAIM', 'listing', 'VALID', 31)"
        )

    rc3 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_rugged",
            "--listing-id", "lst_primary",
        ]
    )
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    h3 = out3["hydration"]
    assert h3["listing_revision"] == 2
    assert h3["measurements"]["device_thickness_mm"] == 13.2
    assert h3["measurements"]["usable_opening_mm"] == 18.5
    assert "slot_width_mm" not in h3["measurements"]
    assert "insertion_depth_mm" not in h3["measurements"]
    assert "bottom_cable_cutout_width_mm" not in h3["measurements"]
    assert h3["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert set(h3["route_decision"]["missing_keys"]) == {
        "slot_width_mm",
        "insertion_depth_mm",
        "bottom_cable_cutout_width_mm",
    }

    # 4. P2: Bare device (case_boot_id = NULL) with valid thickness scoped to (dev_phone, NULL)
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "INSERT INTO configurations "
            "(id, label, units, device_id, case_boot_id, cable_id, cradle_id, orientation, charging_required, is_active_desk, revision) "
            "VALUES ('cfg_bare', 'Bare Phone', 1, 'dev_phone', NULL, 'c1', 'cradle_1', 'portrait', 0, 0, 1)"
        )
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) VALUES "
            "('ev_bare_thick', 'total_thickness_mm', '{\"case_boot_id\":null,\"device_id\":\"dev_phone\"}', "
            "'8.5', 'mm', 0.2, 'USER_MEASUREMENT', 'caliper', 'VALID', 40)"
        )

    rc4 = cli_main(
        [
            "import-passport",
            "--source-db", str(src_db),
            "--db", str(forge_db),
            "--config-id", "cfg_bare",
            "--listing-id", "lst_alt",
            "--answer", "slot_width_mm=76.0",
            "--answer", "insertion_depth_mm=26.0",
        ]
    )
    assert rc4 == 0
    out4 = json.loads(capsys.readouterr().out)
    h4 = out4["hydration"]
    assert h4["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert h4["measurements"]["device_thickness_mm"] == 8.5
    assert h4["evidence_by_key"]["device_thickness_mm"] == "ev_bare_thick"


def test_benchmark_scorer_rejects_wrong_template_on_template_match():
    from spider_forge.benchmark import IntakeBenchmarkCase, PhotoPairSpec, score_photo_pair
    from spider_forge.config import load_contract
    from spider_forge.intake import IntakeDimensionCandidate, PhotoIntakeExtract

    case = IntakeBenchmarkCase(
        case_id="cross_tpl_shim",
        object_description="Phone cradle shim",
        expected_template="cradle_shim",
        photo_pairs=[
            PhotoPairSpec(
                variant="visible",
                image_ref="shim.jpg",
                expected_route="TEMPLATE_MATCH",
            )
        ],
    )
    wrong_knob_extract = PhotoIntakeExtract(
        part_type="d_shaft_knob",
        description="Complete D-shaft replacement knob",
        dimensions=[
            IntakeDimensionCandidate(key="shaft_diameter_mm", value_as_written=6.0, unit_as_written="mm", visual_cue="6.0 mm"),
            IntakeDimensionCandidate(key="shaft_flat_thickness_mm", value_as_written=4.5, unit_as_written="mm", visual_cue="4.5 mm"),
            IntakeDimensionCandidate(key="shaft_length_mm", value_as_written=14.0, unit_as_written="mm", visual_cue="14.0 mm"),
            IntakeDimensionCandidate(key="knob_outer_diameter_mm", value_as_written=22.0, unit_as_written="mm", visual_cue="22.0 mm"),
            IntakeDimensionCandidate(key="knob_height_mm", value_as_written=16.0, unit_as_written="mm", visual_cue="16.0 mm"),
        ],
    )
    score = score_photo_pair(case, case.photo_pairs[0], wrong_knob_extract, load_contract())
    assert score.actual_route == "TEMPLATE_MATCH"
    assert score.expected_template == "cradle_shim"
    assert score.actual_template == "d_shaft_knob"
    assert score.template_correct is False
    assert score.route_correct is False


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
