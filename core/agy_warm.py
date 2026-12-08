#!/usr/bin/env python3
"""Pre-warmed `agy --input-format stream-json` standby pool daemon.

Eliminates the ~6.0s `agy` CLI cold-start penalty on Light Track captures while
consuming zero LLM tokens while idle (an `agy` stream-json process only starts a
model turn when a `{"event":"user",...}` line is written to stdin).

Protocol over Unix domain socket (newline-delimited JSON):
  Client -> Daemon:
    {"action": "ping"}
    {"action": "turn", "model": "...", "prompt": "..."}  # Turn 1 acquires warm standby
    {"action": "turn", "prompt": "..."}                  # Turn 2+ reuses same process
    {"action": "close"}
  Daemon -> Client:
    Forwards raw `agy` NDJSON events (`init`, `step_update`, `result`, `error`) live.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

DEFAULT_LIGHT_MODEL = os.environ.get("DUAL_TRACK_LIGHT_MODEL", "gemini-4-hydrogen-low")
DEFAULT_LIGHT_AGENT = "light-track"
STANDBY_MAX_AGE_SECONDS = 6 * 3600


def default_light_agent_cwd() -> Path | None:
    """Return the minimal zero-tool Light Track agent workspace if present."""
    candidate = Path(__file__).resolve().parent / "light_agent"
    agent_file = candidate / ".agents" / "agents" / DEFAULT_LIGHT_AGENT / "agent.md"
    return candidate if agent_file.is_file() else None


def default_socket_path() -> Path:
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return cache_home / "learning-workbench" / "agy-warm.sock"


def find_agy_binary() -> str:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.is_file():
        return str(candidate)
    raise FileNotFoundError("Could not find `agy` CLI in PATH or ~/.local/bin/agy")


def default_light_staging_add_dir() -> Path | None:
    """Return `~/learn/_staging` if present so `read_file` on screenshots is always allowed."""
    learn_dir = Path(os.environ.get("DUAL_TRACK_LEARN_DIR") or (Path.home() / "learn")).expanduser()
    staging_root = learn_dir / "_staging"
    return staging_root if staging_root.is_dir() else None


def build_stream_cmd(
    model: str,
    *,
    disable_slash_commands: bool = True,
    agent: str | None = None,
    add_dirs: list[Path] | None = None,
) -> list[str]:
    cmd = [
        find_agy_binary(),
        "--model",
        model,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
    ]
    if agent:
        cmd.extend(["--agent", agent])
    for d in add_dirs or []:
        if d.is_dir():
            cmd.extend(["--add-dir", str(d)])
    if disable_slash_commands:
        cmd.append("--disable-slash-commands")
    return cmd


@dataclass
class WarmWorker:
    model: str
    proc: subprocess.Popen[str]
    spawned_at: float

    def alive(self) -> bool:
        return self.proc.poll() is None

    def terminate_async(self) -> None:
        """Close stdin and terminate process in a daemon thread so callers never wait 2s."""
        proc = self.proc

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


def _default_spawn(model: str, cwd: Path | None) -> subprocess.Popen[str]:
    agent_cwd = default_light_agent_cwd()
    effective_cwd = cwd if cwd is not None else agent_cwd
    agent_name: str | None = None
    if effective_cwd is not None:
        if (effective_cwd / ".agents" / "agents" / DEFAULT_LIGHT_AGENT / "agent.md").is_file():
            agent_name = DEFAULT_LIGHT_AGENT
    staging_dir = default_light_staging_add_dir()
    add_dirs = [staging_dir] if staging_dir is not None else None
    cmd = build_stream_cmd(model, agent=agent_name, add_dirs=add_dirs)
    return subprocess.Popen(
        cmd,
        cwd=str(effective_cwd) if effective_cwd else None,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )


class AgyWarmDaemon:
    """Single-slot pre-warmed `agy` pool over a Unix domain socket."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_LIGHT_MODEL,
        socket_path: Path | None = None,
        cwd: Path | None = None,
        spawner: Callable[[str, Path | None], subprocess.Popen[str]] | None = None,
    ) -> None:
        self.model = model
        self.socket_path = (socket_path or default_socket_path()).expanduser()
        self.cwd = cwd or default_light_agent_cwd() or Path.home()
        self._spawner = spawner or _default_spawn
        self._lock = threading.Lock()
        self._standby: WarmWorker | None = None
        self._stop_event = threading.Event()
        self._server: socket.socket | None = None

    def _spawn_worker(self, model: str) -> WarmWorker:
        proc = self._spawner(model, self.cwd)
        return WarmWorker(model=model, proc=proc, spawned_at=time.monotonic())

    def _replenish_standby_locked(self) -> None:
        if self._stop_event.is_set():
            return
        if self._standby is not None:
            age = time.monotonic() - self._standby.spawned_at
            if self._standby.alive() and age < STANDBY_MAX_AGE_SECONDS:
                return
            self._standby.terminate_async()
            self._standby = None
        try:
            self._standby = self._spawn_worker(self.model)
        except Exception:
            self._standby = None

    def _schedule_replenish(self) -> None:
        def _bg() -> None:
            with self._lock:
                self._replenish_standby_locked()

        threading.Thread(target=_bg, daemon=True).start()

    def acquire_worker(self, requested_model: str) -> tuple[WarmWorker, bool]:
        """Return `(worker, was_prewarmed)` and immediately replenish standby in background."""
        model = requested_model or self.model
        with self._lock:
            if (
                self._standby is not None
                and self._standby.model == model
                and self._standby.alive()
            ):
                worker = self._standby
                self._standby = None
                self._schedule_replenish()
                return worker, True
        worker = self._spawn_worker(model)
        self._schedule_replenish()
        return worker, False

    def standby_status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._standby is not None and self._standby.alive()
            age = round(time.monotonic() - self._standby.spawned_at, 1) if self._standby else None
            pid = self._standby.proc.pid if self._standby else None
        return {
            "ok": True,
            "model": self.model,
            "standby_ready": alive,
            "standby_age_s": age,
            "standby_pid": pid,
            "socket": str(self.socket_path),
        }

    def _handle_client(self, conn: socket.socket) -> None:
        worker: WarmWorker | None = None
        try:
            rfile = conn.makefile("r", encoding="utf-8")
            wfile = conn.makefile("w", encoding="utf-8", buffering=1)
            for raw_line in rfile:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    wfile.write(json.dumps({"event": "error", "error": "invalid JSON request"}) + "\n")
                    wfile.flush()
                    continue

                action = req.get("action")
                if action == "ping":
                    wfile.write(json.dumps(self.standby_status(), ensure_ascii=False) + "\n")
                    wfile.flush()
                    return
                if action == "close":
                    return
                if action != "turn":
                    wfile.write(json.dumps({"event": "error", "error": f"unknown action: {action}"}) + "\n")
                    wfile.flush()
                    continue

                prompt = str(req.get("prompt") or "")
                model = str(req.get("model") or self.model)
                if worker is None or not worker.alive():
                    if worker is not None:
                        worker.terminate_async()
                    worker, was_warm = self.acquire_worker(model)
                    wfile.write(
                        json.dumps({"event": "warm_meta", "prewarmed": was_warm, "model": worker.model}) + "\n"
                    )
                    wfile.flush()

                assert worker.proc.stdin is not None and worker.proc.stdout is not None
                payload = json.dumps(
                    {"event": "user", "message": {"content": prompt}},
                    ensure_ascii=False,
                )
                try:
                    worker.proc.stdin.write(payload + "\n")
                    worker.proc.stdin.flush()
                except BrokenPipeError:
                    wfile.write(json.dumps({"event": "error", "error": "agy worker pipe broken"}) + "\n")
                    wfile.flush()
                    return

                got_result = False
                for out_line in worker.proc.stdout:
                    stripped = out_line.strip()
                    if not stripped:
                        continue
                    wfile.write(stripped + "\n")
                    wfile.flush()
                    try:
                        ev = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("event") == "result":
                        got_result = True
                        break
                if not got_result:
                    wfile.write(json.dumps({"event": "error", "error": "agy worker exited before result"}) + "\n")
                    wfile.flush()
                    return
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if worker is not None:
                worker.terminate_async()
            try:
                conn.close()
            except OSError:
                pass

    def start_background(self) -> threading.Thread:
        """Bind socket, pre-warm initial standby, and start accept loop in a thread."""
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        srv.listen(8)
        srv.settimeout(0.5)
        self._server = srv

        with self._lock:
            self._replenish_standby_locked()

        def _accept_loop() -> None:
            last_health_check = time.monotonic()
            while not self._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    if time.monotonic() - last_health_check >= 30.0:
                        last_health_check = time.monotonic()
                        with self._lock:
                            self._replenish_standby_locked()
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

        thread = threading.Thread(target=_accept_loop, daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        with self._lock:
            if self._standby is not None:
                self._standby.terminate_async()
                self._standby = None
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

    def serve_forever(self) -> int:
        thread = self.start_background()

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)
        try:
            while not self._stop_event.is_set():
                time.sleep(0.5)
        finally:
            self.stop()
            thread.join(timeout=2.0)
        return 0


def ping_daemon(socket_path: Path | None = None, timeout: float = 0.5) -> dict[str, Any] | None:
    sock_path = (socket_path or default_socket_path()).expanduser()
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            s.sendall(b'{"action":"ping"}\n')
            data = s.recv(4096).decode("utf-8", errors="ignore").strip()
            return json.loads(data) if data else None
    except (OSError, json.JSONDecodeError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-warmed agy stream-json standby daemon")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("serve", help="Run the pre-warmed agy pool daemon")
    ps.add_argument("--model", default=DEFAULT_LIGHT_MODEL)
    ps.add_argument("--socket", type=Path, default=None)

    pst = sub.add_parser("status", help="Query daemon standby status")
    pst.add_argument("--socket", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.cmd == "status":
        info = ping_daemon(args.socket)
        if not info:
            print(json.dumps({"ok": False, "error": "agy-warm daemon not running"}, ensure_ascii=False))
            return 1
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    daemon = AgyWarmDaemon(model=args.model, socket_path=args.socket)
    return daemon.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
