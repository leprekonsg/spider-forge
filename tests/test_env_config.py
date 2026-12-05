"""Tests for spec-pass-compatible env & API key configuration in spider-forge."""

from __future__ import annotations

from fastapi.testclient import TestClient

from spider_forge.config import (
    extract_model,
    gemini_api_key,
    judge_model,
    load_local_env,
    offline_replay,
    thinking_extract,
    thinking_judge,
)
from spider_forge.intake import _redact_secrets
from spider_forge.web import create_app


def test_load_local_env_populates_unset_keys_and_respects_existing(tmp_path, monkeypatch):
    env_file = tmp_path / "local_env_fixture"
    env_file.write_text(
        "# comment line\n"
        "export MODEL_EXTRACT='gemini-4-custom'\n"
        'THINKING_EXTRACT="medium"\n'
        "OFFLINE_REPLAY=1 # inline comment\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MODEL_EXTRACT", "")
    monkeypatch.delenv("MODEL_EXTRACT")
    monkeypatch.setenv("THINKING_EXTRACT", "high")
    monkeypatch.setenv("OFFLINE_REPLAY", "")
    monkeypatch.delenv("OFFLINE_REPLAY")

    loaded = load_local_env(env_file)
    assert loaded == 2
    assert extract_model() == "gemini-4-custom"
    # Existing process env always takes precedence over file value
    assert thinking_extract() == "high"
    assert offline_replay() is True


def test_env_defaults_and_secret_redaction(monkeypatch):
    monkeypatch.delenv("MODEL_EXTRACT", raising=False)
    monkeypatch.delenv("THINKING_EXTRACT", raising=False)
    monkeypatch.delenv("MODEL_JUDGE", raising=False)
    monkeypatch.delenv("THINKING_JUDGE", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)

    assert extract_model() == "gemini-4-hydrogen"
    assert thinking_extract() == "low"
    assert judge_model() == "gemini-4-neon"
    assert thinking_judge() == "medium"
    assert gemini_api_key() is None
    assert offline_replay() is False

    # Invalid THINKING_EXTRACT / THINKING_JUDGE fall back to defaults
    monkeypatch.setenv("THINKING_EXTRACT", "invalid_level")
    monkeypatch.setenv("THINKING_JUDGE", "invalid_level")
    assert thinking_extract() == "low"
    assert thinking_judge() == "medium"

    fake_token = "AIza" + "AbCdEfGhIjKlMnOpQrStUvWx"
    redacted = _redact_secrets(f"Upstream rejected key {fake_token} on request")
    assert fake_token not in redacted
    assert "[redacted]" in redacted


def test_api_health_reports_boolean_intake_readiness_without_leaking_key(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OFFLINE_REPLAY", raising=False)
    monkeypatch.delenv("MODEL_EXTRACT", raising=False)
    monkeypatch.delenv("THINKING_EXTRACT", raising=False)
    monkeypatch.delenv("MODEL_JUDGE", raising=False)
    monkeypatch.delenv("THINKING_JUDGE", raising=False)
    client = TestClient(create_app(data_dir=tmp_path))

    r1 = client.get("/api/health")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["live_intake_configured"] is False
    assert body1["extract_model"] == "gemini-4-hydrogen"
    assert body1["judge_model"] == "gemini-4-neon"
    assert body1["judge_thinking_level"] == "medium"

    sentinel = "test-placeholder-token-value"
    monkeypatch.setenv("GEMINI_API_KEY", sentinel)
    r2 = client.get("/api/health")
    assert r2.status_code == 200
    assert r2.json()["live_intake_configured"] is True
    assert sentinel not in r2.text

    monkeypatch.setenv("OFFLINE_REPLAY", "1")
    r3 = client.get("/api/health")
    assert r3.status_code == 200
    assert r3.json()["live_intake_configured"] is False
    assert r3.json()["offline_replay"] is True
