"""End-to-end Phase 1 evaluation suite (fully offline, zero live network calls).

Exercises the complete Spider Forge Phase 1 pipeline end-to-end:
  1. Multi-turn stateful intake with caliper vs. conflicting photo discrepancy preservation
  2. Grounded MANUFACTURER_SPEC unit + retrieved-URL verification gate
  3. Parametric B-rep build + deterministic CAD gates on both templates
     (`cradle_shim` and `d_shaft_knob`)
  4. SSE streaming Virtual Judge measuring real `time_to_plate_ready_ms` on both
     templates, verifying immediate `200 OK` PNG downloadability before `completed`,
     and confirming `COUPON_REQUIRED` fit-readiness is preserved after a `PASS` critique
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image

from spider_forge import web as sf_web
from spider_forge.db import connect, get_part_build
from spider_forge.spec_lookup import lookup_manufacturer_specs
from spider_forge.virtual_judge import VirtualJudgeOutput, stream_judge_artifact
from spider_forge.web import create_app


PLATE_READY_BUDGET_MS = 5000.0


def _parse_sse_events(raw_text: str) -> list[dict]:
    events: list[dict] = []
    for line in raw_text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                events.append(json.loads(payload))
    return events


def _passing_verdict_json(summary: str) -> str:
    return VirtualJudgeOutput(
        verdict="PASS",
        intent_alignment={"status": "PASS", "note": "Matches requested part geometry."},
        feature_placement={"status": "PASS", "note": "Mating features properly placed."},
        visual_clearance={"status": "PASS", "note": "Clearance visible against ghost reference."},
        printability_orientation={"status": "PASS", "note": "Flat bed contact without supports."},
        ergonomics_safety={"status": "PASS", "note": "No sharp edges or thin slivers."},
        flags=[],
        summary=summary,
        cannot_verify_without_printer=["FDM horizontal hole/slot shrinkage"],
    ).model_dump_json()


def test_phase1_e2e_cradle_shim_intake_spec_gate_build_and_streaming_judge(
    tmp_path: Path, monkeypatch
):
    """Full Phase 1 E2E evaluation for cradle_shim: intake -> discrepancy -> spec gate -> build -> SSE judge."""
    data_dir = tmp_path / "e2e_shim"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    # ------------------------------------------------------------------
    # Stage 1: Multi-turn stateful intake + discrepancy preservation
    # ------------------------------------------------------------------
    # Turn 1: Operator enters direct caliper reading for usable_opening_mm = 20.0 mm
    r_t1 = client.post(
        "/api/intake",
        json={
            "start_session": True,
            "part_type": "cradle_shim",
            "description": "desk phone cradle shim",
            "followup_answers": {"usable_opening_mm": 20.0},
        },
    )
    assert r_t1.status_code == 200
    d1 = r_t1.json()
    ses_id = d1["session_id"]
    caliper_eid = d1["evidence_by_key"]["usable_opening_mm"]
    assert d1["turn_count"] == 1
    assert d1["route_decision"]["outcome"] == "MISSING_EVIDENCE"
    assert d1["merged_measurements"]["usable_opening_mm"] == 20.0

    # Turn 2: Photo replay proposes usable_opening_mm = 17.0 mm (conflicts with 20.0 mm!)
    # and slot_width_mm = 78.0 mm. Direct caliper reading MUST win and surface discrepancy.
    r_t2 = client.post(
        "/api/intake",
        json={
            "session_id": ses_id,
            "use_sample_replay": True,
        },
    )
    assert r_t2.status_code == 200
    d2 = r_t2.json()
    assert d2["turn_count"] == 2
    assert d2["merged_measurements"]["usable_opening_mm"] == 20.0
    assert d2["merged_measurements"]["slot_width_mm"] == 78.0
    assert d2["evidence_by_key"]["usable_opening_mm"] == caliper_eid
    assert len(d2["discrepancies"]) == 1
    assert d2["discrepancies"][0]["key"] == "usable_opening_mm"
    assert d2["discrepancies"][0]["preserved_value_mm"] == 20.0
    assert d2["discrepancies"][0]["incoming_value_mm"] == 17.0
    assert d2["discrepancies"][0]["resolution"] == "preserved_user_measurement"

    # ------------------------------------------------------------------
    # Stage 2: Grounded MANUFACTURER_SPEC unit + retrieved-URL gate
    # ------------------------------------------------------------------
    replay_spec_payload = {
        "interaction_id": "ix_e2e_spec_1",
        "retrieved_sources": [
            {
                "url": "https://specs.example.com/cradle-dock",
                "text": "Official cradle pocket specs: Insertion depth: 28.0 mm. Device thickness: 2 inches.",
            }
        ],
        "dimensions": [
            # Adversarial #1: Unit mismatch ("2 inches" claimed as "mm") -> MUST be rejected
            {
                "key": "device_thickness_mm",
                "value_as_written": 2.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Device thickness: 2 inches",
                "source_url": "https://specs.example.com/cradle-dock",
                "source_title": "Cradle Dock Specs",
            },
            # Adversarial #2: Hallucinated URL not in retrieved_sources -> MUST be rejected
            {
                "key": "slot_width_mm",
                "value_as_written": 80.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Slot width: 80.0 mm",
                "source_url": "https://hallucinated.example.org/fake-pdf",
                "source_title": "Fake PDF",
            },
            # Genuine grounded reading matching retrieved URL, quote, and unit -> ACCEPTED
            {
                "key": "insertion_depth_mm",
                "value_as_written": 28.0,
                "unit_as_written": "mm",
                "uncertainty_mm": 0.3,
                "verbatim_quote": "Insertion depth: 28.0 mm",
                "source_url": "https://specs.example.com/cradle-dock",
                "source_title": "Cradle Dock Specs",
            },
        ],
        "notes": "Mixed replay payload for E2E unit & URL gate evaluation.",
    }

    def grounded_replay_lookup(hardware_query, *, part_type=None, model=None, replay_payload=None):
        return lookup_manufacturer_specs(
            hardware_query,
            part_type=part_type,
            model="gemini-4-hydrogen",
            replay_payload=replay_spec_payload,
        )

    monkeypatch.setattr(sf_web, "lookup_manufacturer_specs", grounded_replay_lookup)

    # Turn 3: Combine grounded hardware_query + user device_thickness_mm -> TEMPLATE_MATCH
    r_t3 = client.post(
        "/api/intake",
        json={
            "session_id": ses_id,
            "hardware_query": "Desk Cradle Dock",
            "followup_answers": {"device_thickness_mm": 11.4},
        },
    )
    assert r_t3.status_code == 200
    d3 = r_t3.json()
    assert d3["turn_count"] == 3
    assert d3["route_decision"]["outcome"] == "TEMPLATE_MATCH"
    assert d3["route_decision"]["template_name"] == "cradle_shim"
    assert d3["merged_measurements"] == {
        "usable_opening_mm": 20.0,
        "slot_width_mm": 78.0,
        "device_thickness_mm": 11.4,
        "insertion_depth_mm": 28.0,
    }
    assert d3["accepted_from_spec"] == {"insertion_depth_mm": 28.0}
    rejected_reasons = {r["key"]: r["reason"] for r in d3["spec_lookup"]["rejected_specs"]}
    assert rejected_reasons["device_thickness_mm"] == "unit_mismatch_in_verbatim_quote"
    assert rejected_reasons["slot_width_mm"] == "unverified_source_url"

    # ------------------------------------------------------------------
    # Stage 3: Build cradle_shim coupons + full_shim and run SSE judge
    # ------------------------------------------------------------------
    r_build = client.post(
        "/api/build/shim",
        json={
            "usable_opening_mm": d3["merged_measurements"]["usable_opening_mm"],
            "opening_u_mm": 0.5,
            "device_thickness_mm": d3["merged_measurements"]["device_thickness_mm"],
            "device_u_mm": 0.3,
            "slot_width_mm": d3["merged_measurements"]["slot_width_mm"],
            "slot_width_u_mm": 0.5,
            "insertion_depth_mm": d3["merged_measurements"]["insertion_depth_mm"],
            "insertion_depth_u_mm": 0.5,
            "coupons_only": False,
        },
    )
    assert r_build.status_code == 200
    build = r_build.json()
    build_id = build["build_id"]
    assert build["all_gates_passed"] is True
    assert build["fit_readiness"] == "COUPON_REQUIRED"
    assert any(a["label"] == "full_shim" for a in build["artifacts"])

    verdict_json = _passing_verdict_json("Cradle shim 4-view geometry verified; coupon still required.")
    fake_events = [
        SimpleNamespace(event_type="interaction.created", interaction=SimpleNamespace(id="ix_e2e_shim_j")),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="thought_summary", text="Checking shim clearance against ghost phone."),
        ),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=verdict_json),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="ix_e2e_shim_j", status="completed", output_text=verdict_json),
        ),
    ]

    timing: dict[str, float | int | tuple[int, int] | None] = {
        "plate_ready_ms": None,
        "png_status_before_completed": None,
        "png_size": None,
    }
    real_stream = stream_judge_artifact
    t0 = time.perf_counter()

    def timed_stream(manifest, artifact, **kwargs):
        for ev in real_stream(manifest, artifact, offline=False, replay_events=fake_events):
            if ev["event"] == "plate_ready":
                timing["plate_ready_ms"] = (time.perf_counter() - t0) * 1000.0
                plate_path = Path(ev["render_plate_path"])
                r_png = client.get(f"/api/artifacts/{build_id}/{plate_path.name}")
                timing["png_status_before_completed"] = r_png.status_code
                assert r_png.content[:8] == b"\x89PNG\r\n\x1a\n"
                with Image.open(plate_path) as im:
                    timing["png_size"] = im.size
            yield ev

    monkeypatch.setattr(sf_web, "stream_judge_artifact", timed_stream)

    r_stream = client.post(
        f"/api/builds/{build_id}/judge/stream",
        json={"artifact_label": "full_shim", "offline": False},
    )
    assert r_stream.status_code == 200
    events = _parse_sse_events(r_stream.text)
    assert events[0]["event"] == "plate_ready"
    assert events[-1]["event"] == "completed"
    assert timing["plate_ready_ms"] is not None
    assert timing["plate_ready_ms"] < PLATE_READY_BUDGET_MS, (
        f"cradle_shim plate_ready took {timing['plate_ready_ms']:.1f} ms >= {PLATE_READY_BUDGET_MS} ms"
    )
    assert timing["png_status_before_completed"] == 200
    assert timing["png_size"] is not None and timing["png_size"][0] >= 800

    # Confirm COUPON_REQUIRED is strictly preserved after PASS visual critique
    assert events[-1]["critique"]["verdict"] == "PASS"
    assert events[-1]["critique"]["advisory_only"] is True
    assert events[-1]["build"]["fit_readiness"] == "COUPON_REQUIRED"

    conn = connect(data_dir / "forge.db")
    try:
        stored = get_part_build(conn, build_id)
        assert stored is not None
        assert stored.fit_readiness == "COUPON_REQUIRED"
        art = next(a for a in stored.artifacts if a.label == "full_shim")
        assert art.gate_report.visual_critique is not None
        assert art.gate_report.visual_critique.verdict == "PASS"
    finally:
        conn.close()


def test_phase1_e2e_d_shaft_knob_build_and_streaming_judge(tmp_path: Path, monkeypatch):
    """Full Phase 1 E2E evaluation for d_shaft_knob: grounded spec -> build -> SSE judge plate latency."""
    data_dir = tmp_path / "e2e_knob"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    # Verify /api/spec-lookup end-to-end with grounded replay_payload
    r_spec = client.post(
        "/api/spec-lookup",
        json={
            "hardware_query": "Bourns PTD90 D-shaft",
            "part_type": "d_shaft_knob",
            "replay_payload": {
                "interaction_id": "ix_e2e_knob_spec",
                "retrieved_sources": [
                    {
                        "url": "https://www.bourns.com/docs/Product-Datasheets/PTD90.pdf",
                        "text": "Shaft diameter: 6.0 mm. Flatted thickness: 4.5 mm. Shaft length: 15.0 mm.",
                    }
                ],
                "dimensions": [
                    {
                        "key": "shaft_diameter_mm",
                        "value_as_written": 6.0,
                        "unit_as_written": "mm",
                        "uncertainty_mm": 0.1,
                        "verbatim_quote": "Shaft diameter: 6.0 mm",
                        "source_url": "https://www.bourns.com/docs/Product-Datasheets/PTD90.pdf",
                        "source_title": "Bourns PTD90",
                    },
                    {
                        "key": "shaft_flat_thickness_mm",
                        "value_as_written": 4.5,
                        "unit_as_written": "mm",
                        "uncertainty_mm": 0.1,
                        "verbatim_quote": "Flatted thickness: 4.5 mm",
                        "source_url": "https://www.bourns.com/docs/Product-Datasheets/PTD90.pdf",
                        "source_title": "Bourns PTD90",
                    },
                ],
            },
        },
    )
    assert r_spec.status_code == 200
    spec_body = r_spec.json()
    accepted_map = {s["key"]: s["value_mm"] for s in spec_body["accepted_specs"]}
    assert accepted_map == {"shaft_diameter_mm": 6.0, "shaft_flat_thickness_mm": 4.5}

    # Build d_shaft_knob coupons + full_knob
    r_build = client.post(
        "/api/build/knob",
        json={
            "shaft_diameter_mm": accepted_map["shaft_diameter_mm"],
            "shaft_diameter_u_mm": 0.25,
            "shaft_flat_thickness_mm": accepted_map["shaft_flat_thickness_mm"],
            "shaft_flat_u_mm": 0.25,
            "shaft_length_mm": 15.0,
            "shaft_length_u_mm": 0.3,
            "knob_outer_diameter_mm": 28.0,
            "knob_height_mm": 18.0,
            "coupons_only": False,
        },
    )
    assert r_build.status_code == 200
    build = r_build.json()
    build_id = build["build_id"]
    assert build["all_gates_passed"] is True
    assert build["fit_readiness"] == "COUPON_REQUIRED"
    assert any(a["label"] == "full_knob" for a in build["artifacts"])

    verdict_json = _passing_verdict_json("D-shaft knob 4-view geometry verified; physical coupon still required.")
    fake_events = [
        SimpleNamespace(event_type="interaction.created", interaction=SimpleNamespace(id="ix_e2e_knob_j")),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="thought_summary", text="Checking D-bore flat alignment and skirt clearance."),
        ),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=verdict_json),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="ix_e2e_knob_j", status="completed", output_text=verdict_json),
        ),
    ]

    timing: dict[str, float | int | None] = {
        "plate_ready_ms": None,
        "png_status_before_completed": None,
    }
    real_stream = stream_judge_artifact
    t0 = time.perf_counter()

    def timed_stream(manifest, artifact, **kwargs):
        for ev in real_stream(manifest, artifact, offline=False, replay_events=fake_events):
            if ev["event"] == "plate_ready":
                timing["plate_ready_ms"] = (time.perf_counter() - t0) * 1000.0
                plate_name = Path(ev["render_plate_path"]).name
                r_png = client.get(f"/api/artifacts/{build_id}/{plate_name}")
                timing["png_status_before_completed"] = r_png.status_code
                assert r_png.content[:8] == b"\x89PNG\r\n\x1a\n"
            yield ev

    monkeypatch.setattr(sf_web, "stream_judge_artifact", timed_stream)

    r_stream = client.post(
        f"/api/builds/{build_id}/judge/stream",
        json={"artifact_label": "full_knob", "offline": False},
    )
    assert r_stream.status_code == 200
    events = _parse_sse_events(r_stream.text)
    assert events[0]["event"] == "plate_ready"
    assert events[-1]["event"] == "completed"
    assert timing["plate_ready_ms"] is not None
    assert timing["plate_ready_ms"] < PLATE_READY_BUDGET_MS, (
        f"d_shaft_knob plate_ready took {timing['plate_ready_ms']:.1f} ms >= {PLATE_READY_BUDGET_MS} ms"
    )
    assert timing["png_status_before_completed"] == 200
    assert events[-1]["critique"]["verdict"] == "PASS"
    assert events[-1]["critique"]["advisory_only"] is True
    assert events[-1]["build"]["fit_readiness"] == "COUPON_REQUIRED"

    conn = connect(data_dir / "forge.db")
    try:
        stored = get_part_build(conn, build_id)
        assert stored is not None
        assert stored.fit_readiness == "COUPON_REQUIRED"
        art = next(a for a in stored.artifacts if a.label == "full_knob")
        assert art.gate_report.visual_critique is not None
        assert art.gate_report.visual_critique.advisory_only is True
    finally:
        conn.close()
