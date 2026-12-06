"""Phase 1 Workbench integration tests: health, stateful intake, spec lookup, streaming Virtual Judge, and CLI."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from spider_forge import cli as sf_cli
from spider_forge import web as sf_web
from spider_forge.cli import main as cli_main
from spider_forge.db import connect, get_part_build
from spider_forge.decision_gate import PhotoPreGateResult
from spider_forge.intake import IntakeDimensionCandidate, PhotoIntakeExtract
from spider_forge.spec_lookup import SpecLookupResult, VerifiedSpecDimension
from spider_forge.virtual_judge import VirtualJudgeOutput, stream_judge_artifact
from spider_forge.web import create_app


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _parse_sse_events(raw_text: str) -> list[dict]:
    events: list[dict] = []
    for line in raw_text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                events.append(json.loads(payload))
    return events


def test_api_health_exposes_decide_model(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MODEL_DECIDE", "gemini-decision-1-test")
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["decide_model"] == "gemini-decision-1-test"
    assert "extract_model" in body
    assert "judge_model" in body


def test_stateful_api_intake_accumulates_across_two_turns(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    # Turn 1: partial photo replay -> MISSING_EVIDENCE with new session_id
    r1 = client.post(
        "/api/intake",
        json={"use_sample_replay": True, "start_session": True},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["session_id"].startswith("ses_")
    assert d1["turn_count"] == 1
    assert d1["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert d1["merged_measurements"]["usable_opening_mm"] == 17.0
    assert d1["merged_measurements"]["slot_width_mm"] == 78.0
    assert len(d1["evidence_ids"]) == 2

    # Turn 2: supply missing measurements under same session_id -> TEMPLATE_MATCH
    r2 = client.post(
        "/api/intake",
        json={
            "session_id": d1["session_id"],
            "followup_answers": {
                "device_thickness_mm": 11.4,
                "insertion_depth_mm": 28.0,
            },
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["session_id"] == d1["session_id"]
    assert d2["turn_count"] == 2
    assert d2["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert d2["route_decision"]["template_name"] == "cradle_shim"
    assert d2["merged_measurements"] == {
        "usable_opening_mm": 17.0,
        "slot_width_mm": 78.0,
        "device_thickness_mm": 11.4,
        "insertion_depth_mm": 28.0,
    }
    assert len(d2["evidence_ids"]) == 4

    # Unknown session_id cleanly returns 404
    r_missing = client.post("/api/intake", json={"session_id": "ses_doesnotexist"})
    assert r_missing.status_code == 404


def test_api_intake_pre_gate_blocks_out_of_scope_and_merges_hardware_query(
    tmp_path: Path, monkeypatch
):
    app = create_app(data_dir=tmp_path / "wb")
    client = TestClient(app)

    # 1. Pre-gate short-circuits safety-excluded photo to OUT_OF_SCOPE
    def fake_pre_gate_block(image_bytes, mime_type, *, description="", model=None, replay_result=None):
        return PhotoPreGateResult(
            has_scale_p=0.1,
            image_unusable_p=0.2,
            safety_excluded_p=0.92,
            candidate_template="other",
            template_confidence=0.95,
            should_block_out_of_scope=True,
            warnings=["No clear physical scale reference detected."],
            model="gemini-decision-1",
        )

    monkeypatch.setattr(sf_web, "run_photo_pre_gate", fake_pre_gate_block)
    r_block = client.post(
        "/api/intake",
        json={
            "description": "gear tooth wheel",
            "image_base64": base64.b64encode(PNG_1X1).decode("ascii"),
            "image_mime_type": "image/png",
            "run_pre_gate": True,
        },
    )
    assert r_block.status_code == 200
    d_block = r_block.json()
    assert d_block["route_decision"]["outcome"] == "OUT_OF_SCOPE"
    assert d_block["pre_gate"]["should_block_out_of_scope"] is True
    assert d_block["pre_gate"]["warnings"]

    # 2. hardware_query merges accepted MANUFACTURER_SPEC without overwriting explicit user followup
    def fake_lookup(hardware_query, *, part_type=None, model=None, replay_payload=None):
        return SpecLookupResult(
            hardware_query=hardware_query,
            interaction_id="ix_spec_merge",
            model="gemini-4-hydrogen",
            accepted_specs=[
                VerifiedSpecDimension(
                    key="device_thickness_mm",
                    value_mm=8.25,
                    value_as_written=8.25,
                    unit_as_written="mm",
                    uncertainty_mm=0.2,
                    verbatim_quote="Depth: 8.25 mm",
                    source_url="https://example.com/phone-specs",
                    source_title="Official Phone Specs",
                ),
                VerifiedSpecDimension(
                    key="insertion_depth_mm",
                    value_mm=28.0,
                    value_as_written=28.0,
                    unit_as_written="mm",
                    uncertainty_mm=0.3,
                    verbatim_quote="Pocket depth: 28.0 mm",
                    source_url="https://example.com/cradle-specs",
                    source_title="Cradle Datasheet",
                ),
            ],
        )

    monkeypatch.setattr(sf_web, "lookup_manufacturer_specs", fake_lookup)
    r_hw = client.post(
        "/api/intake",
        json={
            "use_sample_replay": True,
            "start_session": True,
            "hardware_query": "iPhone 15 Pro + Desk Cradle",
            "followup_answers": {"device_thickness_mm": 11.4},
        },
    )
    assert r_hw.status_code == 200
    d_hw = r_hw.json()
    assert d_hw["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    # Explicit user answer (11.4 mm with case) MUST NOT be overwritten by bare phone spec (8.25 mm)
    assert d_hw["merged_measurements"]["device_thickness_mm"] == 11.4
    # Missing insertion_depth_mm WAS filled from MANUFACTURER_SPEC
    assert d_hw["merged_measurements"]["insertion_depth_mm"] == 28.0
    assert d_hw["accepted_from_spec"]["insertion_depth_mm"] == 28.0


def test_api_spec_lookup_records_manufacturer_spec_evidence(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "wb"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    def fake_lookup(hardware_query, *, part_type=None, model=None, replay_payload=None):
        return SpecLookupResult(
            hardware_query=hardware_query,
            interaction_id="ix_bourns_1",
            model="gemini-4-hydrogen",
            accepted_specs=[
                VerifiedSpecDimension(
                    key="shaft_diameter_mm",
                    value_mm=6.0,
                    value_as_written=6.0,
                    unit_as_written="mm",
                    uncertainty_mm=0.1,
                    verbatim_quote="Flatted shaft diameter: 6.0 mm",
                    source_url="https://www.bourns.com/docs/Product-Datasheets/PTD90.pdf",
                    source_title="Bourns PTD90 Datasheet",
                )
            ],
            rejected_specs=[{"key": "knob_height_mm", "reason": "value_not_in_verbatim_quote"}],
            notes="Verified from datasheet.",
        )

    monkeypatch.setattr(sf_web, "lookup_manufacturer_specs", fake_lookup)

    resp = client.post(
        "/api/spec-lookup",
        json={"hardware_query": "Bourns PTD90 D-shaft", "part_type": "d_shaft_knob"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hardware_query"] == "Bourns PTD90 D-shaft"
    assert len(body["accepted_specs"]) == 1
    assert body["accepted_specs"][0]["value_mm"] == 6.0
    assert "shaft_diameter_mm" in body["evidence_by_key"]

    # Verify SQLite provenance row has source='MANUFACTURER_SPEC'
    conn = connect(data_dir / "forge.db")
    try:
        eid = body["evidence_by_key"]["shaft_diameter_mm"]
        row = conn.execute(
            "SELECT source, source_phrase, dependencies_json FROM evidence WHERE id = ?",
            (eid,),
        ).fetchone()
        assert row is not None
        assert row["source"] == "MANUFACTURER_SPEC"
        assert "6.0 mm" in row["source_phrase"]
        deps = json.loads(row["dependencies_json"])
        assert deps["source_url"] == "https://www.bourns.com/docs/Product-Datasheets/PTD90.pdf"
    finally:
        conn.close()


def test_api_judge_stream_plate_immediately_downloadable_and_persists_critique(
    tmp_path: Path, monkeypatch
):
    data_dir = tmp_path / "wb"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    # 1. Build cradle_shim coupons (COUPON_REQUIRED)
    r_build = client.post(
        "/api/build/shim",
        json={
            "usable_opening_mm": 17.0,
            "opening_u_mm": 0.5,
            "device_thickness_mm": 11.4,
            "device_u_mm": 0.3,
            "slot_width_mm": 78.0,
            "slot_width_u_mm": 0.5,
            "insertion_depth_mm": 28.0,
            "insertion_depth_u_mm": 0.5,
            "coupons_only": True,
        },
    )
    assert r_build.status_code == 200
    build = r_build.json()
    build_id = build["build_id"]
    target_label = build["artifacts"][0]["label"]
    assert build["fit_readiness"] == "COUPON_REQUIRED"

    # 2. Wrap stream_judge_artifact to verify PNG is downloadable BEFORE completed yields
    plate_status_before_completed: dict[str, int | bytes | None] = {
        "status_code": None,
        "magic": None,
    }
    real_stream = stream_judge_artifact

    verdict_json = VirtualJudgeOutput(
        verdict="PASS",
        intent_alignment={"status": "PASS", "note": "Matches cradle shim."},
        feature_placement={"status": "PASS", "note": "Chamfer and retainer lip aligned."},
        visual_clearance={"status": "PASS", "note": "Clear gap against ghost device."},
        printability_orientation={"status": "PASS", "note": "Flat front bed contact."},
        ergonomics_safety={"status": "PASS", "note": "No sharp protrusions."},
        flags=[],
        summary="Clean 4-view geometry; physical coupon still required.",
        cannot_verify_without_printer=["FDM horizontal shrinkage"],
    ).model_dump_json()

    fake_events = [
        SimpleNamespace(event_type="interaction.created", interaction=SimpleNamespace(id="ix_stream_1")),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="thought_summary", text="Checking cross-section clearance…"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=verdict_json),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="ix_stream_1", status="completed", output_text=verdict_json),
        ),
    ]

    def spy_stream(manifest, artifact, **kwargs):
        for ev in real_stream(
            manifest,
            artifact,
            offline=False,
            replay_events=fake_events,
        ):
            if ev["event"] == "plate_ready":
                # Before `completed` has run or persisted `visual_critique`, verify plate PNG is 200 OK
                plate_name = Path(ev["render_plate_path"]).name
                r_png = client.get(f"/api/artifacts/{build_id}/{plate_name}")
                plate_status_before_completed["status_code"] = r_png.status_code
                plate_status_before_completed["magic"] = r_png.content[:8]
            yield ev

    monkeypatch.setattr(sf_web, "stream_judge_artifact", spy_stream)

    r_stream = client.post(
        f"/api/builds/{build_id}/judge/stream",
        json={"artifact_label": target_label, "offline": True},
    )
    assert r_stream.status_code == 200
    assert r_stream.headers["content-type"].startswith("text/event-stream")

    # Verify plate PNG was downloadable BEFORE completed persisted visual_critique!
    assert plate_status_before_completed["status_code"] == 200
    assert plate_status_before_completed["magic"] == b"\x89PNG\r\n\x1a\n"

    events = _parse_sse_events(r_stream.text)
    event_names = [e["event"] for e in events]
    assert event_names[0] == "plate_ready"
    assert "status" in event_names
    assert "thought_delta" in event_names
    assert "text_delta" in event_names
    assert event_names[-1] == "completed"

    plate_ev = events[0]
    assert plate_ev["render_plate_url"].startswith(f"/api/artifacts/{build_id}/")
    assert plate_ev["assembly_report"]["passed"] is True

    comp_ev = events[-1]
    assert comp_ev["interaction_id"] == "ix_stream_1"
    assert comp_ev["critique"]["advisory_only"] is True
    assert comp_ev["critique"]["verdict"] == "PASS"
    assert comp_ev["build"]["fit_readiness"] == "COUPON_REQUIRED"
    assert comp_ev["render_plate_url"] == plate_ev["render_plate_url"]

    # Verify visual_critique persisted in SQLite and manifest.json while keeping COUPON_REQUIRED
    conn = connect(data_dir / "forge.db")
    try:
        stored = get_part_build(conn, build_id)
        assert stored is not None
        assert stored.fit_readiness == "COUPON_REQUIRED"
        stored_art = next(a for a in stored.artifacts if a.label == target_label)
        assert stored_art.gate_report.visual_critique is not None
        assert stored_art.gate_report.visual_critique.advisory_only is True
        assert stored_art.gate_report.visual_critique.verdict == "PASS"
    finally:
        conn.close()


def test_cli_intake_session_and_lookup_spec(tmp_path: Path, monkeypatch, capsys):
    db_file = tmp_path / "cli_forge.db"
    replay_file = tmp_path / "replay_turn1.json"
    replay_file.write_text(
        PhotoIntakeExtract(
            part_type="cradle_shim",
            description="desk phone cradle",
            dimensions=[
                IntakeDimensionCandidate(
                    key="usable_opening_mm",
                    value_as_written=17.0,
                    unit_as_written="mm",
                    visual_cue="ruler 0 to 17 mm",
                ),
                IntakeDimensionCandidate(
                    key="slot_width_mm",
                    value_as_written=78.0,
                    unit_as_written="mm",
                    visual_cue="ruler 0 to 78 mm",
                ),
            ],
        ).model_dump_json(),
        encoding="utf-8",
    )

    # Turn 1: start a new persisted intake session via CLI
    rc1 = cli_main(
        [
            "intake-photo",
            "--replay",
            str(replay_file),
            "--session-id",
            "new",
            "--db",
            str(db_file),
        ]
    )
    assert rc1 == 2  # MISSING_EVIDENCE
    out1 = json.loads(capsys.readouterr().out)
    assert out1["session_id"].startswith("ses_")
    assert out1["turn_count"] == 1

    # Turn 2: resume session with follow-up answers -> TEMPLATE_MATCH
    rc2 = cli_main(
        [
            "intake-photo",
            "--session-id",
            out1["session_id"],
            "--db",
            str(db_file),
            "--answer",
            "device_thickness_mm=11.4",
            "--answer",
            "insertion_depth_mm=28.0",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["session_id"] == out1["session_id"]
    assert out2["turn_count"] == 2
    assert out2["route_decision"]["outcome"] == "TEMPLATE_MATCH"

    # CLI lookup-spec subcommand
    def fake_cli_lookup(hardware_query, *, part_type=None, model=None, replay_payload=None):
        return SpecLookupResult(
            hardware_query=hardware_query,
            model="gemini-4-hydrogen",
            accepted_specs=[
                VerifiedSpecDimension(
                    key="device_thickness_mm",
                    value_mm=8.25,
                    value_as_written=8.25,
                    unit_as_written="mm",
                    uncertainty_mm=0.2,
                    verbatim_quote="Thickness: 8.25 mm",
                    source_url="https://example.com/spec",
                )
            ],
        )

    monkeypatch.setattr(sf_cli, "lookup_manufacturer_specs", fake_cli_lookup)
    rc_spec = cli_main(
        [
            "lookup-spec",
            "--query",
            "iPhone 15 Pro",
            "--part-type",
            "cradle_shim",
            "--db",
            str(db_file),
        ]
    )
    assert rc_spec == 0
    spec_out = json.loads(capsys.readouterr().out)
    assert spec_out["accepted_specs"][0]["value_mm"] == 8.25
    assert "device_thickness_mm" in spec_out["evidence_by_key"]
