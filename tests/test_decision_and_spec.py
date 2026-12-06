"""Offline unit tests for Gemini Decisions visual pre-gate and grounded spec lookup."""

from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace

import pytest

from spider_forge import config as sf_config
from spider_forge.config import DEFAULT_DECIDE_MODEL, decide_model
from spider_forge.db import connect
from spider_forge.decision_gate import (
    PRE_GATE_QUESTIONS,
    PhotoPreGateResult,
    run_photo_pre_gate,
)
from spider_forge.intake import PhotoUploadError, REQUEST_TIMEOUT_S
from spider_forge.spec_lookup import (
    SpecLookupResult,
    VerifiedSpecDimension,
    gate_spec_candidates,
    lookup_manufacturer_specs,
    record_manufacturer_specs,
)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _install_fake_genai(monkeypatch, client_factory):
    """Install a lightweight fake `google.genai` module in `sys.modules` for offline tests."""
    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = client_factory

    existing_google = sys.modules.get("google")
    if existing_google is None:
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai
        monkeypatch.setitem(sys.modules, "google", fake_google)
    else:
        monkeypatch.setattr(existing_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)


# ------------------------------------------------------------------ config.decide_model


def test_decide_model_env_contract_and_default_precedence(monkeypatch):
    monkeypatch.delenv("MODEL_DECIDE", raising=False)
    monkeypatch.setattr(sf_config, "load_contract", lambda path=None: {})
    assert DEFAULT_DECIDE_MODEL == "gemini-decision-1"
    assert decide_model() == "gemini-decision-1"

    monkeypatch.setattr(
        sf_config,
        "load_contract",
        lambda path=None: {"models": {"visual_gate": {"model": "gemini-decision-contract"}}},
    )
    assert decide_model() == "gemini-decision-contract"

    monkeypatch.setenv("MODEL_DECIDE", "gemini-decision-override")
    assert decide_model() == "gemini-decision-override"


# ------------------------------------------------------------------ decision_gate


def test_pre_gate_validates_photo_bytes_even_on_replay():
    with pytest.raises(PhotoUploadError) as exc_info:
        run_photo_pre_gate(
            b"not a real png",
            "image/png",
            replay_result={
                "has_scale_p": 0.9,
                "image_unusable_p": 0.05,
                "safety_excluded_p": 0.02,
                "candidate_template": "cradle_shim",
                "template_confidence": 0.95,
            },
        )
    assert exc_info.value.status_code == 415


def test_pre_gate_replay_dict_and_model_and_offline_guard(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OFFLINE_REPLAY", "1")

    with pytest.raises(RuntimeError, match="OFFLINE_REPLAY=1"):
        run_photo_pre_gate(VALID_PNG, "image/png")

    # Minimal replay dict auto-computes threshold flags and warnings
    res_dict = run_photo_pre_gate(
        VALID_PNG,
        "image/png",
        replay_result={
            "has_scale_p": 0.92,
            "image_unusable_p": 0.05,
            "safety_excluded_p": 0.03,
            "candidate_template": "d_shaft_knob",
            "template_confidence": 0.89,
        },
    )
    assert isinstance(res_dict, PhotoPreGateResult)
    assert res_dict.candidate_template == "d_shaft_knob"
    assert res_dict.should_block_out_of_scope is False
    assert res_dict.warnings == []
    assert res_dict.model == "gemini-decision-1"

    # Passing an already-constructed PhotoPreGateResult returns a validated copy
    res_obj = run_photo_pre_gate(VALID_PNG, "image/png", replay_result=res_dict)
    assert res_obj == res_dict


def test_pre_gate_threshold_boundaries():
    # Exact safety block boundary (0.75 blocks, 0.74 allows)
    blocked = run_photo_pre_gate(
        VALID_PNG,
        "image/png",
        replay_result={
            "has_scale_p": 0.80,
            "image_unusable_p": 0.10,
            "safety_excluded_p": 0.75,
            "candidate_template": "other",
            "template_confidence": 0.91,
        },
    )
    assert blocked.should_block_out_of_scope is True
    assert blocked.warnings == []

    allowed = run_photo_pre_gate(
        VALID_PNG,
        "image/png",
        replay_result={
            "has_scale_p": 0.25,
            "image_unusable_p": 0.59,
            "safety_excluded_p": 0.74,
            "candidate_template": "cradle_shim",
            "template_confidence": 0.80,
        },
    )
    assert allowed.should_block_out_of_scope is False
    assert allowed.warnings == []

    # Both warnings triggered at image_unusable_p >= 0.6 and has_scale_p < 0.25
    warned = run_photo_pre_gate(
        VALID_PNG,
        "image/png",
        replay_result={
            "has_scale_p": 0.24,
            "image_unusable_p": 0.60,
            "safety_excluded_p": 0.10,
            "candidate_template": "cradle_shim",
            "template_confidence": 0.65,
        },
    )
    assert warned.should_block_out_of_scope is False
    assert len(warned.warnings) == 2
    assert any("blurry" in w.lower() or "occluded" in w.lower() for w in warned.warnings)
    assert any("scale" in w.lower() or "ruler" in w.lower() for w in warned.warnings)


def test_pre_gate_questions_structure_and_no_none_of_the_above():
    assert set(PRE_GATE_QUESTIONS.keys()) == {
        "has_scale_reference",
        "image_unusable",
        "is_safety_excluded",
        "candidate_template",
    }
    assert PRE_GATE_QUESTIONS["has_scale_reference"]["type"] == "noul"
    assert PRE_GATE_QUESTIONS["image_unusable"]["type"] == "noul"
    assert PRE_GATE_QUESTIONS["is_safety_excluded"]["type"] == "noul"
    safety_criteria = PRE_GATE_QUESTIONS["is_safety_excluded"]["criteria"]
    assert "true_description" in safety_criteria and "false_description" in safety_criteria
    true_desc = safety_criteria["true_description"].lower()
    for required_term in (
        "gear",
        "load-bearing",
        "structural",
        "food-contact",
        "pressure",
        "ergonomic",
        "medical",
    ):
        assert required_term in true_desc

    choice_q = PRE_GATE_QUESTIONS["candidate_template"]
    assert choice_q["type"] == "choice"
    assert set(choice_q["criteria"].keys()) == {"cradle_shim", "d_shaft_knob", "other"}
    assert "none_of_the_above" not in choice_q["criteria"]


def test_pre_gate_live_v1beta_mock_and_secret_redaction(monkeypatch):
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.delenv("MODEL_DECIDE", raising=False)
    fake_api_key = "AIza" + "MockPreGateSecretKey987654321"
    monkeypatch.setenv("GEMINI_API_KEY", fake_api_key)

    captured: dict = {}

    class _FakeDecisions:
        def create(self, **kwargs):
            captured["create_kwargs"] = kwargs
            return SimpleNamespace(
                answers={
                    "has_scale_reference": SimpleNamespace(noul=0.12, confidence=0.88),
                    "image_unusable": SimpleNamespace(noul=0.72, confidence=0.72),
                    "is_safety_excluded": SimpleNamespace(noul=0.88, confidence=0.88),
                    "candidate_template": SimpleNamespace(choice="other", confidence=0.93),
                }
            )

    class _FakeClient:
        def __init__(self, *, api_key=None, http_options=None):
            captured["api_key"] = api_key
            captured["http_options"] = http_options
            self.decisions = _FakeDecisions()

    _install_fake_genai(monkeypatch, _FakeClient)

    result = run_photo_pre_gate(
        VALID_PNG,
        "image/png",
        description="Bike frame structural bracket",
    )
    assert captured["api_key"] == fake_api_key
    assert captured["http_options"] == {"api_version": "v1beta"}
    assert captured["create_kwargs"]["model"] == "gemini-decision-1"
    assert captured["create_kwargs"]["timeout"] == REQUEST_TIMEOUT_S
    assert len(captured["create_kwargs"]["questions"]) == 4
    assert "Bike frame structural bracket" in captured["create_kwargs"]["input"][0]["text"]
    assert captured["create_kwargs"]["input"][1]["mime_type"] == "image/png"

    assert result.has_scale_p == pytest.approx(0.12)
    assert result.image_unusable_p == pytest.approx(0.72)
    assert result.safety_excluded_p == pytest.approx(0.88)
    assert result.candidate_template == "other"
    assert result.template_confidence == pytest.approx(0.93)
    assert result.should_block_out_of_scope is True
    assert len(result.warnings) == 2

    # Upstream exception leaking an AIza... token must be redacted
    class _FailingDecisions:
        def create(self, **kwargs):
            raise RuntimeError(f"upstream rejected key={fake_api_key} on v1beta")

    class _FailingClient:
        def __init__(self, *, api_key=None, http_options=None):
            self.decisions = _FailingDecisions()

    _install_fake_genai(monkeypatch, _FailingClient)
    with pytest.raises(RuntimeError) as err_info:
        run_photo_pre_gate(VALID_PNG, "image/png")
    assert fake_api_key not in str(err_info.value)
    assert "[redacted]" in str(err_info.value)


# ------------------------------------------------------------------ spec_lookup


def test_gate_spec_candidates_strict_quote_url_and_bounds():
    candidates = [
        # Valid mm spec
        {
            "key": "device_thickness_mm",
            "value_as_written": 8.25,
            "unit_as_written": "mm",
            "uncertainty_mm": 0.15,
            "verbatim_quote": "Depth: 0.32 inch (8.25 mm)",
            "source_url": "https://support.apple.com/en-us/121031",
            "source_title": "iPhone 16 Pro - Technical Specifications",
        },
        # Valid inch spec (deterministic conversion 0.25 in -> 6.35 mm)
        {
            "key": "shaft_diameter_mm",
            "value_as_written": 0.25,
            "unit_as_written": "in",
            "verbatim_quote": "Nominal shaft diameter: 0.25 in D-shaft",
            "source_url": "https://example.com/datasheet/knob-shaft",
            "source_title": "Potentiometer Datasheet",
        },
        # Valid integer quote matching float 6.0 without space before unit
        {
            "key": "shaft_length_mm",
            "value_as_written": 6.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Exposed length 6mm standard",
            "source_url": "http://specs.example.org/part-6mm",
        },
        # REJECT: value_as_written not in verbatim_quote (hallucinated conversion)
        {
            "key": "slot_width_mm",
            "value_as_written": 76.2,
            "unit_as_written": "mm",
            "verbatim_quote": "Slot width: 3.0 inches",
            "source_url": "https://example.com/cradle",
        },
        # REJECT: substring trap (6 must NOT match inside 16 or 6.5)
        {
            "key": "shaft_flat_thickness_mm",
            "value_as_written": 6.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Outer cap 16 mm, wall 6.5 mm",
            "source_url": "https://example.com/trap",
        },
        # REJECT: missing http/https URL
        {
            "key": "knob_outer_diameter_mm",
            "value_as_written": 22.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Outer diameter: 22 mm",
            "source_url": "ftp://example.com/knob.pdf",
        },
        # REJECT: empty URL
        {
            "key": "knob_height_mm",
            "value_as_written": 18.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Height: 18 mm",
            "source_url": "",
        },
        # REJECT: out of bounds (> 2000 mm)
        {
            "key": "insertion_depth_mm",
            "value_as_written": 250.0,
            "unit_as_written": "cm",
            "verbatim_quote": "Length: 250 cm",
            "source_url": "https://example.com/huge",
        },
        # REJECT: empty key
        {
            "key": "   ",
            "value_as_written": 10.0,
            "unit_as_written": "mm",
            "verbatim_quote": "10 mm",
            "source_url": "https://example.com/noname",
        },
        # REJECT: conflicting specs for same key (> 0.5 mm spread)
        {
            "key": "usable_opening_mm",
            "value_as_written": 18.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Opening: 18 mm",
            "source_url": "https://example.com/a",
        },
        {
            "key": "usable_opening_mm",
            "value_as_written": 21.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Opening: 21 mm",
            "source_url": "https://example.com/b",
        },
    ]

    accepted, rejected = gate_spec_candidates(candidates)
    by_key = {spec.key: spec for spec in accepted}
    assert set(by_key.keys()) == {
        "device_thickness_mm",
        "shaft_diameter_mm",
        "shaft_length_mm",
    }
    assert by_key["device_thickness_mm"].value_mm == pytest.approx(8.25)
    assert by_key["device_thickness_mm"].uncertainty_mm == pytest.approx(0.15)
    assert by_key["shaft_diameter_mm"].value_mm == pytest.approx(6.35)
    assert by_key["shaft_diameter_mm"].value_as_written == pytest.approx(0.25)
    assert by_key["shaft_diameter_mm"].unit_as_written == "in"
    assert by_key["shaft_diameter_mm"].uncertainty_mm == pytest.approx(0.3)
    assert by_key["shaft_length_mm"].value_mm == pytest.approx(6.0)

    rejected_reasons = {(r["key"], r["reason"]) for r in rejected}
    assert ("slot_width_mm", "value_not_in_verbatim_quote") in rejected_reasons
    assert ("shaft_flat_thickness_mm", "value_not_in_verbatim_quote") in rejected_reasons
    assert ("knob_outer_diameter_mm", "invalid_source_url") in rejected_reasons
    assert ("knob_height_mm", "invalid_source_url") in rejected_reasons
    assert ("insertion_depth_mm", "out_of_bounds_mm") in rejected_reasons
    assert ("", "empty_key") in rejected_reasons
    assert ("usable_opening_mm", "conflicting_specs") in rejected_reasons


def test_lookup_manufacturer_specs_replay_and_offline_guard(monkeypatch):
    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with pytest.raises(ValueError, match="non-empty"):
        lookup_manufacturer_specs("   ")

    with pytest.raises(RuntimeError, match="OFFLINE_REPLAY=1"):
        lookup_manufacturer_specs("iPhone 16 Pro")

    res = lookup_manufacturer_specs(
        "iPhone 16 Pro",
        part_type="cradle_shim",
        replay_payload={
            "interaction_id": "int_replay_001",
            "dimensions": [
                {
                    "key": "device_thickness_mm",
                    "value_as_written": 8.25,
                    "unit_as_written": "mm",
                    "verbatim_quote": "Depth: 8.25 mm (0.32 inch)",
                    "source_url": "https://support.apple.com/en-us/121031",
                    "source_title": "Apple Tech Specs",
                },
                {
                    "key": "slot_width_mm",
                    "value_as_written": 72.0,
                    "unit_as_written": "mm",
                    "verbatim_quote": "Unquoted guess with no number",
                    "source_url": "https://example.com/guess",
                },
            ],
            "retrieved_sources": [
                {
                    "url": "https://support.apple.com/en-us/121031",
                    "text": "Depth: 8.25 mm (0.32 inch)",
                }
            ],
            "notes": "Official specs retrieved.",
        },
    )
    assert isinstance(res, SpecLookupResult)
    assert res.interaction_id == "int_replay_001"
    assert res.model == "gemini-4-hydrogen"
    assert len(res.accepted_specs) == 1
    assert res.accepted_specs[0].key == "device_thickness_mm"
    assert len(res.rejected_specs) == 1
    assert res.rejected_specs[0]["reason"] == "value_not_in_verbatim_quote"


def test_lookup_manufacturer_specs_live_interactions_mock_and_redaction(monkeypatch):
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.delenv("MODEL_EXTRACT", raising=False)
    monkeypatch.delenv("THINKING_EXTRACT", raising=False)
    fake_api_key = "AIza" + "MockSpecLookupSecretKey123456"
    monkeypatch.setenv("GEMINI_API_KEY", fake_api_key)

    captured: dict = {}

    class _FakeInteractions:
        def create(self, **kwargs):
            captured["create_kwargs"] = kwargs
            payload = {
                "dimensions": [
                    {
                        "key": "shaft_diameter_mm",
                        "value_as_written": 6.0,
                        "unit_as_written": "mm",
                        "verbatim_quote": "6.0 mm D-shaft spindle",
                        "source_url": "https://manufacturer.example.com/stove-knob",
                        "source_title": "Stove Knob Spec Sheet",
                    },
                    {
                        "key": "knob_height_mm",
                        "value_as_written": 25.0,
                        "unit_as_written": "mm",
                        "verbatim_quote": "Height not stated on page",
                        "source_url": "https://manufacturer.example.com/stove-knob",
                    },
                ],
                "notes": "Grounded via manufacturer datasheet.",
            }
            return SimpleNamespace(
                id="int_live_42",
                status="completed",
                output_text=json.dumps(payload),
                steps=[
                    SimpleNamespace(
                        type="url_context_result",
                        result=[
                            SimpleNamespace(
                                url="https://manufacturer.example.com/stove-knob",
                                status="success",
                                text="Specs: 6.0 mm D-shaft spindle.",
                            )
                        ],
                    )
                ],
            )

    class _FakeClient:
        def __init__(self, *, api_key=None):
            captured["api_key"] = api_key
            self.interactions = _FakeInteractions()

    _install_fake_genai(monkeypatch, _FakeClient)

    res = lookup_manufacturer_specs("Bosch 300 Series Burner Knob", part_type="d_shaft_knob")
    assert captured["api_key"] == fake_api_key
    kwargs = captured["create_kwargs"]
    assert kwargs["model"] == "gemini-4-hydrogen"
    assert kwargs["store"] is True
    assert kwargs["generation_config"] == {"thinking_level": "low"}
    assert kwargs["tools"] == [{"type": "google_search"}, {"type": "url_context"}]
    assert kwargs["response_format"]["mime_type"] == "application/json"
    assert kwargs["timeout"] == REQUEST_TIMEOUT_S

    assert res.interaction_id == "int_live_42"
    assert len(res.accepted_specs) == 1
    assert res.accepted_specs[0].value_mm == pytest.approx(6.0)
    assert len(res.rejected_specs) == 1

    # Secret redaction on failure
    class _FailingInteractions:
        def create(self, **kwargs):
            raise RuntimeError(f"auth error for key={fake_api_key}")

    class _FailingClient:
        def __init__(self, *, api_key=None):
            self.interactions = _FailingInteractions()

    _install_fake_genai(monkeypatch, _FailingClient)
    with pytest.raises(RuntimeError) as err_info:
        lookup_manufacturer_specs("Bosch 300 Series Burner Knob")
    assert fake_api_key not in str(err_info.value)
    assert "[redacted]" in str(err_info.value)


def test_record_manufacturer_specs_sqlite_provenance():
    conn = connect(":memory:")
    lookup = SpecLookupResult(
        hardware_query="Bourns PEC11R Rotary Encoder",
        interaction_id="int_spec_77",
        model="gemini-4-hydrogen",
        accepted_specs=[
            VerifiedSpecDimension(
                key="shaft_diameter_mm",
                value_mm=6.0,
                value_as_written=6.0,
                unit_as_written="mm",
                uncertainty_mm=0.1,
                verbatim_quote="Shaft Diameter: 6.0 mm flatted",
                source_url="https://www.bourns.com/docs/Product-Datasheets/PEC11R.pdf",
                source_title="PEC11R Datasheet",
            ),
            VerifiedSpecDimension(
                key="shaft_flat_thickness_mm",
                value_mm=4.5,
                value_as_written=4.5,
                unit_as_written="mm",
                uncertainty_mm=0.1,
                verbatim_quote="Flat thickness 4.5 mm",
                source_url="https://www.bourns.com/docs/Product-Datasheets/PEC11R.pdf",
                source_title="PEC11R Datasheet",
            ),
        ],
        rejected_specs=[
            {
                "key": "knob_height_mm",
                "value_as_written": 20.0,
                "reason": "value_not_in_verbatim_quote",
            }
        ],
    )

    eids = record_manufacturer_specs(conn, lookup, template_hint="d_shaft_knob")
    assert set(eids.keys()) == {"shaft_diameter_mm", "shaft_flat_thickness_mm"}

    rows = conn.execute("SELECT * FROM evidence ORDER BY seq ASC").fetchall()
    assert len(rows) == 2
    assert rows[0]["id"] == eids["shaft_diameter_mm"]
    assert rows[0]["predicate"] == "shaft_diameter_mm"
    assert rows[0]["source"] == "MANUFACTURER_SPEC"
    assert rows[0]["status"] == "VALID"
    assert rows[0]["unit"] == "mm"
    assert json.loads(rows[0]["value_json"]) == pytest.approx(6.0)
    assert rows[0]["stated_uncertainty_mm"] == pytest.approx(0.1)
    assert rows[0]["source_phrase"] == "Shaft Diameter: 6.0 mm flatted"
    assert rows[0]["read_label"] == "spec_lookup"
    assert rows[0]["seq"] == 1
    assert rows[1]["seq"] == 2

    deps = json.loads(rows[0]["dependencies_json"])
    assert deps["hardware_query"] == "Bourns PEC11R Rotary Encoder"
    assert deps["template_hint"] == "d_shaft_knob"
    assert deps["verbatim_quote"] == "Shaft Diameter: 6.0 mm flatted"
    assert deps["source_url"] == "https://www.bourns.com/docs/Product-Datasheets/PEC11R.pdf"
    assert deps["source_title"] == "PEC11R Datasheet"
    assert deps["value_as_written"] == pytest.approx(6.0)
    assert deps["unit_as_written"] == "mm"
    assert deps["interaction_id"] == "int_spec_77"
    assert deps["model"] == "gemini-4-hydrogen"

    # Empty accepted_specs inserts nothing
    empty_lookup = SpecLookupResult(
        hardware_query="Unknown Part",
        model="gemini-4-hydrogen",
        accepted_specs=[],
    )
    assert record_manufacturer_specs(conn, empty_lookup) == {}
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 2


def test_gate_spec_candidates_rejects_unit_mismatch_and_missing_unit_in_quote():
    candidates = [
        # REJECT: quote says inches while unit_as_written claims mm
        {
            "key": "device_thickness_mm",
            "value_as_written": 2.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Device thickness: 2 inches",
            "source_url": "https://example.com/unresolvable-spec",
        },
        # REJECT: quote uses inch symbol '"' while unit_as_written claims mm
        {
            "key": "slot_width_mm",
            "value_as_written": 2.0,
            "unit_as_written": "mm",
            "verbatim_quote": 'Slot width: 2"',
            "source_url": "https://example.com/unresolvable-spec",
        },
        # REJECT: quote has no unit next to the number at all
        {
            "key": "insertion_depth_mm",
            "value_as_written": 28.0,
            "unit_as_written": "mm",
            "verbatim_quote": "Insertion depth: 28",
            "source_url": "https://example.com/no-unit",
        },
        # ACCEPT: quote unit ('inches') matches unit_as_written ('in') -> 50.8 mm
        {
            "key": "knob_outer_diameter_mm",
            "value_as_written": 2.0,
            "unit_as_written": "in",
            "verbatim_quote": "Outer diameter: 2 inches",
            "source_url": "https://example.com/knob-in",
        },
    ]

    accepted, rejected = gate_spec_candidates(candidates)
    assert [spec.key for spec in accepted] == ["knob_outer_diameter_mm"]
    assert accepted[0].value_mm == pytest.approx(50.8)

    reasons = {(r["key"], r["reason"]) for r in rejected}
    assert ("device_thickness_mm", "unit_mismatch_in_verbatim_quote") in reasons
    assert ("slot_width_mm", "unit_mismatch_in_verbatim_quote") in reasons
    assert ("insertion_depth_mm", "missing_unit_in_verbatim_quote") in reasons


def test_lookup_and_record_rejects_unverified_url_and_mismatched_retrieved_source(monkeypatch):
    conn = connect(":memory:")
    try:
        # 1. Exact audit repro: "Device thickness: 2 inches" with unit_as_written="mm" and unresolvable URL
        res_bad_unit = lookup_manufacturer_specs(
            "Mystery Phone",
            replay_payload={
                "dimensions": [
                    {
                        "key": "device_thickness_mm",
                        "value_as_written": 2.0,
                        "unit_as_written": "mm",
                        "verbatim_quote": "Device thickness: 2 inches",
                        "source_url": "https://nonexistent.invalid/spec",
                    }
                ]
            },
        )
        assert res_bad_unit.accepted_specs == []
        assert res_bad_unit.rejected_specs[0]["reason"] == "unit_mismatch_in_verbatim_quote"
        assert record_manufacturer_specs(conn, res_bad_unit) == {}

        # 2. Valid unit/quote, but unretrieved/hallucinated URL (no retrieved_sources) -> rejected & NOT persisted
        res_hallucinated = lookup_manufacturer_specs(
            "Mystery Phone",
            replay_payload={
                "dimensions": [
                    {
                        "key": "device_thickness_mm",
                        "value_as_written": 8.25,
                        "unit_as_written": "mm",
                        "verbatim_quote": "Device thickness: 8.25 mm",
                        "source_url": "https://hallucinated.invalid/datasheet",
                    }
                ],
                "retrieved_sources": [
                    {
                        "url": "https://support.apple.com/en-us/121031",
                        "text": "Depth: 8.25 mm",
                    }
                ],
            },
        )
        assert res_hallucinated.accepted_specs == []
        assert res_hallucinated.rejected_specs[0]["reason"] == "unverified_source_url"
        assert record_manufacturer_specs(conn, res_hallucinated) == {}

        # 3. URL was retrieved, but retrieved text does NOT contain the claimed value/quote
        res_not_in_source = lookup_manufacturer_specs(
            "Mystery Phone",
            replay_payload={
                "dimensions": [
                    {
                        "key": "device_thickness_mm",
                        "value_as_written": 9.99,
                        "unit_as_written": "mm",
                        "verbatim_quote": "Device thickness: 9.99 mm",
                        "source_url": "https://support.apple.com/en-us/121031",
                    }
                ],
                "retrieved_sources": [
                    {
                        "url": "https://support.apple.com/en-us/121031",
                        "text": "Depth: 8.25 mm (0.32 inch)",
                    }
                ],
            },
        )
        assert res_not_in_source.accepted_specs == []
        assert res_not_in_source.rejected_specs[0]["reason"] == "quote_not_in_retrieved_source"
        assert record_manufacturer_specs(conn, res_not_in_source) == {}

        # None of the ungrounded/hallucinated specs were written to SQLite evidence
        assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0

        # 4. Normalized URL match (trailing slash + fragment stripped) with matching retrieved text -> accepted
        res_ok = lookup_manufacturer_specs(
            "iPhone 16 Pro",
            replay_payload={
                "dimensions": [
                    {
                        "key": "device_thickness_mm",
                        "value_as_written": 8.25,
                        "unit_as_written": "mm",
                        "verbatim_quote": "Depth: 8.25 mm",
                        "source_url": "https://support.apple.com/en-us/121031/#size",
                    }
                ],
                "retrieved_sources": [
                    {
                        "url": "https://support.apple.com/en-us/121031",
                        "text": "Size and Weight — Depth: 8.25 mm (0.32 inch)",
                    }
                ],
            },
        )
        assert len(res_ok.accepted_specs) == 1
        eids = record_manufacturer_specs(conn, res_ok, template_hint="cradle_shim")
        assert "device_thickness_mm" in eids
        assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1

        # 5. Live interaction with failed url_context_result (status='error') must NOT verify URL,
        #    while google_search_result snippet with matching URL + value verifies cleanly.
        monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
        monkeypatch.setenv("GEMINI_API_KEY", "test-fake-spec-key")

        class _LiveMockInteractions:
            def create(self, **kwargs):
                return SimpleNamespace(
                    id="ix_live_grounding",
                    status="completed",
                    output_text=json.dumps(
                        {
                            "dimensions": [
                                {
                                    "key": "shaft_diameter_mm",
                                    "value_as_written": 6.0,
                                    "unit_as_written": "mm",
                                    "verbatim_quote": "Shaft diameter: 6.0 mm",
                                    "source_url": "https://bourns.example.com/pec11r",
                                },
                                {
                                    "key": "shaft_length_mm",
                                    "value_as_written": 15.0,
                                    "unit_as_written": "mm",
                                    "verbatim_quote": "Shaft length: 15.0 mm",
                                    "source_url": "https://dead-link.example.com/404",
                                },
                            ]
                        }
                    ),
                    steps=[
                        SimpleNamespace(
                            type="google_search_result",
                            result=[
                                {
                                    "url": "https://bourns.example.com/pec11r/",
                                    "snippet": "PEC11R datasheet: Shaft diameter: 6.0 mm flatted.",
                                }
                            ],
                        ),
                        SimpleNamespace(
                            type="url_context_result",
                            result=[
                                SimpleNamespace(
                                    url="https://dead-link.example.com/404",
                                    status="error",
                                )
                            ],
                        ),
                    ],
                )

        class _LiveMockClient:
            def __init__(self, *, api_key=None):
                self.interactions = _LiveMockInteractions()

        _install_fake_genai(monkeypatch, _LiveMockClient)
        res_live = lookup_manufacturer_specs("Bourns PEC11R", part_type="d_shaft_knob")
        assert [s.key for s in res_live.accepted_specs] == ["shaft_diameter_mm"]
        assert len(res_live.rejected_specs) == 1
        assert res_live.rejected_specs[0]["key"] == "shaft_length_mm"
        assert res_live.rejected_specs[0]["reason"] == "unverified_source_url"
    finally:
        conn.close()


def test_spec_gate_compound_datasheet_units_accept_matching_and_reject_mismatched():
    """Tolerance expressions, multi-axis dimensions, and parenthesized headers work fail-closed."""
    accepted, rejected = gate_spec_candidates(
        [
            {
                "key": "shaft_diameter_mm",
                "value_as_written": 6.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Shaft diameter: 6.0 ± 0.1 mm",
                "source_url": "https://bourns.example.com/ptd90",
            },
            {
                "key": "device_thickness_mm",
                "value_as_written": 11.4,
                "unit_as_written": "mm",
                "verbatim_quote": "Dimensions: 11.4 × 78.0 × 150.0 mm",
                "source_url": "https://specs.example.com/phone",
            },
            {
                "key": "insertion_depth_mm",
                "value_as_written": 28.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Insertion depth (mm): 28.0",
                "source_url": "https://specs.example.com/cradle",
            },
            # Compound tolerance with wrong unit -> MUST reject
            {
                "key": "bad_tolerance",
                "value_as_written": 6.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Shaft diameter: 6.0 ± 0.1 inches",
                "source_url": "https://bourns.example.com/ptd90",
            },
            # Multi-axis with wrong unit -> MUST reject
            {
                "key": "bad_multiaxis",
                "value_as_written": 2.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Dimensions: 2.0 x 3.0 inches",
                "source_url": "https://specs.example.com/phone",
            },
            # Inline wrong unit before x mm -> MUST reject (adjacent unit wins)
            {
                "key": "bad_mixed_axis",
                "value_as_written": 2.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Dimensions: 2.0 inches x 78.0 mm",
                "source_url": "https://specs.example.com/phone",
            },
            # Header unit mismatch -> MUST reject
            {
                "key": "bad_header",
                "value_as_written": 2.0,
                "unit_as_written": "mm",
                "verbatim_quote": "Thickness (in): 2.0",
                "source_url": "https://specs.example.com/phone",
            },
        ]
    )
    assert {s.key: s.value_mm for s in accepted} == {
        "shaft_diameter_mm": 6.0,
        "device_thickness_mm": 11.4,
        "insertion_depth_mm": 28.0,
    }
    rej = {r["key"]: r["reason"] for r in rejected}
    assert rej == {
        "bad_tolerance": "unit_mismatch_in_verbatim_quote",
        "bad_multiaxis": "unit_mismatch_in_verbatim_quote",
        "bad_mixed_axis": "unit_mismatch_in_verbatim_quote",
        "bad_header": "unit_mismatch_in_verbatim_quote",
    }
