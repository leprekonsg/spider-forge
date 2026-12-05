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


def test_photo_upload_validation_enforces_mime_magic_and_size():
    import pytest
    from spider_forge.intake import MAX_PHOTO_UPLOAD_BYTES, PhotoUploadError, validate_photo_bytes

    valid_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    valid_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    valid_webp = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 16

    assert validate_photo_bytes(valid_png, "image/png") == "image/png"
    assert validate_photo_bytes(valid_jpg, "image/jpeg; charset=binary") == "image/jpeg"
    assert validate_photo_bytes(valid_webp, "image/webp") == "image/webp"

    with pytest.raises(PhotoUploadError) as exc_mime:
        validate_photo_bytes(b"<html>bad</html>", "text/html")
    assert exc_mime.value.status_code == 415

    with pytest.raises(PhotoUploadError) as exc_spoof:
        validate_photo_bytes(b"<script>alert(1)</script>", "image/png")
    assert exc_spoof.value.status_code == 415

    with pytest.raises(PhotoUploadError) as exc_empty:
        validate_photo_bytes(b"", "image/jpeg")
    assert exc_empty.value.status_code == 400

    with pytest.raises(PhotoUploadError) as exc_big:
        validate_photo_bytes(b"\xff\xd8\xff" + b"\x00" * MAX_PHOTO_UPLOAD_BYTES, "image/jpeg")
    assert exc_big.value.status_code == 413
