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


def test_default_light_agent_cwd_exists() -> None:
    agent_cwd = agy_warm.default_light_agent_cwd()
    assert agent_cwd is not None
    assert (agent_cwd / ".agents" / "agents" / agy_warm.DEFAULT_LIGHT_AGENT / "agent.md").is_file()


def _replay_ansi_screen(stream: str, cols: int = 66) -> list[str]:
    """Minimal ANSI terminal screen simulator for verifying LiveStreamPrinter output."""
    import re
    import ui

    # Strip DEC sync-output and cursor visibility controls before replaying cursor ops
    cleaned = (
        stream.replace("\033[?2026h", "")
        .replace("\033[?2026l", "")
        .replace("\033[?25l", "")
        .replace("\033[?25h", "")
    )
    token_re = re.compile(r"(\033\[\d+A|\033\[2K|\033\[J|\r|\n)")
    rows: list[str] = [""]
    cur = 0
    for part in token_re.split(cleaned):
        if not part:
            continue
        if part.startswith("\033[") and part.endswith("A"):
            n = int(part[2:-1])
            cur = max(0, cur - n)
        elif part == "\033[2K":
            rows[cur] = ""
        elif part == "\033[J":
            rows = rows[: cur + 1]
            rows[cur] = ""
        elif part == "\r":
            pass
        elif part == "\n":
            cur += 1
            while len(rows) <= cur:
                rows.append("")
        else:
            rows[cur] += part
            # Sanity-check our assumption: rendered lines stay within terminal width
            assert ui.display_width(rows[cur]) <= cols
    # Trim trailing empty cursor line after final \n
    if rows and rows[-1] == "":
        rows = rows[:-1]
    return rows


def test_live_stream_printer_renders_styled_card_incrementally(monkeypatch: Any) -> None:
    import io
    import os
    import ui

    buf = io.StringIO()
    monkeypatch.setattr(ui, "is_tty", lambda: True)
    monkeypatch.setattr(ui.sys, "stdout", buf)
    monkeypatch.setattr(
        ui.shutil, "get_terminal_size", lambda *_a, **_kw: os.terminal_size((66, 28))
    )

    sample = (
        "本质：老师不直接给答案，而是靠连续追问帮学生自己发现逻辑漏洞的对话方法。\n"
        "动机：单向灌输容易只背结论，遇到新问题就卡壳。\n"
        "坐标：属于教育学与古希腊哲学实践层，和反诘法相邻。\n\n"
        "1. 辅导或自学时怎么设计追问链条，先不管哲学史。\n"
        "2. 它和诱导提问或杠精盘问的边界在哪，何时失效。\n"
        "3. 溯源柏拉图对话录里的产婆术，看它如何逼出定义。"
    )
    # Stream in realistic jagged 2-character deltas (splits labels, colons, numbers, CJK lines)
    chunks = [sample[i : i + 2] for i in range(0, len(sample), 2)]
    saw_live_box = False
    saw_live_accent = False

    with ui.LiveStreamPrinter("速解中…", parse_forks=True, leading_blank=True, min_interval=0.0) as printer:
        printer._spinner.stop()
        for ch in chunks:
            printer.write(ch)
            if printer.streamed:
                screen = _replay_ansi_screen(buf.getvalue(), cols=66)
                joined = "\n".join(ui.strip_ansi(r) for r in screen)
                # Raw unformatted "本质：" or bare "1." must NEVER appear on screen
                assert "本质：" not in joined
                assert "动机：" not in joined
                assert "坐标：" not in joined
                if ui.ACCENT_BAR in joined:
                    saw_live_accent = True
                if "╭─" in joined and "╰" in joined:
                    saw_live_box = True
                    # Verify box right borders stay laser-aligned on every live frame
                    box_rows = [
                        ui.strip_ansi(r)
                        for r in screen
                        if ui.strip_ansi(r).startswith(("╭", "│", "╰"))
                    ]
                    widths = {ui.display_width(r) for r in box_rows}
                    assert len(widths) == 1, f"Misaligned live box widths: {widths} -> {box_rows}"
        printer.finish(sample)

    assert saw_live_accent is True
    assert saw_live_box is True
    raw_out = buf.getvalue()
    assert "\033[?2026h" in raw_out and "\033[?2026l" in raw_out
    assert "\033[?25l" in raw_out and raw_out.endswith("\033[?25h")

    final_screen = _replay_ansi_screen(raw_out, cols=66)
    expected = [""] + ui.render_light_card(sample, parse_forks=True, streaming=False).splitlines()
    assert final_screen == expected
    assert ui.STREAM_CARET not in "\n".join(final_screen)


def test_live_stream_printer_followup_and_small_viewport(monkeypatch: Any) -> None:
    import io
    import os
    import ui

    buf = io.StringIO()
    monkeypatch.setattr(ui, "is_tty", lambda: True)
    monkeypatch.setattr(ui.sys, "stdout", buf)
    monkeypatch.setattr(
        ui.shutil, "get_terminal_size", lambda *_a, **_kw: os.terminal_size((66, 12))
    )

    reply = (
        "比如在伦理讨论课上，学生认为好心办坏事就不该担责。\n\n"
        "老师顺着他的前提追问反例，让他自己修正边界。\n\n"
        "a. 对方死不认账怎么收场？\n"
        "b. 和普通辩论抬杠差在哪？"
    )
    with ui.LiveStreamPrinter("思考中…", parse_forks=False, leading_blank=True, min_interval=0.0) as printer:
        printer._spinner.stop()
        for i in range(0, len(reply), 3):
            printer.write(reply[i : i + 3])
        printer.finish(reply)

    final_screen = _replay_ansi_screen(buf.getvalue(), cols=66)
    expected = [""] + ui.render_light_card(reply, parse_forks=False, streaming=False).splitlines()
    assert final_screen == expected
    assert "继续浅追" in "\n".join(ui.strip_ansi(r) for r in final_screen)


def test_light_session_reports_search_web_tool_status(tmp_path: Path, monkeypatch: Any) -> None:
    tool_script = tmp_path / "fake_agy_tool.py"
    tool_script.write_text(
        """
import json, sys
for raw in sys.stdin:
    if not raw.strip():
        continue
    print(json.dumps({"event": "init", "conversation_id": "conv-web"}), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": "ACTIVE",
            "tool_name": "search_web",
            "tool_info": {"parameters": {"query": "2026年诺贝尔物理学奖"}},
        },
    }), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "search_web"},
    }), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "read_file"},
    }), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file"},
    }), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {"step_type": "agent_response", "text_delta": "本质：查证完成"},
    }), flush=True)
    print(json.dumps({
        "event": "result",
        "result": {"conversation_id": "conv-web", "status": "SUCCESS", "response": "本质：查证完成"},
    }), flush=True)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        agy_warm,
        "build_stream_cmd",
        lambda _model, **_kw: [sys.executable, "-u", str(tool_script)],
    )
    statuses: list[str] = []
    with agy_runner.LightSession(socket_path=tmp_path / "absent.sock") as sess:
        res = sess.send_turn("test", on_status=statuses.append)
    assert res["response"] == "本质：查证完成"
    assert statuses == [
        "联网查证：2026年诺贝尔物理学奖",
        "整理查证结果…",
        "看图解析中…",
        "整理看图结果…",
    ]


def test_h1_local_session_fts_filters_light_track_and_formats_prompt(tmp_path: Path) -> None:
    import sqlite3
    import prompts
    import staging

    db = tmp_path / "summaries.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, agent_name TEXT)"
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED, c1 UNINDEXED, c2 UNINDEXED, c3 UNINDEXED,
            c4 UNINDEXED, c5 UNINDEXED, c6 UNINDEXED, c7 UNINDEXED,
            c8 UNINDEXED, c9 UNINDEXED, title, workspace, project, user_body, agent_body
        )
        """
    )
    # 1. Real substantive past session (should match)
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('c-real', 'DDoG Architecture Notes', '')"
    )
    conn.execute(
        "INSERT INTO conversations_fts (conversation_id, title, agent_body) VALUES ('c-real', 'DDoG Architecture Notes', 'DDoG uses DAG of Goals with cross-entropy retirement.')"
    )
    # 2. Headless light-track capture with empty title (must be excluded)
    conn.execute("INSERT INTO conversation_summaries VALUES ('c-light', '', 'light-track')")
    conn.execute(
        "INSERT INTO conversations_fts (conversation_id, title, agent_body) VALUES ('c-light', '', 'DDoG light track echo')"
    )
    conn.commit()
    conn.close()

    hits = staging._search_local_sessions("DDoG", summaries_db=db, limit=2)
    assert len(hits) == 1
    assert hits[0]["conversation_id"] == "c-real"
    assert "DDoG" in hits[0]["snippet"]

    p = prompts.build_light_initial_prompt(
        "DDoG",
        {"app": "Chrome", "title": "Docs"},
        {"is_repeat": False},
        {"book_hits": [], "learn_repos": [], "session_hits": hits},
        "profile",
    )
    assert "【本地历史会话命中】" in p
    assert "DDoG Architecture Notes" in p
