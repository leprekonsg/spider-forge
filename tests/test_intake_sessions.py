"""Offline unit tests for DB v2->v3 migration, stateful multi-turn intake sessions, and code_execution."""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from spider_forge.config import load_contract
from spider_forge.db import (
    CURRENT_DB_SCHEMA_VERSION,
    PASSPORT_SCHEMA,
    connect,
    get_intake_session,
    save_intake_session,
)
from spider_forge.intake import (
    INTAKE_SYSTEM_INSTRUCTION,
    IntakeDimensionCandidate,
    PhotoIntakeExtract,
    advance_intake_session,
    extract_intake_turn,
)

POLICY = load_contract()
TINY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _install_fake_genai(monkeypatch, create_fn):
    """Install a lightweight fake `google.genai` package into sys.modules for offline unit tests."""
    google_pkg = types.ModuleType("google")
    genai_mod = types.ModuleType("google.genai")

    class _FakeInteractions:
        def create(self, **kwargs):
            return create_fn(**kwargs)

    class _FakeClient:
        def __init__(self, **kwargs):
            self.init_kwargs = kwargs
            self.interactions = _FakeInteractions()

    genai_mod.Client = _FakeClient  # type: ignore[attr-defined]
    google_pkg.genai = genai_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.genai", genai_mod)


def test_db_migration_v2_to_v3_and_session_crud(tmp_path: Path):
    """A v2 forge.db migrates cleanly and idempotently to v3 with intake_sessions CRUD."""
    db_path = tmp_path / "forge_v2.db"
    raw = sqlite3.connect(db_path)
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
            source_coupon_trial_id TEXT,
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
            verdict_override_reason TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '', recorded_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (part_build_id) REFERENCES part_builds(id)
        );
        CREATE TABLE unsupported_requests (
            id TEXT PRIMARY KEY, part_type TEXT, description TEXT NOT NULL,
            measurements_json TEXT NOT NULL, reason TEXT NOT NULL,
            logged_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        PRAGMA user_version = 2;
        INSERT INTO meta (k, v) VALUES ('forge_db_schema_version', '2');
        INSERT INTO unsupported_requests (id, part_type, description, measurements_json, reason)
            VALUES ('ur_existing', 'hook', 'Existing v2 row', '{}', 'none');
        """
    )
    raw.commit()
    raw.close()

    # Open via connect() -> v2 -> v3 migration runs
    conn = connect(db_path)
    try:
        assert CURRENT_DB_SCHEMA_VERSION == 3
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 3
        meta_ver = conn.execute(
            "SELECT v FROM meta WHERE k = 'forge_db_schema_version'"
        ).fetchone()["v"]
        assert json.loads(meta_ver) == 3

        # Existing v2 data is preserved
        assert (
            conn.execute(
                "SELECT description FROM unsupported_requests WHERE id = 'ur_existing'"
            ).fetchone()["description"]
            == "Existing v2 row"
        )

        # Missing session returns None
        assert get_intake_session(conn, "ses_doesnotexist") is None

        # Create + update roundtrip
        sid = save_intake_session(
            conn,
            session_id="ses_test00000001",
            last_interaction_id="int_1",
            model="gemini-4-hydrogen",
            turn_count=1,
            part_type="cradle_shim",
            description="Desk cradle top-down",
            charging_required=False,
            accepted_measurements={"usable_opening_mm": 17.0},
            accepted_uncertainties_mm={"usable_opening_mm": 0.5},
            evidence_ids=["ev_1"],
            evidence_by_key={"usable_opening_mm": "ev_1"},
            last_route={"outcome": "MISSING_EVIDENCE"},
        )
        assert sid == "ses_test00000001"
        loaded = get_intake_session(conn, sid)
        assert loaded is not None
        assert loaded["id"] == sid
        assert loaded["last_interaction_id"] == "int_1"
        assert loaded["model"] == "gemini-4-hydrogen"
        assert loaded["turn_count"] == 1
        assert loaded["charging_required"] is False
        assert loaded["accepted_measurements"] == {"usable_opening_mm": 17.0}
        assert loaded["accepted_uncertainties_mm"] == {"usable_opening_mm": 0.5}
        assert loaded["evidence_ids"] == ["ev_1"]
        assert loaded["evidence_by_key"] == {"usable_opening_mm": "ev_1"}
        assert loaded["last_route"] == {"outcome": "MISSING_EVIDENCE"}
        created_at = loaded["created_at"]

        # Update preserves created_at and updates fields
        save_intake_session(
            conn,
            session_id=sid,
            last_interaction_id="int_2",
            model="gemini-4-hydrogen",
            turn_count=2,
            part_type="cradle_shim",
            description="Desk cradle side view",
            charging_required=True,
            accepted_measurements={"usable_opening_mm": 17.0, "slot_width_mm": 78.0},
            accepted_uncertainties_mm={"usable_opening_mm": 0.5, "slot_width_mm": 0.5},
            evidence_ids=["ev_1", "ev_2"],
            evidence_by_key={"usable_opening_mm": "ev_1", "slot_width_mm": "ev_2"},
            last_route={"outcome": "MISSING_EVIDENCE"},
        )
        updated = get_intake_session(conn, sid)
        assert updated is not None
        assert updated["turn_count"] == 2
        assert updated["last_interaction_id"] == "int_2"
        assert updated["charging_required"] is True
        assert updated["created_at"] == created_at
        assert updated["accepted_measurements"] == {
            "usable_opening_mm": 17.0,
            "slot_width_mm": 78.0,
        }
    finally:
        conn.close()

    # Re-connecting is idempotent
    conn2 = connect(db_path)
    try:
        assert int(conn2.execute("PRAGMA user_version").fetchone()[0]) == 3
        again = get_intake_session(conn2, "ses_test00000001")
        assert again is not None and again["turn_count"] == 2
    finally:
        conn2.close()


def test_advance_intake_session_replay_photo_plus_followup_reaches_template_match(tmp_path: Path):
    """Turn 1 partial photo replay -> MISSING_EVIDENCE; Turn 2 follow-up answers -> TEMPLATE_MATCH."""
    conn = connect(tmp_path / "forge.db")
    try:
        turn1_extract = PhotoIntakeExtract(
            part_type="cradle_shim",
            description="Top-down cradle photo next to metric ruler",
            dimensions=[
                IntakeDimensionCandidate(
                    key="usable_opening_mm",
                    value_as_written=1.7,
                    unit_as_written="cm",
                    uncertainty_mm=0.5,
                    visual_cue="1.7 cm between inner cradle walls",
                ),
                IntakeDimensionCandidate(
                    key="slot_width_mm",
                    value_as_written=78.0,
                    unit_as_written="mm",
                    uncertainty_mm=0.5,
                    visual_cue="78 mm across front slot opening",
                ),
                IntakeDimensionCandidate(
                    key="insertion_depth_mm",
                    value_as_written=25.0,
                    unit_as_written="mm",
                    visual_cue="guessed",
                    is_obscured=True,
                ),
            ],
            obscured_features=["device_thickness_mm", "insertion_depth_mm"],
        )

        res1 = advance_intake_session(conn, POLICY, replay_extract=turn1_extract)
        assert res1.session_id.startswith("ses_")
        assert len(res1.session_id) == 16
        assert res1.turn_count == 1
        assert res1.merged_measurements == {
            "usable_opening_mm": 17.0,
            "slot_width_mm": 78.0,
        }
        assert res1.route_decision.outcome == "MISSING_EVIDENCE"
        assert res1.route_decision.missing_keys == [
            "device_thickness_mm",
            "insertion_depth_mm",
        ]
        assert len(res1.evidence_ids) == 2

        # Unknown session_id raises ValueError
        with pytest.raises(ValueError, match="not found"):
            advance_intake_session(conn, POLICY, session_id="ses_unknown12345")

        # Invalid follow-up measurement raises ValueError without advancing turn_count
        with pytest.raises(ValueError, match="positive number"):
            advance_intake_session(
                conn,
                POLICY,
                session_id=res1.session_id,
                followup_answers={"device_thickness_mm": -1.0},
            )
        still_t1 = get_intake_session(conn, res1.session_id)
        assert still_t1 is not None and still_t1["turn_count"] == 1

        # Turn 2: supply follow-up answers -> accumulates with Turn 1 and hits TEMPLATE_MATCH
        res2 = advance_intake_session(
            conn,
            POLICY,
            session_id=res1.session_id,
            followup_answers={
                "device_thickness_mm": 11.4,
                "insertion_depth_mm": 28.0,
            },
        )
        assert res2.session_id == res1.session_id
        assert res2.turn_count == 2
        assert res2.route_decision.outcome == "TEMPLATE_MATCH"
        assert res2.route_decision.template_name == "cradle_shim"
        assert res2.merged_measurements == {
            "usable_opening_mm": 17.0,
            "slot_width_mm": 78.0,
            "device_thickness_mm": 11.4,
            "insertion_depth_mm": 28.0,
        }
        assert len(res2.evidence_ids) == 4
        assert set(res2.evidence_by_key.keys()) == {
            "usable_opening_mm",
            "slot_width_mm",
            "device_thickness_mm",
            "insertion_depth_mm",
        }
        # Turn 1 evidence IDs are preserved for Turn 1 keys
        assert res2.evidence_by_key["usable_opening_mm"] == res1.evidence_by_key["usable_opening_mm"]
        assert res2.evidence_by_key["slot_width_mm"] == res1.evidence_by_key["slot_width_mm"]

        # Verify provenance sources in SQLite evidence table
        rows = {
            r["id"]: (r["predicate"], r["source"])
            for r in conn.execute("SELECT id, predicate, source FROM evidence").fetchall()
        }
        assert rows[res2.evidence_by_key["usable_opening_mm"]] == (
            "usable_opening_mm",
            "PHOTO_REPLAY",
        )
        assert rows[res2.evidence_by_key["device_thickness_mm"]] == (
            "device_thickness_mm",
            "USER_MEASUREMENT",
        )
    finally:
        conn.close()


def test_advance_intake_session_chains_previous_interaction_id_and_identical_prefix(
    tmp_path: Path, monkeypatch
):
    """Turn 2 second-angle photo chains previous_interaction_id and resends byte-identical system_instruction."""
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key-for-mock")

    captured_calls: list[dict] = []
    turn1_payload = PhotoIntakeExtract(
        part_type="cradle_shim",
        description="Angle 1: top-down view",
        dimensions=[
            IntakeDimensionCandidate(
                key="usable_opening_mm",
                value_as_written=17.0,
                unit_as_written="mm",
                uncertainty_mm=0.5,
                visual_cue="17 mm ruler span",
            ),
            IntakeDimensionCandidate(
                key="slot_width_mm",
                value_as_written=78.0,
                unit_as_written="mm",
                uncertainty_mm=0.5,
                visual_cue="78 mm across slot",
            ),
        ],
        obscured_features=["device_thickness_mm", "insertion_depth_mm"],
    )
    turn2_payload = PhotoIntakeExtract(
        part_type="cradle_shim",
        description="Angle 2: side profile view",
        dimensions=[
            IntakeDimensionCandidate(
                key="device_thickness_mm",
                value_as_written=11.4,
                unit_as_written="mm",
                uncertainty_mm=0.3,
                visual_cue="11.4 mm caliper readout",
            ),
            IntakeDimensionCandidate(
                key="insertion_depth_mm",
                value_as_written=28.0,
                unit_as_written="mm",
                uncertainty_mm=0.5,
                visual_cue="28 mm depth gauge on side wall",
            ),
        ],
        obscured_features=[],
    )

    def _fake_create(**kwargs):
        captured_calls.append(kwargs)
        if len(captured_calls) == 1:
            return SimpleNamespace(
                id="int_turn1_aaa",
                status="completed",
                output_text=turn1_payload.model_dump_json(),
            )
        return SimpleNamespace(
            id="int_turn2_bbb",
            status="completed",
            output_text=turn2_payload.model_dump_json(),
        )

    _install_fake_genai(monkeypatch, _fake_create)

    conn = connect(tmp_path / "forge.db")
    try:
        t1 = advance_intake_session(
            conn,
            POLICY,
            image_bytes=TINY_PNG,
            image_mime="image/png",
            description="Cradle shim angle 1",
        )
        assert t1.turn_count == 1
        assert t1.last_interaction_id == "int_turn1_aaa"
        assert t1.route_decision.outcome == "MISSING_EVIDENCE"

        t2 = advance_intake_session(
            conn,
            POLICY,
            session_id=t1.session_id,
            image_bytes=TINY_PNG,
            image_mime="image/png",
            description="Cradle shim side profile",
        )
        assert t2.turn_count == 2
        assert t2.last_interaction_id == "int_turn2_bbb"
        assert t2.route_decision.outcome == "TEMPLATE_MATCH"
        assert t2.merged_measurements == {
            "usable_opening_mm": 17.0,
            "slot_width_mm": 78.0,
            "device_thickness_mm": 11.4,
            "insertion_depth_mm": 28.0,
        }
        assert len(t2.evidence_ids) == 4

        # Verify Interactions API turn-scoped caching invariants
        assert len(captured_calls) == 2
        call1, call2 = captured_calls
        assert "previous_interaction_id" not in call1
        assert call2["previous_interaction_id"] == "int_turn1_aaa"
        assert call1["system_instruction"] == INTAKE_SYSTEM_INSTRUCTION
        assert call2["system_instruction"] == call1["system_instruction"]
        assert call2["response_format"] == call1["response_format"]
        assert call2["model"] == call1["model"]
        assert call1["store"] is True and call2["store"] is True
        assert call1["generation_config"]["thinking_level"] == call1["generation_config"]["thinking_level"].lower()
        assert call2["generation_config"]["thinking_level"] == call2["generation_config"]["thinking_level"].lower()

        # Verify PHOTO_INTAKE provenance in SQLite
        sources = {
            r["source"]
            for r in conn.execute("SELECT source FROM evidence").fetchall()
        }
        assert sources == {"PHOTO_INTAKE"}
    finally:
        conn.close()


def test_extract_intake_turn_code_execution_text_followup_redaction_and_offline(monkeypatch):
    """Test enable_code_execution=True, text-only follow-up, lowercase thinking_level, secret redaction, and OFFLINE_REPLAY."""
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyFakeTestKey1234567890")

    calls: list[dict] = []
    sample = PhotoIntakeExtract(
        part_type="d_shaft_knob",
        description="Knob shaft next to metric ruler",
        dimensions=[
            IntakeDimensionCandidate(
                key="shaft_diameter_mm",
                value_as_written=6.0,
                unit_as_written="mm",
                uncertainty_mm=0.2,
                visual_cue="6.0 mm computed from 10mm ruler ticks (42 px/mm)",
            )
        ],
    )

    def _fake_create(**kwargs):
        calls.append(kwargs)
        # Return markdown-fenced JSON on code_execution call to verify clean parsing
        if kwargs.get("tools"):
            text = f"```json\n{sample.model_dump_json()}\n```"
        else:
            text = sample.model_dump_json()
        return SimpleNamespace(id=f"int_call_{len(calls)}", status="completed", output_text=text)

    _install_fake_genai(monkeypatch, _fake_create)

    # 1. Image + enable_code_execution=True
    ext1, iid1 = extract_intake_turn(
        image_bytes=TINY_PNG,
        mime_type="image/png",
        prompt="Read knob shaft diameter from ruler photo.",
        enable_code_execution=True,
        thinking_level="MEDIUM",
    )
    assert iid1 == "int_call_1"
    assert ext1.dimensions[0].value_as_written == 6.0
    assert calls[0]["tools"] == [{"type": "code_execution"}]
    assert calls[0]["system_instruction"] == INTAKE_SYSTEM_INSTRUCTION
    assert calls[0]["generation_config"] == {"thinking_level": "medium"}
    assert "pixel-to-mm" in calls[0]["input"][0]["text"]
    assert calls[0]["response_format"]["mime_type"] == "application/json"

    # 2. Text-only follow-up turn with previous_interaction_id
    ext2, iid2 = extract_intake_turn(
        prompt="Clarify whether shaft flat is visible.",
        previous_interaction_id=iid1,
        thinking_level="HIGH",
    )
    assert iid2 == "int_call_2"
    assert ext2.part_type == "d_shaft_knob"
    assert calls[1]["previous_interaction_id"] == "int_call_1"
    assert isinstance(calls[1]["input"], str)
    assert calls[1]["system_instruction"] == INTAKE_SYSTEM_INSTRUCTION
    assert calls[1]["generation_config"] == {"thinking_level": "high"}
    assert "tools" not in calls[1]

    # 3. Secret redaction when SDK raises an error containing AIza...
    def _failing_create(**kwargs):
        raise RuntimeError("Upstream rejected key AIzaSySecretLeak9876543210 in header")

    _install_fake_genai(monkeypatch, _failing_create)
    with pytest.raises(RuntimeError) as exc_info:
        extract_intake_turn(image_bytes=TINY_PNG, mime_type="image/png")
    msg = str(exc_info.value)
    assert "AIzaSySecretLeak9876543210" not in msg
    assert "[redacted]" in msg

    # 4. OFFLINE_REPLAY=1 blocks live calls
    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    with pytest.raises(RuntimeError, match="OFFLINE_REPLAY=1"):
        extract_intake_turn(image_bytes=TINY_PNG, mime_type="image/png")


def test_advance_intake_session_logs_unsupported_geometry(tmp_path: Path):
    """Unmatched prismatic geometry is logged to unsupported_requests and persisted in session."""
    conn = connect(tmp_path / "forge.db")
    try:
        unsupported_extract = PhotoIntakeExtract(
            part_type="custom_wall_bracket",
            description="L-shaped router wall bracket",
            dimensions=[
                IntakeDimensionCandidate(
                    key="bracket_width_mm",
                    value_as_written=65.0,
                    unit_as_written="mm",
                    visual_cue="65 mm on tape measure",
                )
            ],
        )
        res = advance_intake_session(conn, POLICY, replay_extract=unsupported_extract)
        assert res.route_decision.outcome == "UNSUPPORTED_GEOMETRY"
        assert res.unsupported_request_id is not None

        row = conn.execute(
            "SELECT part_type, description FROM unsupported_requests WHERE id = ?",
            (res.unsupported_request_id,),
        ).fetchone()
        assert row is not None
        assert row["part_type"] == "custom_wall_bracket"

        saved = get_intake_session(conn, res.session_id)
        assert saved is not None
        assert saved["last_route"]["outcome"] == "UNSUPPORTED_GEOMETRY"
    finally:
        conn.close()


def test_advance_intake_session_preserves_user_measurement_over_later_photo_and_reports_discrepancy(
    tmp_path: Path,
):
    """Turn 1 USER_MEASUREMENT must never be silently overwritten by a later photo turn."""
    conn = connect(tmp_path / "forge.db")
    try:
        # Turn 1: operator enters usable_opening_mm = 20.0 (USER_MEASUREMENT)
        t1 = advance_intake_session(
            conn,
            POLICY,
            part_type="cradle_shim",
            description="Desk cradle",
            followup_answers={"usable_opening_mm": 20.0},
        )
        assert t1.turn_count == 1
        assert t1.merged_measurements == {"usable_opening_mm": 20.0}
        assert t1.merged_uncertainties_mm == {"usable_opening_mm": 0.2}
        assert t1.discrepancies == []
        user_eid = t1.evidence_by_key["usable_opening_mm"]

        # Turn 2: later photo replay returns usable_opening_mm=17.0 and slot_width_mm=78.0
        photo_turn2 = PhotoIntakeExtract(
            part_type="cradle_shim",
            description="Top-down cradle photo next to ruler",
            dimensions=[
                IntakeDimensionCandidate(
                    key="usable_opening_mm",
                    value_as_written=17.0,
                    unit_as_written="mm",
                    uncertainty_mm=0.5,
                    visual_cue="17 mm ruler span",
                ),
                IntakeDimensionCandidate(
                    key="slot_width_mm",
                    value_as_written=78.0,
                    unit_as_written="mm",
                    uncertainty_mm=0.5,
                    visual_cue="78 mm across slot",
                ),
            ],
            obscured_features=["device_thickness_mm", "insertion_depth_mm"],
        )
        t2 = advance_intake_session(
            conn,
            POLICY,
            session_id=t1.session_id,
            replay_extract=photo_turn2,
        )
        assert t2.turn_count == 2
        # Operator's 20.0 mm USER_MEASUREMENT is preserved; new slot_width_mm=78.0 is accepted
        assert t2.merged_measurements == {
            "usable_opening_mm": 20.0,
            "slot_width_mm": 78.0,
        }
        assert t2.merged_uncertainties_mm["usable_opening_mm"] == pytest.approx(0.2)
        assert t2.evidence_by_key["usable_opening_mm"] == user_eid
        assert "slot_width_mm" in t2.evidence_by_key

        # Discrepancy is surfaced clearly and conflicting photo reading is logged as CONFLICTING
        assert len(t2.discrepancies) == 1
        disc = t2.discrepancies[0]
        assert disc["key"] == "usable_opening_mm"
        assert disc["preserved_value_mm"] == pytest.approx(20.0)
        assert disc["preserved_source"] == "USER_MEASUREMENT"
        assert disc["preserved_evidence_id"] == user_eid
        assert disc["incoming_value_mm"] == pytest.approx(17.0)
        assert disc["incoming_source"] == "PHOTO_REPLAY"
        assert disc["resolution"] == "preserved_user_measurement"

        conflict_row = conn.execute(
            "SELECT id, status, source, value_json FROM evidence "
            "WHERE predicate = 'usable_opening_mm' AND status = 'CONFLICTING'"
        ).fetchone()
        assert conflict_row is not None
        assert conflict_row["source"] == "PHOTO_REPLAY"
        assert json.loads(conflict_row["value_json"]) == pytest.approx(17.0)
        assert conflict_row["id"] not in t2.evidence_ids

        # Persisted session also keeps 20.0 and user_eid
        saved = get_intake_session(conn, t1.session_id)
        assert saved is not None
        assert saved["accepted_measurements"]["usable_opening_mm"] == pytest.approx(20.0)
        assert saved["evidence_by_key"]["usable_opening_mm"] == user_eid

        # Turn 3: explicit followup_answers still updates prior USER_MEASUREMENT as expected
        t3 = advance_intake_session(
            conn,
            POLICY,
            session_id=t1.session_id,
            followup_answers={"usable_opening_mm": 19.5},
        )
        assert t3.merged_measurements["usable_opening_mm"] == pytest.approx(19.5)
        assert t3.evidence_by_key["usable_opening_mm"] != user_eid
        assert t3.discrepancies == []
    finally:
        conn.close()
