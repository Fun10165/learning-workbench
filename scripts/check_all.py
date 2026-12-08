#!/usr/bin/env python3
"""Unified deterministic verification gate for learning-workbench.

Runs:
1. Portability & secret hygiene (zero /Users/... or /home/... paths, zero API keys).
2. License invariant (AGPL-3.0-or-later).
3. macOS launcher executable bit check.
4. Cross-platform Python core tests (pytest).
5. macOS Go context daemon checks (go vet + go test -race).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = ROOT / "core"
LEARN_CTX_DIR = ROOT / "os" / "macos" / "learn-ctx"
MACOS_BIN_DIR = ROOT / "os" / "macos" / "bin"

_ABS_HOME_RE = re.compile(r"(/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)")
_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")
_TEXT_EXTS = {".py", ".go", ".md", ".json", ".toml", ".yml", ".yaml", ".tmpl", ".conf", ".sh", ".zsh", ""}


def _iter_repo_files(root: Path = ROOT) -> list[Path]:
    skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"}
    result: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in skip_dirs for part in rel.parts):
            continue
        if path.suffix.lower() in _TEXT_EXTS:
            result.append(path)
    return result


def check_hygiene(root: Path = ROOT) -> list[str]:
    """Contract: zero hardcoded personal paths or API keys anywhere in tracked text files."""
    failures: list[str] = []
    for path in _iter_repo_files(root):
        rel = path.relative_to(root)
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        m_path = _ABS_HOME_RE.search(text)
        if m_path:
            failures.append(f"{rel}: contains hardcoded personal path {m_path.group(1)!r}.")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "MustCompile" in line or "re.compile" in line:
                continue
            if _SECRET_RE.search(line):
                failures.append(f"{rel}:{lineno}: contains potential API secret token.")
    return failures


def check_license_and_bins(root: Path = ROOT) -> list[str]:
    failures: list[str] = []
    lic = root / "LICENSE"
    if not lic.is_file() or "GNU AFFERO GENERAL PUBLIC LICENSE" not in lic.read_text(encoding="utf-8")[:200]:
        failures.append("LICENSE: expected GNU AFFERO GENERAL PUBLIC LICENSE (AGPL-3.0-or-later).")
    bin_dir = root / "os" / "macos" / "bin"
    if bin_dir.is_dir():
        for script in sorted(bin_dir.iterdir()):
            if script.is_file() and not os.access(script, os.X_OK):
                failures.append(f"{script.relative_to(root)}: launcher script is not executable (+x).")
    return failures


def _run(cmd: list[str], cwd: Path, label: str) -> list[str]:
    env = os.environ.copy()
    env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stdout + "\n" + proc.stderr).strip()
        return [f"{label} failed (exit {proc.returncode}):\n{detail}"]
    print(f"OK  {label}")
    return []


def check_python_core() -> list[str]:
    venv_pytest = CORE_DIR / ".venv" / "bin" / "pytest"
    if venv_pytest.is_file():
        cmd = [str(venv_pytest), "-q"]
    else:
        cmd = ["uv", "run", "pytest", "-q"]
    return _run(cmd, CORE_DIR, "core pytest")


def check_go_learn_ctx() -> list[str]:
    go_bin = shutil.which("go") or (
        "/opt/homebrew/bin/go" if Path("/opt/homebrew/bin/go").is_file() else ""
    )
    if not go_bin:
        return ["go binary not found in PATH; install Go to run learn-ctx checks."]
    failures: list[str] = []
    failures.extend(_run([go_bin, "vet", "./..."], LEARN_CTX_DIR, "learn-ctx go vet"))
    failures.extend(_run([go_bin, "test", "-race", "./..."], LEARN_CTX_DIR, "learn-ctx go test -race"))
    return failures


def main() -> int:
    failures: list[str] = []
    failures.extend(check_hygiene(ROOT))
    failures.extend(check_license_and_bins(ROOT))
    failures.extend(check_python_core())
    failures.extend(check_go_learn_ctx())

    if failures:
        print("\nlearning-workbench check_all failed:\n", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("\nlearning-workbench check_all OK (hygiene, license, core pytest, learn-ctx go vet + race).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
