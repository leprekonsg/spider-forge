"""Unit tests for streaming Virtual Judge (`stream_judge_artifact`) and `interaction_id`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from spider_forge.config import default_printer_profile, load_contract
from spider_forge.schemas import CradleShimInput
from spider_forge.templates.cradle_shim import build_cradle_shim_bundle
from spider_forge.virtual_judge import (
    VIRTUAL_JUDGE_SYSTEM_INSTRUCTION,
    RubricItem,
    VirtualJudgeOutput,
    judge_artifact,
    stream_judge_artifact,
)


def _sample_vlm_output(verdict: str = "PASS") -> VirtualJudgeOutput:
    return VirtualJudgeOutput(
        verdict=verdict,  # type: ignore[arg-type]
        intent_alignment=RubricItem(status="PASS", note="Matches cradle shim geometry."),
        feature_placement=RubricItem(status="PASS", note="Chamfer and retainer lip aligned."),
        visual_clearance=RubricItem(status="PASS", note="Clear gap against ghost device."),
        printability_orientation=RubricItem(status="PASS", note="Flat front rests on bed."),
        ergonomics_safety=RubricItem(status="PASS", note="Clean rounded profile."),
        flags=[],
        summary="Visual inspection confirms expected shim layout.",
        cannot_verify_without_printer=["Real FDM print shrinkage"],
    )


def _build_test_shim(tmp_path: Path):
    policy = load_contract()
    profile = default_printer_profile(policy)
    inp = CradleShimInput(
        usable_opening_mm=17.0,
        device_thickness_mm=11.4,
        slot_width_mm=78.0,
        insertion_depth_mm=28.0,
    )
    manifest = build_cradle_shim_bundle(
        inp, profile, policy, out_dir=tmp_path / "shim", coupons_only=True
    )
    return manifest, manifest.artifacts[0]


def test_stream_judge_offline_order_and_immediate_plate_on_disk(tmp_path: Path):
    manifest, art = _build_test_shim(tmp_path)

    gen = stream_judge_artifact(manifest, art, offline=True)

    # First event must be plate_ready and the PNG must already exist on disk before completed runs
    ev1 = next(gen)
    assert ev1["event"] == "plate_ready"
    assert ev1["build_id"] == manifest.build_id
    assert ev1["artifact_label"] == art.label
    plate_path = Path(ev1["render_plate_path"])
    assert plate_path.is_file()
    assert plate_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert ev1["assembly_report"]["passed"] is True

    # Second (and final) event in offline mode must be completed
    rest = list(gen)
    assert [e["event"] for e in rest] == ["completed"]
    ev2 = rest[0]
    assert ev2["offline_used"] is True
    assert ev2["interaction_id"] is None
    assert ev2["result"]["interaction_id"] is None
    assert ev2["result"]["critique"]["advisory_only"] is True
    assert ev2["result"]["critique"]["verdict"] == "PASS"
    assert ev2["result"]["critique"]["model"] == "deterministic_virtual_judge"


def test_stream_judge_honors_offline_replay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest, art = _build_test_shim(tmp_path)
    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    events = list(stream_judge_artifact(manifest, art, offline=False))
    assert [e["event"] for e in events] == ["plate_ready", "completed"]
    assert events[-1]["offline_used"] is True
    assert events[-1]["result"]["critique"]["model"] == "deterministic_virtual_judge"


def test_stream_judge_simulated_sse_deltas_and_interaction_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    manifest, art = _build_test_shim(tmp_path)
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)

    payload_json = _sample_vlm_output("PASS").model_dump_json()
    mid = len(payload_json) // 2
    chunk1, chunk2 = payload_json[:mid], payload_json[mid:]

    replay_events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="ix_stream_001", status="in_progress"),
        ),
        SimpleNamespace(event_type="step.start", index=0),
        # Test direct delta.text shape (mock/simple shape)
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="thought_summary", text="Checking mating gap against ghost envelope."),
        ),
        # Test nested delta.content.text shape (google-genai ThoughtSummaryDelta shape)
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(
                type="thought_summary",
                content=SimpleNamespace(type="text", text="Verifying flat_front bed contact."),
            ),
        ),
        SimpleNamespace(event_type="step.stop", index=0),
        SimpleNamespace(event_type="step.start", index=1),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=chunk1),
        ),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=chunk2),
        ),
        SimpleNamespace(event_type="step.stop", index=1),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(
                id="ix_stream_001",
                status="completed",
                output_text=payload_json,
            ),
        ),
    ]

    events = list(
        stream_judge_artifact(
            manifest,
            art,
            model="gemini-4-neon",
            thinking_level="MEDIUM",
            replay_events=replay_events,
        )
    )
    assert [e["event"] for e in events] == [
        "plate_ready",
        "status",
        "thought_delta",
        "thought_delta",
        "text_delta",
        "text_delta",
        "completed",
    ]
    assert "gemini-4-neon (medium)" in events[1]["message"]
    assert events[2]["text"] == "Checking mating gap against ghost envelope."
    assert events[3]["text"] == "Verifying flat_front bed contact."
    assert events[4]["chars"] == len(chunk1)
    assert events[5]["chars"] == len(payload_json)

    completed = events[-1]
    assert completed["interaction_id"] == "ix_stream_001"
    assert completed["offline_used"] is False
    assert completed["result"]["interaction_id"] == "ix_stream_001"
    assert completed["result"]["critique"]["model"] == "gemini-4-neon"
    assert completed["result"]["critique"]["verdict"] == "PASS"
    assert completed["result"]["critique"]["advisory_only"] is True


def test_stream_judge_falls_back_to_completed_output_text_when_no_text_deltas(tmp_path: Path):
    manifest, art = _build_test_shim(tmp_path)
    payload_json = _sample_vlm_output("PASS").model_dump_json()

    replay_events = [
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(
                id="ix_fallback_42",
                status="completed",
                output_text=payload_json,
            ),
        )
    ]
    events = list(stream_judge_artifact(manifest, art, replay_events=replay_events))
    assert [e["event"] for e in events] == ["plate_ready", "status", "completed"]
    assert events[-1]["interaction_id"] == "ix_fallback_42"
    assert events[-1]["result"]["critique"]["verdict"] == "PASS"


def test_stream_judge_redacts_secrets_in_thought_delta_and_errors(tmp_path: Path):
    manifest, art = _build_test_shim(tmp_path)
    secret = "AIzaSyFakeSecretKey1234567890"
    payload_json = _sample_vlm_output("PASS").model_dump_json()

    # 1. Secret inside thought_summary delta must be redacted
    replay_events = [
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="thought_summary", text=f"Debug leak {secret} observed"),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="ix_sec_1", status="completed", output_text=payload_json),
        ),
    ]
    events = list(stream_judge_artifact(manifest, art, replay_events=replay_events))
    thought_evs = [e for e in events if e["event"] == "thought_delta"]
    assert len(thought_evs) == 1
    assert secret not in thought_evs[0]["text"]
    assert "[redacted]" in thought_evs[0]["text"]

    # 2. Mid-stream exception containing API key must redact key
    def failing_stream():
        yield SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="thought_summary", text="Starting check"),
        )
        raise ValueError(f"Upstream rejected key={secret}")

    gen = stream_judge_artifact(manifest, art, replay_events=failing_stream())
    assert next(gen)["event"] == "plate_ready"
    assert next(gen)["event"] == "status"
    assert next(gen)["event"] == "thought_delta"
    with pytest.raises(RuntimeError) as exc_info:
        next(gen)
    assert secret not in str(exc_info.value)
    assert "[redacted]" in str(exc_info.value)

    # 3. HTTP 429 error classification
    class RateLimitError(Exception):
        status_code = 429

    def rate_limited_stream():
        if False:
            yield None
        raise RateLimitError("too many requests")

    gen_429 = stream_judge_artifact(manifest, art, replay_events=rate_limited_stream())
    assert next(gen_429)["event"] == "plate_ready"
    assert next(gen_429)["event"] == "status"
    with pytest.raises(RuntimeError, match="HTTP 429"):
        next(gen_429)

    # 4. TimeoutError classification
    def timeout_stream():
        if False:
            yield None
        raise TimeoutError("stream stalled")

    gen_to = stream_judge_artifact(manifest, art, replay_events=timeout_stream())
    assert next(gen_to)["event"] == "plate_ready"
    assert next(gen_to)["event"] == "status"
    with pytest.raises(RuntimeError, match="timed out"):
        next(gen_to)


@pytest.mark.parametrize("model_verdict", ["PASS", "WARN"])
def test_stream_judge_downgrades_pass_and_warn_to_fail_when_deterministic_gate_fails(
    tmp_path: Path, model_verdict: str
):
    manifest, art = _build_test_shim(tmp_path)
    failed_art = art.model_copy(
        update={
            "gate_report": art.gate_report.model_copy(
                update={"passed": False, "failure_reasons": ["simulated_wall_violation"]}
            )
        }
    )
    payload_json = _sample_vlm_output(model_verdict).model_dump_json()
    replay_events = [
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=payload_json),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id=f"ix_downgrade_{model_verdict}", status="completed"),
        ),
    ]

    events = list(stream_judge_artifact(manifest, failed_art, replay_events=replay_events))
    completed = events[-1]
    assert completed["event"] == "completed"
    critique = completed["result"]["critique"]
    assert critique["advisory_only"] is True
    assert critique["verdict"] == "FAIL"
    assert any(f"Downgraded from {model_verdict}" in f for f in critique["flags"])


def test_live_sdk_streaming_and_sync_populate_interaction_id_and_lowercase_thinking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    manifest, art = _build_test_shim(tmp_path)
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key-not-aiza")

    payload_json = _sample_vlm_output("PASS").model_dump_json()
    captured_calls: list[dict] = []

    class FakeInteractions:
        def create(self, **kwargs):
            captured_calls.append(kwargs)
            if kwargs.get("stream"):
                return iter([
                    SimpleNamespace(
                        event_type="step.delta",
                        delta=SimpleNamespace(type="text", text=payload_json),
                    ),
                    SimpleNamespace(
                        event_type="interaction.completed",
                        interaction=SimpleNamespace(id="ix_live_stream_99", status="completed"),
                    ),
                ])
            return SimpleNamespace(
                id="ix_live_sync_77",
                status="completed",
                output_text=payload_json,
            )

    class FakeClient:
        def __init__(self, api_key: str):
            self.api_key = api_key
            self.interactions = FakeInteractions()

    fake_genai = ModuleType("google.genai")
    fake_genai.Client = FakeClient  # type: ignore[attr-defined]
    fake_google = ModuleType("google")
    fake_google.genai = fake_genai  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    # 1. Streaming call
    stream_evs = list(
        stream_judge_artifact(
            manifest,
            art,
            model="gemini-4-neon",
            thinking_level="HIGH",
        )
    )
    assert stream_evs[-1]["event"] == "completed"
    assert stream_evs[-1]["interaction_id"] == "ix_live_stream_99"
    assert stream_evs[-1]["result"]["interaction_id"] == "ix_live_stream_99"
    assert stream_evs[-1]["offline_used"] is False

    stream_call = captured_calls[0]
    assert stream_call["stream"] is True
    assert stream_call["store"] is True
    assert stream_call["model"] == "gemini-4-neon"
    assert stream_call["system_instruction"] == VIRTUAL_JUDGE_SYSTEM_INSTRUCTION
    assert stream_call["generation_config"] == {"thinking_level": "high"}
    assert stream_call["response_format"]["type"] == "text"
    assert stream_call["response_format"]["mime_type"] == "application/json"
    assert stream_call["response_format"]["schema"] == VirtualJudgeOutput.model_json_schema()

    # 2. Synchronous judge_artifact call populates interaction_id too
    sync_res = judge_artifact(manifest, art, model="gemini-4-neon", thinking_level="LOW")
    assert sync_res.interaction_id == "ix_live_sync_77"
    assert sync_res.critique.verdict == "PASS"
    assert sync_res.critique.advisory_only is True
    assert captured_calls[1]["generation_config"] == {"thinking_level": "low"}


def test_stream_judge_premature_eof_without_interaction_completed_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Premature EOF after valid JSON text delta (no interaction.completed) must raise and never yield completed."""
    manifest, art = _build_test_shim(tmp_path)
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)

    payload_json = _sample_vlm_output("PASS").model_dump_json()
    truncated_stream = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="ix_eof_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(type="text", text=payload_json),
        ),
        # Stream ends here with NO interaction.completed event!
    ]

    yielded: list[dict] = []
    with pytest.raises(RuntimeError, match="premature EOF"):
        for ev in stream_judge_artifact(manifest, art, replay_events=truncated_stream):
            yielded.append(ev)

    event_names = [e["event"] for e in yielded]
    assert event_names == ["plate_ready", "status", "text_delta"]
    assert "completed" not in event_names

    # Empty stream (immediate EOF) must also raise and never emit completed
    yielded_empty: list[dict] = []
    with pytest.raises(RuntimeError, match="interaction\\.completed"):
        for ev in stream_judge_artifact(manifest, art, replay_events=[]):
            yielded_empty.append(ev)
    assert [e["event"] for e in yielded_empty] == ["plate_ready", "status"]
    assert "completed" not in [e["event"] for e in yielded_empty]
