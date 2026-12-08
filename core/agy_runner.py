"""Thin wrapper around the `agy` CLI for streaming Light Track and headless Heavy Track."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_LIGHT_MODEL = os.environ.get("DUAL_TRACK_LIGHT_MODEL", "gemini-4-hydrogen-low")
DEFAULT_HEAVY_MODEL = os.environ.get("DUAL_TRACK_HEAVY_MODEL", "gemini-4-neon-high")


def find_agy_binary() -> str:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.is_file():
        return str(candidate)
    raise FileNotFoundError("Could not find `agy` CLI in PATH or ~/.local/bin/agy")


def stream_agy_turn(
    prompt: str,
    *,
    model: str = DEFAULT_LIGHT_MODEL,
    conversation_id: str | None = None,
    cwd: Path | None = None,
    on_delta: Callable[[str], None] | None = None,
    on_init: Callable[[str], None] | None = None,
    disable_slash_commands: bool = True,
) -> dict[str, Any]:
    """Run one `agy` turn with `--output-format stream-json`, streaming text deltas live."""
    agy = find_agy_binary()
    cmd = [agy, "--model", model, "--output-format", "stream-json"]
    if disable_slash_commands:
        cmd.append("--disable-slash-commands")
    if conversation_id:
        cmd.extend(["-r", conversation_id])
    cmd.append(f"-p={prompt}")

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    conv_id = conversation_id
    chunks: list[str] = []
    final_result: dict[str, Any] = {}

    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = event.get("event")
        if etype == "init" and event.get("conversation_id"):
            conv_id = str(event["conversation_id"])
            if on_init:
                on_init(conv_id)
        elif etype == "step_update":
            su = event.get("step_update") or {}
            if su.get("step_type") == "agent_response" and su.get("text_delta"):
                delta = str(su["text_delta"])
                chunks.append(delta)
                if on_delta:
                    on_delta(delta)
        elif etype == "result":
            final_result = event.get("result") or {}
            if final_result.get("conversation_id"):
                conv_id = str(final_result["conversation_id"])

    stderr_text = proc.stderr.read() if proc.stderr else ""
    returncode = proc.wait()
    if returncode != 0 and not final_result:
        raise RuntimeError(f"agy exited with {returncode}: {stderr_text.strip()}")

    response = str(final_result.get("response") or "".join(chunks)).strip()
    return {
        "conversation_id": conv_id,
        "status": final_result.get("status", "SUCCESS" if returncode == 0 else "ERROR"),
        "response": response,
        "duration_seconds": final_result.get("duration_seconds"),
        "usage": final_result.get("usage"),
    }


def run_agy_headless(
    prompt: str,
    *,
    model: str = DEFAULT_HEAVY_MODEL,
    conversation_id: str | None = None,
    cwd: Path | None = None,
    add_dirs: list[Path] | None = None,
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Run one headless Heavy Track turn with auto-approved tools."""
    agy = find_agy_binary()
    cmd = [
        agy,
        "--model",
        model,
        "--mode",
        "auto",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--output-format",
        "json",
    ]
    if timeout_seconds > 0:
        cmd.extend(["--print-timeout", f"{timeout_seconds}s"])
    if conversation_id:
        cmd.extend(["-r", conversation_id])
    for d in add_dirs or []:
        if d.exists():
            cmd.extend(["--add-dir", str(d)])
    cmd.append(f"-p={prompt}")

    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout_seconds + 30 if timeout_seconds > 0 else None,
        check=False,
    )
    stdout = proc.stdout.strip()
    parsed: dict[str, Any] = {}
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if proc.returncode != 0 and not parsed:
        raise RuntimeError(
            f"agy heavy run failed (rc={proc.returncode}): {proc.stderr.strip() or stdout[-400:]}"
        )
    if not parsed:
        return {"conversation_id": conversation_id, "status": "SUCCESS", "response": stdout}
    return parsed


def exec_interactive_agy(
    *,
    conversation_id: str | None,
    model: str = DEFAULT_HEAVY_MODEL,
    cwd: Path | None = None,
    initial_prompt: str | None = None,
) -> None:
    """Hand off the current terminal cleanly to interactive `agy` TUI."""
    agy = find_agy_binary()
    cmd = [agy, "--model", model]
    if conversation_id:
        cmd.extend(["-r", conversation_id])
    if initial_prompt:
        cmd.append(f"-i={initial_prompt}")
    if cwd:
        os.chdir(cwd)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvp(agy, cmd)
