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
from spider_forge.db import connect, get_intake_session, get_part_build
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
    assert d_hw["accepted_from_spec"] == {"insertion_depth_mm": 28.0}
    assert "device_thickness_mm" not in d_hw["accepted_from_spec"]
    assert len(d_hw["spec_lookup"]["accepted_specs"]) == 2

    # Stateless mode also excludes overridden user/photo measurements from accepted_from_spec
    r_hw_stateless = client.post(
        "/api/intake",
        json={
            "use_sample_replay": True,
            "hardware_query": "iPhone 15 Pro + Desk Cradle",
            "followup_answers": {"device_thickness_mm": 11.4},
        },
    )
    assert r_hw_stateless.status_code == 200
    d_hw_sl = r_hw_stateless.json()
    assert d_hw_sl["merged_measurements"]["device_thickness_mm"] == 11.4
    assert d_hw_sl["accepted_from_spec"] == {"insertion_depth_mm": 28.0}
    assert "device_thickness_mm" not in d_hw_sl["accepted_from_spec"]

    # 3. Unknown session_id with run_pre_gate=True returns 404 BEFORE invoking run_photo_pre_gate
    pre_gate_calls = {"count": 0}

    def spy_pre_gate_block(*args, **kwargs):
        pre_gate_calls["count"] += 1
        return fake_pre_gate_block(*args, **kwargs)

    monkeypatch.setattr(sf_web, "run_photo_pre_gate", spy_pre_gate_block)
    r_unknown = client.post(
        "/api/intake",
        json={
            "session_id": "ses_missing0000",
            "description": "gear tooth wheel",
            "image_base64": base64.b64encode(PNG_1X1).decode("ascii"),
            "image_mime_type": "image/png",
            "run_pre_gate": True,
        },
    )
    assert r_unknown.status_code == 404
    assert pre_gate_calls["count"] == 0

    # 4. Active Turn 1 session + pre-gate OUT_OF_SCOPE block preserves existing turn_count=1
    r_t1 = client.post("/api/intake", json={"use_sample_replay": True, "start_session": True})
    assert r_t1.status_code == 200
    ses_id = r_t1.json()["session_id"]
    assert r_t1.json()["turn_count"] == 1

    r_blocked_turn = client.post(
        "/api/intake",
        json={
            "session_id": ses_id,
            "description": "gear tooth wheel",
            "image_base64": base64.b64encode(PNG_1X1).decode("ascii"),
            "image_mime_type": "image/png",
            "run_pre_gate": True,
        },
    )
    assert r_blocked_turn.status_code == 200
    d_bt = r_blocked_turn.json()
    assert d_bt["route_decision"]["outcome"] == "OUT_OF_SCOPE"
    assert d_bt["session_id"] == ses_id
    assert d_bt["turn_count"] == 1
    assert pre_gate_calls["count"] == 1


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


def test_browser_streaming_judge_stale_guard_error_state_and_session_turn_count(tmp_path: Path):
    """Headless-Chrome regression for P2 SSE stale-stream guards, stream errors, and pre-gate turn count."""
    import os
    import shutil
    import socket
    import subprocess
    import textwrap
    import threading
    import time

    import pytest
    import uvicorn

    chrome_candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    chrome_bin = next((p for p in chrome_candidates if p and Path(p).is_file()), None)
    if chrome_bin is None or not shutil.which("node"):
        pytest.skip("Headless Chrome or Node not available.")

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    data_dir = tmp_path / "wb_browser"
    app = create_app(data_dir=data_dir)
    tc = TestClient(app)
    r_build = tc.post(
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
    build_json = r_build.json()
    build_id = build_json["build_id"]

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    node_script = textwrap.dedent(
        r"""
        const { spawn } = require("child_process");
        const fs = require("fs");
        const os = require("os");
        const path = require("path");

        const chromeBin = process.env.CHROME_BIN;
        const baseUrl = process.env.WORKBENCH_URL;
        const debugPort = Number(process.env.CDP_PORT);

        function assert(cond, msg) {
          if (!cond) throw new Error("ASSERTION FAILED: " + msg);
        }

        async function waitForDebuggerUrl(p, timeoutMs = 10000) {
          const start = Date.now();
          while (Date.now() - start < timeoutMs) {
            try {
              const res = await fetch(`http://127.0.0.1:${p}/json/list`);
              if (res.ok) {
                const pages = await res.json();
                const page = pages.find((pg) => pg.type === "page" && pg.webSocketDebuggerUrl);
                if (page) return page.webSocketDebuggerUrl;
              }
            } catch (_) {}
            await new Promise((r) => setTimeout(r, 80));
          }
          throw new Error("Timed out waiting for Chrome CDP endpoint");
        }

        class CDP {
          constructor(wsUrl) {
            this.ws = new WebSocket(wsUrl);
            this.nextId = 1;
            this.pending = new Map();
            this.ready = new Promise((resolve, reject) => {
              this.ws.addEventListener("open", resolve, { once: true });
              this.ws.addEventListener("error", reject, { once: true });
            });
            this.ws.addEventListener("message", (ev) => {
              const msg = JSON.parse(String(ev.data));
              if (msg.id && this.pending.has(msg.id)) {
                const { resolve, reject } = this.pending.get(msg.id);
                this.pending.delete(msg.id);
                if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
                else resolve(msg.result);
              }
            });
          }
          async send(method, params = {}) {
            await this.ready;
            const id = this.nextId++;
            return new Promise((resolve, reject) => {
              this.pending.set(id, { resolve, reject });
              this.ws.send(JSON.stringify({ id, method, params }));
            });
          }
          async evalAsync(expr) {
            const res = await this.send("Runtime.evaluate", {
              expression: expr,
              awaitPromise: true,
              returnByValue: true,
            });
            if (res.exceptionDetails) {
              throw new Error(res.exceptionDetails.text || JSON.stringify(res.exceptionDetails));
            }
            return res.result ? res.result.value : undefined;
          }
          close() { try { this.ws.close(); } catch (_) {} }
        }

        async function main() {
          const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "sf-p1-"));
          const chrome = spawn(
            chromeBin,
            [
              "--headless=new",
              "--disable-gpu",
              "--no-first-run",
              "--no-default-browser-check",
              `--remote-debugging-port=${debugPort}`,
              `--user-data-dir=${profileDir}`,
              "--window-size=1440,1024",
              "about:blank",
            ],
            { stdio: "ignore" }
          );
          let cdp;
          try {
            const wsUrl = await waitForDebuggerUrl(debugPort);
            cdp = new CDP(wsUrl);
            await cdp.send("Page.enable");
            await cdp.send("Runtime.enable");
            await cdp.send("Page.navigate", { url: baseUrl });
            await new Promise((r) => setTimeout(r, 700));

            const out = await cdp.evalAsync(`(async () => {
              const origFetch = window.fetch.bind(window);
              const enc = new TextEncoder();
              const controllers = [];
              let callIdx = 0;

              window.fetch = async (url, opts = {}) => {
                if (typeof url === "string" && url.includes("/judge/stream")) {
                  callIdx += 1;
                  const idx = callIdx;
                  const body = new ReadableStream({
                    start(controller) {
                      controllers.push({ idx, controller, body: JSON.parse(opts.body) });
                    },
                  });
                  return new Response(body, {
                    status: 200,
                    headers: { "Content-Type": "text/event-stream" },
                  });
                }
                return origFetch(url, opts);
              };

              const pushEv = (c, obj) => {
                c.controller.enqueue(enc.encode("data: " + JSON.stringify(obj) + "\\n\\n"));
              };

              const b0 = state.activeBuild;
              const art0 = b0.artifacts[0];
              const art1 = b0.artifacts[1];

              // Repro A: Start Stream #1 on art0, switch to art1 on SAME build, start Stream #2
              const p1 = runVirtualJudgeForActiveArtifact();
              await new Promise((r) => setTimeout(r, 40));
              const c1 = controllers[0];

              // Switch to art1 on same build
              await loadArtifactPreview(state.activeBuild, art1);
              const p2 = runVirtualJudgeForActiveArtifact();
              await new Promise((r) => setTimeout(r, 40));
              const c2 = controllers[1];

              // Stream #2 emits plate_ready + thought_delta
              pushEv(c2, {
                event: "plate_ready",
                build_id: b0.build_id,
                artifact_label: art1.label,
                render_plate_url: "/static/style.css",
                assembly_report: { passed: true, summary: "Stream 2 assembly OK" },
              });
              pushEv(c2, { event: "thought_delta", text: "Stream 2 live thought" });
              await new Promise((r) => setTimeout(r, 40));

              // Now stale Stream #1 finishes with completed!
              const updatedBuild1 = JSON.parse(JSON.stringify(b0));
              updatedBuild1.artifacts[0].gate_report.visual_critique = {
                advisory_only: true,
                model: "test_judge_1",
                verdict: "PASS",
                assembly_passed: true,
                summary: "Art0 done",
                rubric: {},
                flags: [],
                cannot_verify_without_printer: [],
              };
              pushEv(c1, {
                event: "completed",
                offline_used: true,
                build: updatedBuild1,
                artifact_label: art0.label,
                critique: updatedBuild1.artifacts[0].gate_report.visual_critique,
              });
              c1.controller.close();
              await p1;
              await new Promise((r) => setTimeout(r, 40));

              // Stream #2's live plate & log MUST still be intact (not wiped by Stream #1)
              const afterStale1Complete = {
                hasLiveLog: Boolean(document.querySelector("#virtual-judge-body .judge-live-log")),
                liveLogText: (document.querySelector("#virtual-judge-body .judge-live-log") || {}).textContent || "",
                btnDisabled: document.getElementById("btn-run-judge").disabled,
                bannerText: document.getElementById("status-banner").textContent,
              };

              // Now complete Stream #2
              const updatedBuild2 = JSON.parse(JSON.stringify(b0));
              updatedBuild2.artifacts[1].gate_report.visual_critique = {
                advisory_only: true,
                model: "test_judge_2",
                verdict: "WARN",
                assembly_passed: true,
                summary: "Art1 warn",
                rubric: {},
                flags: [],
                cannot_verify_without_printer: [],
              };
              pushEv(c2, {
                event: "completed",
                offline_used: true,
                build: updatedBuild2,
                artifact_label: art1.label,
                critique: updatedBuild2.artifacts[1].gate_report.visual_critique,
              });
              c2.controller.close();
              await p2;
              await new Promise((r) => setTimeout(r, 40));

              const afterStream2Complete = {
                bodyText: document.getElementById("virtual-judge-body").textContent,
                bannerText: document.getElementById("status-banner").textContent,
                art0CritiquePreserved: Boolean(state.activeBuild.artifacts[0].gate_report.visual_critique),
                art1CritiquePreserved: Boolean(state.activeBuild.artifacts[1].gate_report.visual_critique),
              };

              // Repro B: Switch away & back, start Stream #2b, stale Stream #1b errors -> Stream #2b untouched
              const p1b = runVirtualJudgeForActiveArtifact();
              await new Promise((r) => setTimeout(r, 40));
              const c1b = controllers[controllers.length - 1];
              await loadArtifactPreview(state.activeBuild, art0);
              await loadArtifactPreview(state.activeBuild, art1);
              const p2b = runVirtualJudgeForActiveArtifact();
              await new Promise((r) => setTimeout(r, 40));
              const c2b = controllers[controllers.length - 1];
              pushEv(c2b, { event: "thought_delta", text: "Stream 2b active log" });
              await new Promise((r) => setTimeout(r, 40));
              // Stale Stream #1b now emits an error event
              pushEv(c1b, { event: "error", detail: "Stale stream 1b error should be ignored" });
              c1b.controller.close();
              await p1b;
              await new Promise((r) => setTimeout(r, 40));
              const afterStale1bError = {
                liveLogText: (document.querySelector("#virtual-judge-body .judge-live-log") || {}).textContent || "",
                hasErrBadge: Boolean(document.querySelector("#virtual-judge-body .badge.err")),
                btnDisabled: document.getElementById("btn-run-judge").disabled,
                bannerText: document.getElementById("status-banner").textContent,
              };
              // Finish Stream #2b cleanly
              pushEv(c2b, {
                event: "completed",
                offline_used: true,
                build: updatedBuild2,
                artifact_label: art1.label,
                critique: updatedBuild2.artifacts[1].gate_report.visual_critique,
              });
              c2b.controller.close();
              await p2b;
              await new Promise((r) => setTimeout(r, 40));

              // Repro C: Active stream SSE error updates header badge to FAILED + logs [error]
              const p3 = runVirtualJudgeForActiveArtifact();
              await new Promise((r) => setTimeout(r, 40));
              const c3 = controllers[controllers.length - 1];
              pushEv(c3, { event: "error", detail: "Simulated upstream 429 rate limit" });
              c3.controller.close();
              await p3;
              await new Promise((r) => setTimeout(r, 40));

              const afterStream3Error = {
                bodyText: document.getElementById("virtual-judge-body").textContent,
                hasErrBadge: Boolean(document.querySelector("#virtual-judge-body .badge.err")),
                btnDisabled: document.getElementById("btn-run-judge").disabled,
                bannerText: document.getElementById("status-banner").textContent,
              };

              // Repro D: Pre-gate blocked response does not inflate Turn 1 -> Turn 2
              document.getElementById("mode-intake").click();
              renderIntakeResult({
                session_id: "ses_test123456",
                turn_count: 1,
                route_decision: { outcome: "MISSING_EVIDENCE", template_name: "cradle_shim", reason: "Need more dims" },
                discrepancies: [
                  {
                    key: "usable_opening_mm",
                    preserved_value_mm: 20.0,
                    preserved_source: "USER_MEASUREMENT",
                    incoming_value_mm: 17.0,
                    incoming_source: "PHOTO_REPLAY",
                    resolution: "preserved_user_measurement",
                  },
                ],
              });
              const discrepancyNotices = Array.from(
                document.querySelectorAll("#intake-result .notice.warn")
              ).map((n) => n.textContent);
              renderIntakeResult({
                session_id: "ses_test123456",
                turn_count: 0,
                route_decision: { outcome: "OUT_OF_SCOPE", reason: "Pre-gate blocked" },
                pre_gate: { warnings: ["No scale detected"] },
              });
              const sessionBadgeAfterBlock = document.getElementById("intake-session-badge").textContent;
              const intakeResultAfterBlock = document.getElementById("intake-result").textContent;

              window.fetch = origFetch;
              return {
                afterStale1Complete,
                afterStream2Complete,
                afterStale1bError,
                afterStream3Error,
                discrepancyNotices,
                sessionBadgeAfterBlock,
                intakeResultAfterBlock,
              };
            })()`);

            assert(
              out.afterStale1Complete.hasLiveLog &&
                out.afterStale1Complete.liveLogText.includes("Stream 2 live thought") &&
                out.afterStale1Complete.btnDisabled === true &&
                !out.afterStale1Complete.bannerText.includes("coupon_nominal"),
              "Stale Stream #1 clobbered active Stream #2: " + JSON.stringify(out.afterStale1Complete)
            );
            assert(
              out.afterStream2Complete.bodyText.includes("VIRTUAL JUDGE: WARN") &&
                out.afterStream2Complete.art0CritiquePreserved &&
                out.afterStream2Complete.art1CritiquePreserved,
              "Stream #2 completion or merged critiques failed: " + JSON.stringify(out.afterStream2Complete)
            );
            assert(
              out.afterStale1bError.liveLogText.includes("Stream 2b active log") &&
                !out.afterStale1bError.hasErrBadge &&
                out.afterStale1bError.btnDisabled === true &&
                !out.afterStale1bError.bannerText.includes("Stale stream 1b error"),
              "Stale Stream #1b error clobbered active Stream #2b: " + JSON.stringify(out.afterStale1bError)
            );
            assert(
              out.afterStream3Error.hasErrBadge &&
                out.afterStream3Error.bodyText.includes("VIRTUAL JUDGE: FAILED") &&
                out.afterStream3Error.bodyText.includes("[error] Simulated upstream 429 rate limit") &&
                out.afterStream3Error.btnDisabled === false &&
                out.afterStream3Error.bannerText.includes("Simulated upstream 429 rate limit"),
              "Stream error left stuck badge or missing error log: " + JSON.stringify(out.afterStream3Error)
            );
            assert(
              out.discrepancyNotices.length === 1 &&
                out.discrepancyNotices[0].includes("usable_opening_mm") &&
                out.discrepancyNotices[0].includes("20.00 mm") &&
                out.discrepancyNotices[0].includes("17.00 mm"),
              "Discrepancy notice missing or malformed: " + JSON.stringify(out.discrepancyNotices)
            );
            assert(
              out.sessionBadgeAfterBlock === "Session ses_test123456 · Turn 1" &&
                out.intakeResultAfterBlock.includes("No scale detected"),
              "Pre-gate block corrupted turn count or omitted warning: " + JSON.stringify(out)
            );
          } finally {
            if (cdp) cdp.close();
            try { chrome.kill("SIGKILL"); } catch (_) {}
            try { fs.rmSync(profileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 }); } catch (_) {}
          }
        }

        main().catch((err) => {
          console.error(err);
          process.exit(1);
        });
        """
    )

    try:
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        env = {
            **os.environ,
            "CHROME_BIN": chrome_bin,
            "WORKBENCH_URL": f"http://127.0.0.1:{port}",
            "CDP_PORT": str(_free_port()),
        }
        proc = subprocess.run(
            ["node", "-e", node_script],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Chrome regression failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_p2_failed_hardware_query_returns_400_with_zero_db_mutation(tmp_path: Path, monkeypatch):
    """P2 regression: failed datasheet lookup must not commit a turn or orphan a new session."""
    data_dir = tmp_path / "wb_atomic"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    def failing_lookup(hardware_query, *, part_type=None, model=None, replay_payload=None):
        raise RuntimeError("Simulated datasheet lookup outage")

    monkeypatch.setattr(sf_web, "lookup_manufacturer_specs", failing_lookup)

    # Case 1: New session (start_session=True) + failing hardware_query -> 400 and zero DB rows
    r_new_fail = client.post(
        "/api/intake",
        json={
            "use_sample_replay": True,
            "start_session": True,
            "hardware_query": "Nonexistent Device 9000",
        },
    )
    assert r_new_fail.status_code == 400
    assert "Simulated datasheet lookup outage" in r_new_fail.json()["detail"]

    conn = connect(data_dir / "forge.db")
    try:
        ses_count = conn.execute("SELECT COUNT(*) FROM intake_sessions").fetchone()[0]
        ev_count = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
        assert ses_count == 0
        assert ev_count == 0
    finally:
        conn.close()

    # Case 2: Existing session Turn 1 succeeds, Turn 2 fails hardware_query -> zero mutation
    r_t1 = client.post(
        "/api/intake",
        json={"use_sample_replay": True, "start_session": True},
    )
    assert r_t1.status_code == 200
    d1 = r_t1.json()
    ses_id = d1["session_id"]
    assert d1["turn_count"] == 1
    assert d1["merged_measurements"] == {"usable_opening_mm": 17.0, "slot_width_mm": 78.0}

    conn = connect(data_dir / "forge.db")
    try:
        ev_count_after_t1 = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    finally:
        conn.close()

    r_t2_fail = client.post(
        "/api/intake",
        json={
            "session_id": ses_id,
            "followup_answers": {"device_thickness_mm": 11.4},
            "hardware_query": "Broken Datasheet Query",
        },
    )
    assert r_t2_fail.status_code == 400

    conn = connect(data_dir / "forge.db")
    try:
        persisted = get_intake_session(conn, ses_id)
        assert persisted is not None
        assert persisted["turn_count"] == 1
        assert persisted["accepted_measurements"] == {
            "usable_opening_mm": 17.0,
            "slot_width_mm": 78.0,
        }
        assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == ev_count_after_t1
    finally:
        conn.close()

    # Subsequent valid turn sees turn_count == 2 (not 3) and no leaked 11.4 from failed request
    r_t2_ok = client.post(
        "/api/intake",
        json={
            "session_id": ses_id,
            "followup_answers": {"insertion_depth_mm": 28.0},
        },
    )
    assert r_t2_ok.status_code == 200
    d2 = r_t2_ok.json()
    assert d2["turn_count"] == 2
    assert "device_thickness_mm" not in d2["merged_measurements"]
    assert d2["merged_measurements"]["insertion_depth_mm"] == 28.0


def test_p1_api_intake_preserves_caliper_over_conflicting_photo_and_surfaces_discrepancies(
    tmp_path: Path,
):
    """P1 regression: Turn 1 caliper USER_MEASUREMENT (20.0 mm) is preserved over Turn 2 photo (17.0 mm)."""
    data_dir = tmp_path / "wb_discrepancy"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

    # Turn 1: User enters direct caliper measurement for usable_opening_mm = 20.0 mm
    r1 = client.post(
        "/api/intake",
        json={
            "start_session": True,
            "part_type": "cradle_shim",
            "description": "desk phone cradle",
            "followup_answers": {"usable_opening_mm": 20.0},
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    ses_id = d1["session_id"]
    orig_eid = d1["evidence_by_key"]["usable_opening_mm"]
    assert d1["merged_measurements"]["usable_opening_mm"] == 20.0
    assert d1["discrepancies"] == []

    # Turn 2: Photo replay proposes usable_opening_mm = 17.0 mm plus slot_width_mm = 78.0 mm
    r2 = client.post(
        "/api/intake",
        json={
            "session_id": ses_id,
            "use_sample_replay": True,
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["turn_count"] == 2
    assert d2["merged_measurements"]["usable_opening_mm"] == 20.0
    assert d2["merged_measurements"]["slot_width_mm"] == 78.0
    assert d2["evidence_by_key"]["usable_opening_mm"] == orig_eid
    assert len(d2["discrepancies"]) == 1
    disc = d2["discrepancies"][0]
    assert disc["key"] == "usable_opening_mm"
    assert disc["preserved_value_mm"] == 20.0
    assert disc["incoming_value_mm"] == 17.0
    assert disc["preserved_evidence_id"] == orig_eid
    assert disc["resolution"] == "preserved_user_measurement"

    # Verify conflicting photo reading was logged with status='CONFLICTING' in SQLite
    conn = connect(data_dir / "forge.db")
    try:
        row = conn.execute(
            "SELECT status, value_json FROM evidence WHERE id = ?",
            (disc["incoming_evidence_id"],),
        ).fetchone()
        assert row is not None
        assert row["status"] == "CONFLICTING"
        assert json.loads(row["value_json"]) == 17.0
    finally:
        conn.close()


def test_p2_judge_stream_premature_eof_emits_error_and_does_not_persist_critique(
    tmp_path: Path, monkeypatch
):
    """P2 regression: premature EOF without interaction.completed yields SSE error and leaves DB/manifest untouched."""
    data_dir = tmp_path / "wb_eof"
    app = create_app(data_dir=data_dir)
    client = TestClient(app)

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
    manifest_disk = Path(build["artifacts"][0]["stl_path"]).parent / "manifest.json"
    manifest_before = manifest_disk.read_text(encoding="utf-8")

    # Replay events that stream a full JSON text delta but drop BEFORE interaction.completed
    verdict_json = VirtualJudgeOutput(
        verdict="PASS",
        intent_alignment={"status": "PASS", "note": "ok"},
        feature_placement={"status": "PASS", "note": "ok"},
        visual_clearance={"status": "PASS", "note": "ok"},
        printability_orientation={"status": "PASS", "note": "ok"},
        ergonomics_safety={"status": "PASS", "note": "ok"},
        flags=[],
        summary="Truncated stream should never persist.",
        cannot_verify_without_printer=["printer variance"],
    ).model_dump_json()

    truncated_events = [
        SimpleNamespace(event_type="interaction.created", interaction=SimpleNamespace(id="ix_eof_1")),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=verdict_json),
        ),
    ]

    real_stream = stream_judge_artifact

    def truncated_stream(manifest, artifact, **kwargs):
        yield from real_stream(
            manifest,
            artifact,
            offline=False,
            replay_events=truncated_events,
        )

    monkeypatch.setattr(sf_web, "stream_judge_artifact", truncated_stream)

    r_stream = client.post(
        f"/api/builds/{build_id}/judge/stream",
        json={"artifact_label": target_label, "offline": False},
    )
    assert r_stream.status_code == 200
    events = _parse_sse_events(r_stream.text)
    event_names = [e["event"] for e in events]
    assert "plate_ready" in event_names
    assert "completed" not in event_names
    assert event_names[-1] == "error"
    assert "premature EOF" in events[-1]["detail"]

    # Confirm SQLite and manifest.json were NOT updated with visual_critique
    conn = connect(data_dir / "forge.db")
    try:
        stored = get_part_build(conn, build_id)
        assert stored is not None
        art = next(a for a in stored.artifacts if a.label == target_label)
        assert art.gate_report.visual_critique is None
    finally:
        conn.close()

    assert manifest_disk.read_text(encoding="utf-8") == manifest_before
