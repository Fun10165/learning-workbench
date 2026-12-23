"""Pure-Python core logic for the thin Anki Desktop Dual-Track Portal add-on.

Zero Qt / aqt imports so every handler, path guard, URL guard, and prompt builder
is unit-testable outside Anki Desktop.
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_LEARN_DIR = Path.home() / "learn"
DEFAULT_DOWNLOADS_DIR = Path.home() / "Downloads"
DEFAULT_AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
DEFAULT_CORE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DUAL_TRACK_DIR = DEFAULT_CORE_DIR
DEFAULT_HEAVY_MODEL = os.environ.get("DUAL_TRACK_HEAVY_MODEL", "gemini-4-neon-high")

_ALLOWED_MN_SCHEMES = ("marginnote5app://", "marginnote4app://", "marginnote3app://")
_CHEATSHEET_HEADINGS = ("热启动骨架", "3 分钟冷启动", "working layer", "速查骨架")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_AGY_SESSION_RE = re.compile(r"^agy:([0-9a-fA-F-]{8,64})#(\d+)$")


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
    for name in ("README.md", "summary.md", "dossier.md", "lecture.md", "v0-draft.md", "state.md"):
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


def resolve_source_file(
    file_ref: str,
    *,
    topic_repo: str = "",
    learn_dir: Path | None = None,
) -> Path | None:
    """Resolve a lecture/note file strictly inside `~/learn/`."""
    raw = str(file_ref or "").strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        return None
    base = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    candidates: list[Path] = []
    raw_path = Path(raw).expanduser()
    if raw_path.is_absolute():
        candidates.append(raw_path)
    else:
        candidates.append(base / raw)
        if topic_repo:
            tdir = resolve_topic_dir(topic_repo, learn_dir=base)
            if tdir is not None:
                candidates.append(tdir / raw)
    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(base)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            return resolved
    return None


def extract_markdown_section(
    file_path: Path, section: str = "", *, max_chars: int = 8000
) -> str:
    """Extract a specific Markdown heading section (or bounded file preview)."""
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    target = str(section or "").strip().casefold()
    if target:
        exact_idx: int | None = None
        exact_level = 0
        partial_idx: int | None = None
        partial_level = 0
        for i, line in enumerate(lines):
            m = _HEADING_RE.match(line)
            if not m:
                continue
            title_low = m.group(2).strip().casefold()
            level = len(m.group(1))
            if title_low == target:
                exact_idx = i
                exact_level = level
                break
            if partial_idx is None and target in title_low:
                partial_idx = i
                partial_level = level
        start_idx = exact_idx if exact_idx is not None else partial_idx
        start_level = exact_level if exact_idx is not None else partial_level
        if start_idx is not None:
            collected = [lines[start_idx]]
            for line in lines[start_idx + 1 :]:
                m = _HEADING_RE.match(line)
                if m and len(m.group(1)) <= start_level:
                    break
                collected.append(line)
            snippet = "\n".join(collected).strip()
            if len(snippet) > max_chars:
                return snippet[:max_chars].rstrip() + "\n…（内容过长，点击「打开讲稿文件」查看全文）"
            return snippet
    snippet = text.strip()
    if len(snippet) > max_chars:
        return snippet[:max_chars].rstrip() + "\n…（内容过长，点击「打开讲稿文件」查看全文）"
    return snippet or f"（{file_path.name} 为空）"


def read_session_step(
    session_ref: str,
    *,
    agy_brain_dir: Path | None = None,
    max_chars: int = 8000,
) -> tuple[str, str] | None:
    """Read a verbatim lecture step from a local `agy:<conv_id>#<step>` transcript."""
    cleaned = str(session_ref or "").strip()
    m = _AGY_SESSION_RE.match(cleaned)
    if not m:
        return None
    conv_id, step_str = m.group(1), m.group(2)
    target_step = int(step_str)
    brain_root = Path(agy_brain_dir or DEFAULT_AGY_BRAIN_DIR).expanduser().resolve()
    logs_dir = (brain_root / conv_id / ".system_generated" / "logs").resolve()
    try:
        logs_dir.relative_to(brain_root)
    except ValueError:
        return None
    transcript = logs_dir / "transcript.jsonl"
    if not transcript.is_file():
        return None

    found_obj: dict[str, Any] | None = None
    needle = f'"step_index": {target_step}'
    needle_compact = f'"step_index":{target_step}'
    with transcript.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if needle not in line and needle_compact not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("step_index") == target_step:
                found_obj = obj
                break
    if found_obj is None:
        return None

    content = str(found_obj.get("content") or "").strip()
    truncated = found_obj.get("truncated_fields")
    if isinstance(truncated, list) and "content" in truncated:
        full_path = logs_dir / "transcript_full.jsonl"
        if full_path.is_file():
            with full_path.open("r", encoding="utf-8", errors="replace") as ffh:
                for line in ffh:
                    if needle not in line and needle_compact not in line:
                        continue
                    try:
                        fobj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(fobj, dict) and fobj.get("step_index") == target_step:
                        full_content = str(fobj.get("content") or "").strip()
                        if full_content:
                            content = full_content
                        break
    if not content:
        return None
    if len(content) > max_chars:
        content = content[:max_chars].rstrip() + "\n…（已截断，完整原文见原会话记录）"
    return (content, f"来自原始讲解会话 · {cleaned}")


def resolve_pdf_file(
    pdf_ref: str,
    *,
    topic_repo: str = "",
    learn_dir: Path | None = None,
    downloads_dir: Path | None = None,
) -> Path | None:
    """Resolve a course slide PDF strictly inside `~/learn/` or `~/Downloads/`."""
    raw = str(pdf_ref or "").strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        return None
    if not raw.lower().endswith(".pdf"):
        return None
    base_learn = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    base_dl = Path(downloads_dir or DEFAULT_DOWNLOADS_DIR).expanduser().resolve()
    allowed_roots = (base_learn, base_dl)

    candidates: list[Path] = []
    raw_path = Path(raw).expanduser()
    if raw_path.is_absolute():
        candidates.append(raw_path)
    else:
        candidates.append(base_learn / raw)
        if topic_repo:
            tdir = resolve_topic_dir(topic_repo, learn_dir=base_learn)
            if tdir is not None:
                candidates.append(tdir / raw)
        candidates.append(base_dl / raw)

    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if not resolved.is_file() or resolved.suffix.lower() != ".pdf":
            continue
        for root in allowed_roots:
            try:
                resolved.relative_to(root)
                return resolved
            except ValueError:
                continue
    return None


def build_open_pdf_cmd(pdf_path: Path, page: int | None = None) -> list[str]:
    """Build macOS command to open a PDF (jumping straight to `#page=N` when Chrome is available)."""
    if isinstance(page, int) and page > 0:
        chrome_app = Path("/Applications/Google Chrome.app")
        if chrome_app.is_dir():
            return ["open", "-a", "Google Chrome", f"{pdf_path.as_uri()}#page={page}"]
    return ["open", str(pdf_path)]


def build_launch_prompt(
    mode: str,
    *,
    topic_name: str,
    card_id: str,
    question: str,
    lapses: int = 0,
) -> str:
    skills_dir = Path.home() / ".gemini" / "config" / "skills"
    guided_skill = skills_dir / "guided-concept-learning" / "SKILL.md"
    anki_skill = skills_dir / "rigorous-anki-card-authoring" / "SKILL.md"
    q_snip = question.strip().replace("\n", " ")[:140]

    if mode == "leech":
        return (
            f"我在 Anki 复习主题「{topic_name}」的卡片 #{card_id}（已遗忘 {lapses} 次）时反复卡壳。"
            f"题干：「{q_snip}」。"
            f"请先阅读 `{guided_skill}` 与 `{anki_skill}`，再读本目录的 README.md / dossier.md / state.md："
            "1) 用 3 行正常大白话诊断为什么这张卡成了水蛭（概念没懂、层次错位，还是题面有歧义或塞得太胖）；"
            "2) 给 1 个针对该盲区的重构方案（重讲关键区分点，或拆改成 1–2 张更干净的卡片）。"
        )
    if mode == "understand":
        return (
            f"我从 Anki 卡片 #{card_id}（「{q_snip}」）跳回主题「{topic_name}」重讲。"
            f"请先阅读 `{guided_skill}` 及本目录的 README.md / dossier.md / state.md。"
            "留在我当前关心的层次，用正常大白话和 1 个具体例子讲清这张卡背后的因果与关键区分（不搞考题轰炸，不用松散比喻，也不用方括号标签），"
            "顺带说清这里是被问题逼出的必要做法，还是有替代方案的设计选择。"
        )
    return (
        f"我从 Anki 卡片 #{card_id}（「{q_snip}」）跳回主题「{topic_name}」的敏捷深挖模式。"
        f"请先阅读 `{guided_skill}` 及本目录的 README.md / dossier.md / state.md。"
        "针对这张卡对应的盲区，先抛 1 个具体的破裂场景或边界反例让我用大白话推演，再对照完整机制修补模型并更新 state.md（觉得简单时也可随时切回直接讲清）。"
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


def read_card_attempts(
    code: str,
    *,
    card_id: int = 0,
    limit: int = 5,
    learn_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Read recent desktop attempt records for a given card code / card_id."""
    base = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    log_path = base / "_anki_outbox" / "attempt_history.jsonl"
    if not log_path.is_file():
        return []
    matches: list[dict[str, Any]] = []
    norm_code = str(code or "").strip()
    for raw in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        rec_code = str(rec.get("code") or "").strip()
        rec_cid = int(rec.get("card_id") or 0)
        if (norm_code and rec_code == norm_code) or (card_id > 0 and rec_cid == card_id):
            matches.append(
                {
                    "ts": str(rec.get("ts") or ""),
                    "outcome": str(rec.get("outcome") or ""),
                    "confidence": str(rec.get("confidence") or ""),
                    "items": rec.get("items") or [],
                }
            )
    return matches[-max(1, min(limit, 20)) :]


def record_fill_attempt(
    payload: dict[str, Any], *, learn_dir: Path | None = None
) -> Path:
    """Silently append one desktop review attempt snapshot to `_anki_outbox/attempt_history.jsonl`."""
    base = Path(learn_dir or DEFAULT_LEARN_DIR).expanduser().resolve()
    outbox_dir = base / "_anki_outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    log_path = outbox_dir / "attempt_history.jsonl"
    raw_items = payload.get("items")
    items: list[dict[str, str]] = []
    if isinstance(raw_items, list):
        for it in raw_items[:20]:
            if isinstance(it, dict):
                items.append(
                    {
                        "user": str(it.get("user") or "")[:200],
                        "expected": str(it.get("expected") or "")[:200],
                        "status": str(it.get("status") or "")[:32],
                    }
                )
    entry = {
        "ts": _now_iso(),
        "card_id": int(payload.get("card_id") or 0),
        "note_id": int(payload.get("note_id") or 0),
        "code": str(payload.get("code") or ""),
        "kind": str(payload.get("kind") or ""),
        "deck": str(payload.get("deck") or ""),
        "topic_repo": str(payload.get("topic_repo") or ""),
        "variant_index": int(payload.get("variant_index") or 0),
        "variant_total": int(payload.get("variant_total") or 1),
        "confidence": str(payload.get("confidence") or ""),
        "outcome": str(payload.get("outcome") or ""),
        "question": str(payload.get("question") or "")[:200],
        "items": items,
    }
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return log_path


def format_mistake_note_append(
    existing_notes: str, text: str, *, date_str: str | None = None
) -> tuple[str, str]:
    """Append a dated mistake-reason line onto an Anki HTML `notes` field cleanly.

    Returns `(updated_notes_html, formatted_line_plain)`.
    """
    cleaned = " ".join(str(text or "").strip().splitlines()).strip()
    if not cleaned:
        raise ValueError("错因内容不能为空")
    stamp = date_str or datetime.now().strftime("%m-%d")
    line_plain = f"[错因 {stamp}] {cleaned}"
    line_html = html.escape(line_plain, quote=False)
    cur = str(existing_notes or "").rstrip()
    if not cur:
        return line_html, line_plain
    return f"{cur}<br>{line_html}", line_plain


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
    downloads_dir: Path | None = None,
    agy_brain_dir: Path | None = None,
    spawner: Callable[[list[str], Path | None], None] | None = None,
    note_appender: Callable[[int, int, str], dict[str, Any]] | None = None,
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

    if action == "read_source":
        file_ref = str(payload.get("file") or "")
        section = str(payload.get("section") or "")
        session_ref = str(payload.get("session") or "")
        topic_repo = str(payload.get("topic_repo") or "")
        excerpt = str(payload.get("excerpt") or "").strip()

        text = ""
        origin = ""
        src_path = resolve_source_file(file_ref, topic_repo=topic_repo, learn_dir=base_learn)
        if src_path is not None:
            text = extract_markdown_section(src_path, section)
            rel_name = str(src_path.relative_to(base_learn))
            origin = f"来自本地讲稿 · {rel_name}" + (f" § {section}" if section else "")
        elif session_ref:
            session_hit = read_session_step(session_ref, agy_brain_dir=agy_brain_dir)
            if session_hit is not None:
                text, origin = session_hit
        if not text:
            if excerpt:
                text = excerpt
                origin = "来自卡片内冻结摘录（本地源文件暂不可达）"
            else:
                text = f"未找到原讲稿：{file_ref or session_ref or '（未配置）'}"
                origin = "原讲稿读取失败"

        js_payload = json.dumps({"text": text, "origin": origin}, ensure_ascii=False)
        js = f"window.__ankiPortalShowSource && window.__ankiPortalShowSource({js_payload});"
        return {"handled": True, "js": js, "text": text, "origin": origin}

    if action == "open_source":
        file_ref = str(payload.get("file") or "")
        topic_repo = str(payload.get("topic_repo") or "")
        src_path = resolve_source_file(file_ref, topic_repo=topic_repo, learn_dir=base_learn)
        if src_path is None:
            return {"handled": True, "toast": f"未在 ~/learn 中找到原讲稿：{file_ref}"}
        spawn(["open", str(src_path)], src_path.parent)
        return {"handled": True, "toast": f"已打开原讲稿：{src_path.name}"}

    if action == "open_pdf":
        pdf_ref = str(payload.get("pdf") or "")
        topic_repo = str(payload.get("topic_repo") or "")
        raw_page = payload.get("page")
        page = int(raw_page) if isinstance(raw_page, int) and raw_page > 0 else None
        pdf_path = resolve_pdf_file(
            pdf_ref,
            topic_repo=topic_repo,
            learn_dir=base_learn,
            downloads_dir=downloads_dir,
        )
        if pdf_path is None:
            return {"handled": True, "toast": f"未找到课件 PDF：{pdf_ref}"}
        cmd = build_open_pdf_cmd(pdf_path, page=page)
        spawn(cmd, pdf_path.parent)
        suffix = f"（第 {page} 页）" if page else ""
        return {"handled": True, "toast": f"已打开课件：{pdf_path.name}{suffix}"}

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

    if action == "log_attempt":
        log_path = record_fill_attempt(payload, learn_dir=base_learn)
        recent = read_card_attempts(
            str(payload.get("code") or ""),
            card_id=int(payload.get("card_id") or 0),
            limit=5,
            learn_dir=base_learn,
        )
        js_payload = json.dumps({"attempts": recent}, ensure_ascii=False)
        js = f"window.__ankiPortalShowAttempts && window.__ankiPortalShowAttempts({js_payload});"
        return {
            "handled": True,
            "log_path": str(log_path),
            "js": js,
            "attempts": recent,
        }

    if action == "read_attempts":
        recent = read_card_attempts(
            str(payload.get("code") or ""),
            card_id=int(payload.get("card_id") or 0),
            limit=int(payload.get("limit") or 5),
            learn_dir=base_learn,
        )
        js_payload = json.dumps({"attempts": recent}, ensure_ascii=False)
        js = f"window.__ankiPortalShowAttempts && window.__ankiPortalShowAttempts({js_payload});"
        return {
            "handled": True,
            "js": js,
            "attempts": recent,
        }

    if action == "append_note":
        note_text = str(payload.get("text") or "").strip()
        if not note_text:
            return {"handled": True, "toast": "请输入错因后再回车"}
        if note_appender is None:
            return {"handled": True, "toast": "当前环境不支持写回卡片 notes"}
        note_id = int(payload.get("note_id") or 0)
        card_id = int(payload.get("card_id") or 0)
        try:
            appended_res = note_appender(note_id, card_id, note_text)
        except Exception as exc:
            return {"handled": True, "toast": f"写入 notes 失败：{exc}"}
        js_payload = json.dumps(
            {
                "notes": str(appended_res.get("notes") or ""),
                "appended": str(appended_res.get("appended") or note_text),
            },
            ensure_ascii=False,
        )
        js = f"window.__ankiPortalNoteAppended && window.__ankiPortalNoteAppended({js_payload});"
        return {
            "handled": True,
            "js": js,
            "notes": appended_res.get("notes", ""),
            "appended": appended_res.get("appended", ""),
            "toast": "✓ 已写入卡片 notes（同步后手机可见）",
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
        mode = str(payload.get("mode") or "agile")
        if mode not in {"agile", "task", "understand", "leech"}:
            mode = "agile"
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
