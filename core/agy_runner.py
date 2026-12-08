"""Thin wrapper around the `agy` CLI for pre-warmed streaming Light Track and headless Heavy Track."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import agy_warm

DEFAULT_LIGHT_MODEL = os.environ.get("DUAL_TRACK_LIGHT_MODEL", agy_warm.DEFAULT_LIGHT_MODEL)
DEFAULT_HEAVY_MODEL = os.environ.get("DUAL_TRACK_HEAVY_MODEL", "gemini-4-neon-high")


def find_agy_binary() -> str:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.is_file():
        return str(candidate)
    raise FileNotFoundError("Could not find `agy` CLI in PATH or ~/.local/bin/agy")


def _terminate_async(proc: subprocess.Popen[str]) -> None:
    """Reap an `agy` child process in the background so UI never stalls 2s after `result`."""

    def _reap() -> None:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    threading.Thread(target=_reap, daemon=True).start()


def ensure_warm_daemon_background(
    *,
    model: str = DEFAULT_LIGHT_MODEL,
    socket_path: Path | None = None,
) -> None:
    """Best-effort detached launch of `agy_warm.py serve` if not already running."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if agy_warm.ping_daemon(socket_path, timeout=0.15) is not None:
        return
    script = Path(__file__).resolve().parent / "agy_warm.py"
    cmd = [sys.executable, str(script), "serve", "--model", model]
    if socket_path is not None:
        cmd.extend(["--socket", str(socket_path)])
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


class LightSession:
    """Persistent multi-turn Light Track session over pre-warmed `agy` stream-json.

    Uses the `agy_warm` Unix socket daemon when available (0ms cold boot); falls back
    transparently to a direct persistent `agy --input-format stream-json` subprocess
    (still keeping live streaming, zero post-result wait, and zero cold boot on Turn 2+).
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_LIGHT_MODEL,
        cwd: Path | None = None,
        socket_path: Path | None = None,
        disable_slash_commands: bool = True,
        connect_timeout: float = 0.25,
    ) -> None:
        self.model = model
        self.cwd = cwd
        self.socket_path = (socket_path or agy_warm.default_socket_path()).expanduser()
        self.disable_slash_commands = disable_slash_commands
        self.connect_timeout = connect_timeout
        self.conversation_id: str | None = None
        self.prewarmed: bool = False
        self._sock: socket.socket | None = None
        self._rfile: Any = None
        self._wfile: Any = None
        self._direct_proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> "LightSession":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _connect_warm(self) -> bool:
        if not self.socket_path.exists():
            return False
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.connect_timeout)
            sock.connect(str(self.socket_path))
            sock.settimeout(None)
            self._sock = sock
            self._rfile = sock.makefile("r", encoding="utf-8")
            self._wfile = sock.makefile("w", encoding="utf-8", buffering=1)
            return True
        except OSError:
            return False

    def _ensure_direct(self) -> subprocess.Popen[str]:
        if self._direct_proc is not None and self._direct_proc.poll() is None:
            return self._direct_proc
        agent_cwd = agy_warm.default_light_agent_cwd()
        effective_cwd = agent_cwd if agent_cwd is not None else self.cwd
        agent_name = agy_warm.DEFAULT_LIGHT_AGENT if agent_cwd is not None else None
        staging_dir = agy_warm.default_light_staging_add_dir()
        add_dirs = [staging_dir] if staging_dir is not None else None
        cmd = agy_warm.build_stream_cmd(
            self.model,
            disable_slash_commands=self.disable_slash_commands,
            agent=agent_name,
            add_dirs=add_dirs,
        )
        self._direct_proc = subprocess.Popen(
            cmd,
            cwd=str(effective_cwd) if effective_cwd else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        return self._direct_proc

    def send_turn(
        self,
        prompt: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        on_init: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Send one prompt turn, stream deltas live, and return immediately on `result`."""
        use_warm = self._sock is not None or self._connect_warm()
        if use_warm and self._wfile is not None and self._rfile is not None:
            req = json.dumps(
                {"action": "turn", "model": self.model, "prompt": prompt},
                ensure_ascii=False,
            )
            try:
                self._wfile.write(req + "\n")
                self._wfile.flush()
                return self._consume_stream(
                    self._rfile, on_delta=on_delta, on_init=on_init, on_status=on_status
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                self._close_socket()
                # Fall back seamlessly to direct stream-json process if daemon dropped
        else:
            ensure_warm_daemon_background(model=self.model, socket_path=self.socket_path)

        proc = self._ensure_direct()
        assert proc.stdin is not None and proc.stdout is not None
        payload = json.dumps(
            {"event": "user", "message": {"content": prompt}},
            ensure_ascii=False,
        )
        proc.stdin.write(payload + "\n")
        proc.stdin.flush()
        return self._consume_stream(
            proc.stdout, on_delta=on_delta, on_init=on_init, on_status=on_status
        )

    def _consume_stream(
        self,
        stream: Any,
        *,
        on_delta: Callable[[str], None] | None,
        on_init: Callable[[str], None] | None,
        on_status: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        chunks: list[str] = []
        final_result: dict[str, Any] = {}
        for raw_line in stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = event.get("event")
            if etype == "warm_meta":
                self.prewarmed = bool(event.get("prewarmed"))
            elif etype == "init" and event.get("conversation_id"):
                self.conversation_id = str(event["conversation_id"])
                if on_init:
                    on_init(self.conversation_id)
            elif etype == "step_update":
                su = event.get("step_update") or {}
                step_type = su.get("step_type")
                if step_type == "agent_response" and su.get("text_delta"):
                    delta = str(su["text_delta"])
                    chunks.append(delta)
                    if on_delta:
                        on_delta(delta)
                elif step_type == "tool" and on_status:
                    tool_name = str(su.get("tool_name") or "")
                    state = str(su.get("state") or "")
                    if tool_name == "search_web":
                        if state == "ACTIVE":
                            params = (su.get("tool_info") or {}).get("parameters") or {}
                            query = str(params.get("query") or "").strip()
                            if len(query) > 24:
                                query = query[:23] + "…"
                            on_status(f"联网查证：{query}" if query else "联网查证中…")
                        elif state == "DONE":
                            on_status("整理查证结果…")
                    elif tool_name == "read_file":
                        if state == "ACTIVE":
                            on_status("看图解析中…")
                        elif state == "DONE":
                            on_status("整理看图结果…")
                    elif state == "ACTIVE" and tool_name:
                        on_status(f"查证中 ({tool_name})…")
            elif etype == "result":
                final_result = event.get("result") or {}
                if final_result.get("conversation_id"):
                    self.conversation_id = str(final_result["conversation_id"])
                break
            elif etype == "error":
                raise RuntimeError(f"agy stream error: {event.get('error')}")

        response = str(final_result.get("response") or "".join(chunks)).strip()
        return {
            "conversation_id": self.conversation_id,
            "status": final_result.get("status", "SUCCESS" if response else "ERROR"),
            "response": response,
            "duration_seconds": final_result.get("duration_seconds"),
            "usage": final_result.get("usage"),
            "prewarmed": self.prewarmed,
        }

    def _close_socket(self) -> None:
        for obj in (self._wfile, self._rfile, self._sock):
            if obj is not None:
                try:
                    obj.close()
                except OSError:
                    pass
        self._wfile = None
        self._rfile = None
        self._sock = None

    def close(self) -> None:
        if self._wfile is not None:
            try:
                self._wfile.write('{"action":"close"}\n')
                self._wfile.flush()
            except OSError:
                pass
        self._close_socket()
        if self._direct_proc is not None:
            _terminate_async(self._direct_proc)
            self._direct_proc = None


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
    """Run one `agy` turn with `--output-format stream-json`, returning immediately on `result`."""
    if not conversation_id:
        with LightSession(
            model=model,
            cwd=cwd,
            disable_slash_commands=disable_slash_commands,
        ) as sess:
            return sess.send_turn(prompt, on_delta=on_delta, on_init=on_init)

    agy = find_agy_binary()
    cmd = [agy, "--model", model, "--output-format", "stream-json"]
    if disable_slash_commands:
        cmd.append("--disable-slash-commands")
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
    got_result = False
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
            got_result = True
            break

    if got_result:
        # Return immediately without blocking 2s on `agy` shutdown teardown
        _terminate_async(proc)
        returncode = 0
        stderr_text = ""
    else:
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
