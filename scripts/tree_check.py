#!/usr/bin/python3 -I
"""Repository safety checks. Run by .git/hooks/pre-commit (staged content) and by
`--tree` (working tree).

Fails on:
  - a Google API key or private key in the content
  - a .env file being committed
  - requirements.txt with a requirement that has no --hash
  - Dockerfile FROM without an @sha256 digest, or pip install without --require-hashes
  - static HTML/JS that writes markup from strings (innerHTML and friends)
"""
import re
import subprocess
import sys
from pathlib import Path

KEY = re.compile(r"AIza[0-9A-Za-z_\-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
HTML_SINKS = re.compile(
    r"\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML|document\.write\s*\(|\beval\s*\(|new\s+Function\s*\("
)
SKIP_DIRS = {".git", ".venv", ".local", "__pycache__", ".pytest_cache", "node_modules", "exports"}
SELF = {"scripts/tree_check.py"}


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def staged_files():
    names = [n for n in git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").split("\0") if n]
    for name in names:
        try:
            data = subprocess.run(["git", "show", f":{name}"], capture_output=True, check=True).stdout
        except subprocess.CalledProcessError:
            continue
        yield name, data.decode("utf-8", errors="replace")


def tree_files():
    root = Path(".")
    ignored = set(git("ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z").split("\0"))
    for path in root.rglob("*"):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        name = path.as_posix()
        if name in ignored or any(name.startswith(i) for i in ignored if i.endswith("/")):
            continue
        if path.stat().st_size > 2_000_000:
            continue
        yield name, path.read_text(errors="replace")


def check(name: str, text: str):
    base = name.rsplit("/", 1)[-1]
    if name not in SELF and KEY.search(text):
        yield "contains an API key or private key"
    if base == ".env" or base.startswith(".env."):
        yield ".env files must not be committed"
    if base == "requirements.txt":
        logical = re.sub(r"\\\n", " ", text)
        for line in logical.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("--"):
                continue
            if "--hash=sha256:" not in line:
                yield f"requirement without a hash: {line.split()[0]}"
            if re.search(r"(https?|git\+|file):", line.split("--hash")[0]):
                yield f"requirement from a URL or VCS: {line.split()[0]}"
    if base == "Dockerfile" or base.startswith("Dockerfile."):
        logical = re.sub(r"\\\n", " ", text)
        stages = set()
        for line in logical.splitlines():
            m = re.match(r"\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
            if m:
                image = m.group(1)
                if image not in stages and image != "scratch" and "@sha256:" not in image:
                    yield f"base image not pinned by digest: {image}"
                if m.group(2):
                    stages.add(m.group(2))
            if re.search(r"\bpip[\d.]*\s+install\b", line) and "--require-hashes" not in line:
                yield "pip install in Dockerfile without --require-hashes"
            if re.search(r"\b(curl|wget)\b[^|]*\|\s*(ba|z)?sh\b", line):
                yield "Dockerfile pipes a download into a shell"
            if re.match(r"\s*(ARG|ENV)\s+\S*(API_KEY|SECRET|TOKEN)\S*\s*=\s*\S", line, re.I):
                yield "Dockerfile sets a secret-like ARG/ENV value"
    if name.startswith("static/") and base.endswith((".html", ".js")):
        for i, line in enumerate(text.splitlines(), 1):
            if HTML_SINKS.search(line):
                yield f"line {i}: builds markup from a string (use textContent / createElement / replaceChildren)"


def main() -> int:
    files = tree_files() if "--tree" in sys.argv else staged_files()
    failures = [(name, msg) for name, text in files for msg in check(name, text)]
    for name, msg in failures:
        print(f"BLOCKED  {name}: {msg}", file=sys.stderr)
    if failures:
        print(f"\n{len(failures)} safety check(s) failed. See CLAUDE.md, section Safety rules.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
