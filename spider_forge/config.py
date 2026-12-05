"""Configuration and frozen contract loader."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from spider_forge.schemas import PrinterProfile

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRACT_PATH = REPO_ROOT / "contract.json"


@lru_cache(maxsize=1)
def load_contract(path: Path | None = None) -> dict:
    target = path or CONTRACT_PATH
    return json.loads(target.read_text(encoding="utf-8"))


def default_printer_profile(policy: dict | None = None) -> PrinterProfile:
    contract = policy if policy is not None else load_contract()
    return PrinterProfile.model_validate(contract["default_printer_profile"])
