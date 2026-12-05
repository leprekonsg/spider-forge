"""Repository safety invariants (mirrors Compatibility Passport safety checks)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_tree_check():
    spec = importlib.util.spec_from_file_location(
        "tree_check", REPO_ROOT / "scripts" / "tree_check.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tree_check_rejects_secrets_and_unsafe_patterns():
    tc = _load_tree_check()
    fake_key = "AIza" + "0" * 35
    assert list(tc.check("foo.py", f"KEY = '{fake_key}'"))
    assert list(tc.check(".env", "GEMINI_API_KEY=test"))
    assert list(tc.check("requirements.txt", "pydantic==2.12.5\n"))
    assert list(tc.check("Dockerfile", "FROM python:3.12-slim\n"))
    assert list(tc.check("static/app.js", "el.innerHTML = userText;\n"))


def test_tree_check_allows_safe_content():
    tc = _load_tree_check()
    assert list(tc.check("static/app.js", "el.textContent = userText;\n")) == []
    assert list(tc.check("requirements.txt", "pydantic==2.12.5 --hash=sha256:abc123\n")) == []
