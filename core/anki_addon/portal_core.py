"""Pure-Python core logic for the thin Anki Desktop Dual-Track Portal add-on.

Zero Qt / aqt imports so every handler, path guard, URL guard, and prompt builder
is unit-testable outside Anki Desktop.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_LEARN_DIR = Path.home() / "learn"
DEFAULT_CORE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DUAL_TRACK_DIR = DEFAULT_CORE_DIR
DEFAULT_HEAVY_MODEL = os.environ.get("DUAL_TRACK_HEAVY_MODEL", "gemini-4-neon-high")

_ALLOWED_MN_SCHEMES = ("marginnote5app://", "marginnote4app://", "marginnote3app://")
_CHEATSHEET_HEADINGS = ("热启动骨架", "3 分钟冷启动", "working layer", "速查骨架")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_env() -> dict[str, str]:
    env = os.environ.copy()
    home = str(Path.home())
    user = env.get("USER") or Path.home().name
    extra_paths = [
        f"{home}/.local/bin",
        f"/etc/profiles/per-user/{user}/bin",
        f"{home}/.nix-profile/bin",
        "/run/current-system/sw/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    current = env.get("PATH", "")
    env["PATH"] = ":".join([*extra_paths, current]) if current else ":".join(extra_paths)
    env["LANG"] = "en_US.UTF-8"
    env["LC_ALL"] = "en_US.UTF-8"
    return env


def resolve_topic_dir(
    topic_repo: str, *, learn_dir: Path | None = None
) -> Path | None:
    """Resolve `topic_repo` safely inside `~/learn/` (never allowing traversal outside)."""
    raw = str(topic_repo or "").strip()
    if not raw or "\x00" in raw:
        return None
    base = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    candidates: list[Path] = []
    raw_path = Path(raw).expanduser()
    if raw_path.is_absolute():
        candidates.append(raw_path)
    else:
        candidates.extend(
            [
                base / raw,
                base / f"{raw}-notes",
                base / "_staging" / raw,
            ]
        )
    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(base)
        except (OSError, ValueError):
            continue
        if resolved.is_dir():
            return resolved
    return None


def extract_cheatsheet(topic_dir: Path, *, max_lines: int = 25) -> str:
    """Extract the compact ≤25-line hot-start skeleton from a topic directory."""
    source_file: Path | None = None
    for name in ("README.md", "dossier.md", "v0-draft.md", "state.md"):
        candidate = topic_dir / name
        if candidate.is_file():
            source_file = candidate
            break
    if source_file is None:
        return f"（{topic_dir.name} 尚无 README.md / dossier.md）"

    lines = source_file.read_text(encoding="utf-8", errors="ignore").splitlines()

    # Prefer explicit hot-start / skeleton section if present
    start_idx: int | None = None
    start_level = 0
    for i, line in enumerate(lines):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        title_low = m.group(2).casefold()
        if any(key in title_low for key in _CHEATSHEET_HEADINGS):
            start_idx = i
            start_level = len(m.group(1))
            break

    extracted: list[str] = []
    if start_idx is not None:
        extracted.append(lines[start_idx])
        for line in lines[start_idx + 1 :]:
            m = _HEADING_RE.match(line)
            if m and len(m.group(1)) <= start_level:
                break
            extracted.append(line)
            if len(extracted) >= max_lines:
                break
    else:
        for line in lines:
            if line.strip() or extracted:
                extracted.append(line)
            if len(extracted) >= max_lines:
                break

    # Append compact state.md blocks line if source was not state.md
    state_file = topic_dir / "state.md"
    if source_file.name != "state.md" and state_file.is_file():
        for line in state_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("- blocks:"):
                extracted.append("")
                extracted.append(line.strip())
                break

    text = "\n".join(extracted).strip()
    return text or f"（{source_file.name} 为空）"


def validate_mn_url(url: str) -> str | None:
    cleaned = str(url or "").strip()
    if not cleaned or any(ch in cleaned for ch in ("\n", "\r", "\x00")):
        return None
    low = cleaned.lower()
    if not any(low.startswith(scheme) for scheme in _ALLOWED_MN_SCHEMES):
        return None
    return cleaned


def build_launch_prompt(
    mode: str,
    *,
    topic_name: str,
    card_id: str,
    question: str,
    lapses: int = 0,
) -> str:
    skills_dir = Path.home() / ".gemini" / "config" / "skills"
    layered = skills_dir / "layered-use-learning" / "SKILL.md"
    anki_skill = skills_dir / "rigorous-anki-card-authoring" / "SKILL.md"
    q_snip = question.strip().replace("\n", " ")[:140]

    if mode == "leech":
        return (
            f"我在 Anki 复习主题「{topic_name}」的卡片 #{card_id}（已遗忘 {lapses} 次）时反复卡壳。"
            f"题干：「{q_snip}」。"
            f"请先阅读 `{layered}` 与 `{anki_skill}`，再读本目录的 README.md / v0-draft.md / state.md："
            "1) 先用 3 行大白话诊断为什么这张卡成了水蛭（是概念没懂、抽象层错位、还是卡本身问法有歧义/过胖）；"
            "2) 给我 1 个针对该盲区的小重构方案（重讲关键区分点，或把它改写成更干净的 1-2 张痛点卡）。"
        )
    if mode == "understand":
        return (
            f"我从 Anki 卡片 #{card_id}（「{q_snip}」）跳回主题「{topic_name}」的无压重讲模式。"
            f"请先阅读 `{layered}` 及本目录的 README.md / v0-draft.md / state.md。"
            "只锁定当前工作抽象层，用大白话和 1 个具体例子把这张卡背后的核心区分讲清（严禁考题轰炸），"
            "并标明属于 [必然约束]、[维度取舍] 还是 [具体实现]。"
        )
    return (
        f"我从 Anki 卡片 #{card_id}（「{q_snip}」）跳回主题「{topic_name}」的实操 / 深挖模式（Use Mode）。"
        f"请先阅读 `{layered}` 及本目录的 README.md / v0-draft.md / state.md。"
        "这张卡已进入巩固期或我想做迁移检验：请直接给我 1 个 10-15 分钟、严格匹配当前工作抽象层的真实微任务（而非死记背诵题），"
        "完成后帮我更新 state.md 的 useful / blocks 归因。"
    )


def record_confidence_miss(
    payload: dict[str, Any], *, learn_dir: Path | None = None
) -> Path:
    base = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    topic_dir = resolve_topic_dir(str(payload.get("topic_repo") or ""), learn_dir=base)
    target_dir = topic_dir or (base / "_staging")
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / "confidence-misses.jsonl"
    entry = {
        "ts": _now_iso(),
        "card_id": str(payload.get("card_id") or ""),
        "topic_repo": str(payload.get("topic_repo") or ""),
        "deck": str(payload.get("deck") or ""),
        "question": str(payload.get("question") or "")[:200],
    }
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return log_path


def _find_agy_bin() -> str:
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.is_file():
        return str(candidate)
    return "agy"


def build_kitty_launch_cmd(
    cwd: Path,
    prompt: str,
    *,
    title: str,
    model: str = DEFAULT_HEAVY_MODEL,
    dual_track_dir: Path | None = None,
) -> list[str]:
    project_dir = Path(dual_track_dir or DEFAULT_DUAL_TRACK_DIR).expanduser()
    kitty_bin = Path("/Applications/kitty.app/Contents/MacOS/kitty")
    agy_bin = _find_agy_bin()
    safe_title = title.replace("\n", " ")[:60]
    inner = [
        "env",
        f"PATH={_safe_env()['PATH']}",
        "LANG=en_US.UTF-8",
        "LC_ALL=en_US.UTF-8",
        agy_bin,
        "--model",
        model,
        f"-i={prompt}",
    ]
    if kitty_bin.is_file():
        cmd = [
            "open",
            "-na",
            "/Applications/kitty.app",
            "--args",
            "--directory",
            str(cwd),
            "--title",
            safe_title,
        ]
        conf = project_dir.parent / "os" / "macos" / "kitty-popup.conf"
        if not conf.is_file():
            conf = project_dir / "kitty-popup.conf"
        if conf.is_file():
            cmd.extend(["--config", str(conf)])
        cmd.extend(inner)
        return cmd
    return inner


def _default_spawn(cmd: list[str], cwd: Path | None = None) -> None:
    subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=_safe_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def handle_dtp_command(
    message: str,
    *,
    learn_dir: Path | None = None,
    dual_track_dir: Path | None = None,
    spawner: Callable[[list[str], Path | None], None] | None = None,
) -> dict[str, Any]:
    """Parse & execute a `dtp:<action>:<json>` message from the Anki reviewer webview."""
    if not message.startswith("dtp:"):
        return {"handled": False}
    parts = message.split(":", 2)
    if len(parts) < 2:
        return {"handled": True, "toast": "无效的传送门指令"}
    action = parts[1].strip()
    raw_payload = parts[2] if len(parts) == 3 else "{}"
    try:
        payload = json.loads(raw_payload) if raw_payload else {}
        if not isinstance(payload, dict):
            payload = {}
    except json.JSONDecodeError:
        payload = {}

    spawn = spawner or _default_spawn
    base_learn = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    dt_dir = Path(dual_track_dir or DEFAULT_DUAL_TRACK_DIR).expanduser().resolve()

    if action == "cheatsheet":
        topic_repo = str(payload.get("topic_repo") or "")
        topic_dir = resolve_topic_dir(topic_repo, learn_dir=base_learn)
        if topic_dir is None:
            text = f"未在 ~/learn 中找到主题目录：{topic_repo}"
        else:
            text = extract_cheatsheet(topic_dir)
        js = f"window.__ankiPortalShowCheatsheet && window.__ankiPortalShowCheatsheet({json.dumps(text, ensure_ascii=False)});"
        return {"handled": True, "js": js, "text": text}

    if action == "open_mn":
        url = validate_mn_url(str(payload.get("url") or ""))
        if not url:
            return {"handled": True, "toast": "无效的 MarginNote 链接"}
        spawn(["open", url], None)
        return {"handled": True, "toast": "正在跳回 MarginNote 书页…"}

    if action == "confidence_miss":
        log_path = record_confidence_miss(payload, learn_dir=base_learn)
        return {
            "handled": True,
            "log_path": str(log_path),
            "toast": f"已记入高置信度盲区日志 ({log_path.parent.name})",
        }

    if action == "capture":
        term = str(payload.get("term") or "").strip()
        if not term:
            return {"handled": True, "toast": "请输入概念词条"}
        launcher_candidates = [
            Path.home() / ".local" / "bin" / "learn-capture",
            dt_dir.parent / "os" / "macos" / "bin" / "learn-capture",
            dt_dir / "bin" / "learn-capture",
        ]
        launcher = next((p for p in launcher_candidates if p.is_file()), None)
        if launcher is not None:
            cmd = [str(launcher), "--silent", term]
        else:
            py = dt_dir / ".venv" / "bin" / "python"
            cmd = [str(py if py.is_file() else "python3"), str(dt_dir / "dual_track.py"), "capture", "--silent", term]
        spawn(cmd, dt_dir)
        return {"handled": True, "toast": f"已静默入重线池：{term}"}

    if action == "launch":
        mode = str(payload.get("mode") or "task")
        if mode not in {"task", "understand", "leech"}:
            mode = "task"
        topic_repo = str(payload.get("topic_repo") or "")
        topic_dir = resolve_topic_dir(topic_repo, learn_dir=base_learn) or base_learn
        topic_dir.mkdir(parents=True, exist_ok=True)
        prompt = build_launch_prompt(
            mode,
            topic_name=topic_repo or str(payload.get("deck") or "当前卡片"),
            card_id=str(payload.get("card_id") or "?"),
            question=str(payload.get("question") or ""),
            lapses=int(payload.get("lapses") or 0),
        )
        title = f"Anki Portal ({mode}) - {topic_repo or payload.get('card_id', '')}"
        cmd = build_kitty_launch_cmd(topic_dir, prompt, title=title, dual_track_dir=dt_dir)
        spawn(cmd, topic_dir)
        return {"handled": True, "toast": f"已打开双线重线会话（{mode}）"}

    return {"handled": True, "toast": f"未知传送门动作：{action}"}
