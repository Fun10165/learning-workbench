"""Unit tests for the pre-warmed `agy --input-format stream-json` pool daemon & LightSession."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agy_runner  # noqa: E402
import agy_warm  # noqa: E402
import dual_track  # noqa: E402


FAKE_AGY_SCRIPT = """
import json, os, sys
pid = os.getpid()
turn = 0
conv_id = f"conv-{pid}"
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    assert msg.get("event") == "user"
    content = msg["message"]["content"]
    turn += 1
    if turn == 1:
        print(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"model": "fake"}}), flush=True)
    part1 = f"pid={pid} turn={turn}:"
    part2 = f" {content}"
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": part1}}), flush=True)
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": part2}}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": part1 + part2}}), flush=True)
"""


def _make_fake_spawner(tmp_path: Path) -> Any:
    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE_AGY_SCRIPT, encoding="utf-8")

    def _spawn(_model: str, _cwd: Path | None) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-u", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    return _spawn


def test_warm_daemon_prewarms_reuses_multiturn_and_replenishes(tmp_path: Path) -> None:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="aw-") as short_dir:
        sock = Path(short_dir) / "w.sock"
        daemon = agy_warm.AgyWarmDaemon(
            model="gemini-4-hydrogen-low",
            socket_path=sock,
            cwd=tmp_path,
            spawner=_make_fake_spawner(tmp_path),
        )
        daemon.start_background()
        try:
            # Standby worker should already be pre-warmed before any client arrives
            status1 = agy_warm.ping_daemon(sock)
            assert status1 is not None
            assert status1["standby_ready"] is True
            first_standby_pid = status1["standby_pid"]

            deltas_t1: list[str] = []
            deltas_t2: list[str] = []
            inits: list[str] = []

            with agy_runner.LightSession(model="gemini-4-hydrogen-low", socket_path=sock) as sess:
                r1 = sess.send_turn("hello", on_delta=deltas_t1.append, on_init=inits.append)
                assert r1["prewarmed"] is True
                assert f"pid={first_standby_pid} turn=1: hello" == r1["response"]
                assert "".join(deltas_t1) == r1["response"]
                assert inits == [f"conv-{first_standby_pid}"]

                # Turn 2 must stay on the EXACT same warm worker process (no cold boot!)
                r2 = sess.send_turn("followup", on_delta=deltas_t2.append)
                assert f"pid={first_standby_pid} turn=2: followup" == r2["response"]
                assert "".join(deltas_t2) == r2["response"]

            # Daemon should have immediately replenished standby with a brand new PID
            deadline = time.monotonic() + 2.0
            new_pid = None
            while time.monotonic() < deadline:
                st = agy_warm.ping_daemon(sock)
                if st and st["standby_ready"] and st["standby_pid"] != first_standby_pid:
                    new_pid = st["standby_pid"]
                    break
                time.sleep(0.05)
            assert new_pid is not None and new_pid != first_standby_pid
        finally:
            daemon.stop()


def test_light_session_falls_back_cleanly_when_daemon_absent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE_AGY_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        agy_warm,
        "build_stream_cmd",
        lambda _model, **_kw: [sys.executable, "-u", str(script)],
    )

    missing_sock = tmp_path / "nonexistent.sock"
    with agy_runner.LightSession(model="gemini-4-hydrogen-low", socket_path=missing_sock) as sess:
        r1 = sess.send_turn("direct-1")
        r2 = sess.send_turn("direct-2")
        assert r1["prewarmed"] is False
        assert "turn=1: direct-1" in r1["response"]
        assert "turn=2: direct-2" in r2["response"]
        assert r1["conversation_id"] == r2["conversation_id"]


def test_load_ctx_file_reads_and_cleans_up(tmp_path: Path) -> None:
    ctx = tmp_path / "ctx.tsv"
    ctx.write_text("Google Chrome\tRust Docs\thttps://doc.rust-lang.org", encoding="utf-8")
    app, title, url = dual_track._load_ctx_file(ctx)
    assert (app, title, url) == ("Google Chrome", "Rust Docs", "https://doc.rust-lang.org")
    assert not ctx.exists()
