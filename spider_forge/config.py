"""Configuration, environment overrides, and frozen contract loader.

Mirrors Compatibility Passport (`spec-pass`) env conventions:
  - GEMINI_API_KEY: sole source of the Gemini API key
  - MODEL_EXTRACT: optional photo-intake model override (defaults to `gemini-4-hydrogen`)
  - THINKING_EXTRACT: optional intake thinking level (`low|medium|high|xhigh`, default `low`)
  - MODEL_DECIDE: optional Decisions API visual pre-gate model override (defaults to `gemini-decision-1`)
  - MODEL_JUDGE: optional Virtual Judge model override (defaults to `gemini-4-neon`)
  - THINKING_JUDGE: optional Virtual Judge thinking level (default `medium`)
  - OFFLINE_REPLAY=1: force offline replay with zero network calls
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

from spider_forge.schemas import PrinterProfile

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRACT_PATH = REPO_ROOT / "contract.json"
THINKING_LEVELS = ("low", "medium", "high", "xhigh")
DEFAULT_EXTRACT_MODEL = "gemini-4-hydrogen"
DEFAULT_THINKING_LEVEL = "low"
DEFAULT_DECIDE_MODEL = "gemini-decision-1"
DEFAULT_JUDGE_MODEL = "gemini-4-neon"
DEFAULT_JUDGE_THINKING_LEVEL = "medium"


@lru_cache(maxsize=1)
def load_contract(path: Path | None = None) -> dict:
    target = path or CONTRACT_PATH
    return json.loads(target.read_text(encoding="utf-8"))


def default_printer_profile(policy: dict | None = None) -> PrinterProfile:
    contract = policy if policy is not None else load_contract()
    return PrinterProfile.model_validate(contract["default_printer_profile"])


def load_local_env(path: Path | None = None) -> int:
    """Load unset KEY=VALUE pairs from a local gitignored `.env` file without dependencies.

    Existing process environment variables always take precedence. Values are
    never logged or returned. Returns the number of keys populated.
    """
    env_path = path if path is not None else (REPO_ROOT / ".env")
    if not env_path.is_file():
        return 0
    loaded = 0
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        os.environ[key] = val
        loaded += 1
    return loaded


def maybe_load_local_env() -> int:
    """Load local `.env` for interactive CLI/server runs, skipping under pytest."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return 0
    return load_local_env()


def gemini_api_key() -> str | None:
    key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    return key or None


def extract_model() -> str:
    override = (os.environ.get("MODEL_EXTRACT") or "").strip()
    if override:
        return override
    models = load_contract().get("models") or {}
    worker = models.get("worker_extractor") or {}
    if isinstance(worker.get("model"), str) and worker["model"].strip():
        return worker["model"].strip()
    return DEFAULT_EXTRACT_MODEL


def thinking_extract() -> str:
    override = (os.environ.get("THINKING_EXTRACT") or "").strip().lower()
    if override in THINKING_LEVELS:
        return override
    models = load_contract().get("models") or {}
    worker = models.get("worker_extractor") or {}
    level = str(worker.get("thinking_level") or "").strip().lower()
    if level in THINKING_LEVELS:
        return level
    return DEFAULT_THINKING_LEVEL


def decide_model() -> str:
    override = (os.environ.get("MODEL_DECIDE") or "").strip()
    if override:
        return override
    models = load_contract().get("models") or {}
    gate = models.get("visual_gate") or {}
    if isinstance(gate.get("model"), str) and gate["model"].strip():
        return gate["model"].strip()
    return DEFAULT_DECIDE_MODEL


def judge_model() -> str:
    override = (os.environ.get("MODEL_JUDGE") or "").strip()
    if override:
        return override
    models = load_contract().get("models") or {}
    judge = models.get("virtual_judge") or {}
    if isinstance(judge.get("model"), str) and judge["model"].strip():
        return judge["model"].strip()
    return DEFAULT_JUDGE_MODEL


def thinking_judge() -> str:
    override = (os.environ.get("THINKING_JUDGE") or "").strip().lower()
    if override in THINKING_LEVELS:
        return override
    models = load_contract().get("models") or {}
    judge = models.get("virtual_judge") or {}
    level = str(judge.get("thinking_level") or "").strip().lower()
    if level in THINKING_LEVELS:
        return level
    return DEFAULT_JUDGE_THINKING_LEVEL


def offline_replay() -> bool:
    return os.environ.get("OFFLINE_REPLAY") == "1"
