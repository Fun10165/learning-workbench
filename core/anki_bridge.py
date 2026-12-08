"""Pain-driven Anki card drafting, Anki-Connect sync, and offline .apkg export.

Design rules:
- Only cardify real `blocks` from `state.md` (2-4 high-leverage cards max) + at most 1 salience card.
- Strictly follow `anki-open-template`'s 9-field schema (`id, type, question, options, answer, notes, extra, audio, occlusion_image`).
- Embed umbilical metadata (`topic_repo`, `role`, `variants`, optional `mn_link`) inside `extra` JSON.
- Push live via Anki-Connect (and sync latest template HTML/CSS) when Anki Desktop is open;
  always support clean offline `.apkg` export so zero work is blocked when Anki is closed.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import agy_runner
import staging

DEFAULT_ANKI_CONNECT_URL = os.environ.get("ANKI_CONNECT_URL", "http://127.0.0.1:8765")
DEFAULT_OUTBOX_DIR = Path.home() / "learn" / "_anki_outbox"
DEFAULT_TEMPLATE_DIR = Path(
    os.environ.get(
        "ANKI_OPEN_TEMPLATE_DIR",
        str(Path.home() / "Developer" / "agile-learning-example" / "anki-open-template"),
    )
).expanduser()

ANKI_MODEL_ID = 1607392319
PREFERRED_MODEL_NAMES = ("Anki Open Template Test Model", "Anki Open Template")
DEFAULT_TEMPLATE_NAME = "Late Template"
NOTE_FIELDS = (
    "id",
    "type",
    "question",
    "options",
    "answer",
    "notes",
    "extra",
    "audio",
    "occlusion_image",
)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_MN_LINK_RE = re.compile(r"marginnote[345]app://[^\s\"'<>]+", re.IGNORECASE)


def resolve_topic_source(
    slug_or_path: str, *, learn_dir: Path | None = None
) -> tuple[str, Path]:
    """Find a topic directory in `~/learn/_staging/<slug>`, `~/learn/<slug>-notes`, or direct path."""
    raw = str(slug_or_path or "").strip()
    if not raw:
        raise ValueError("请提供主题 slug 或目录路径。")
    direct = Path(raw).expanduser()
    if direct.is_dir():
        return direct.name, direct.resolve()

    paths = staging.get_paths(learn_dir)
    base = paths["learn_dir"]
    candidates = [
        base / f"{raw}-notes",
        base / raw,
        paths["staging_root"] / raw,
    ]
    for cand in candidates:
        if cand.is_dir():
            return raw, cand.resolve()
    raise FileNotFoundError(f"未找到主题目录：{raw}（已检查 {base} 与 {paths['staging_root']}）")


def _extract_state_section(state_text: str, key: str) -> str:
    for line in state_text.splitlines():
        if line.strip().lower().startswith(f"- {key.lower()}:"):
            return line.split(":", 1)[1].strip()
    return ""


def load_topic_context(
    topic_dir: Path, *, slug: str | None = None, learn_dir: Path | None = None
) -> dict[str, str]:
    paths = staging.get_paths(learn_dir)
    base = paths["learn_dir"]
    resolved = topic_dir.resolve()
    try:
        topic_repo = str(resolved.relative_to(base))
    except ValueError:
        topic_repo = resolved.name

    meta: dict[str, Any] = {}
    meta_file = resolved / "meta.json"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            meta = {}

    term = str(meta.get("term") or slug or resolved.name)
    state_md = (
        (resolved / "state.md").read_text(encoding="utf-8", errors="ignore").strip()
        if (resolved / "state.md").is_file()
        else ""
    )
    draft_md = ""
    for fname in ("README.md", "dossier.md", "v0-draft.md"):
        fpath = resolved / fname
        if fpath.is_file():
            draft_md = fpath.read_text(encoding="utf-8", errors="ignore").strip()
            break

    # Best-effort MarginNote deep link detection
    mn_link = ""
    for blob in (state_md, draft_md, json.dumps(meta, ensure_ascii=False)):
        m = _MN_LINK_RE.search(blob)
        if m:
            mn_link = m.group(0)
            break

    # Best-effort git history extraction (clarify/fix commits are high-signal pain points!)
    git_log = ""
    clarify_commits = ""
    if (resolved / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(resolved), "log", "--oneline", "-n", "20"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                git_log = proc.stdout.strip()
                clarify_lines = [
                    ln for ln in git_log.splitlines() if ("澄清" in ln or "修正" in ln or "反思" in ln)
                ]
                clarify_commits = "\n".join(clarify_lines)
        except Exception:
            pass

    return {
        "slug": slug or resolved.name,
        "term": term,
        "topic_repo": topic_repo,
        "state_md": state_md,
        "blocks": _extract_state_section(state_md, "blocks"),
        "layer": _extract_state_section(state_md, "layer"),
        "draft_md": draft_md[:8000],
        "git_log": git_log,
        "clarify_commits": clarify_commits,
        "mn_link": mn_link,
    }


MAX_QUESTION_CHARS = 65
MAX_CHOICE_OPTION_CHARS = 28
MAX_QA_ANSWER_CHARS = 75


def lint_card_conciseness(cards: list[dict[str, Any]]) -> list[str]:
    """Enforce Wozniak Minimum Information Principle & Optimize Wording deterministically."""
    errors: list[str] = []
    for card in cards:
        cid = card.get("id", "?")
        q = str(card.get("question") or "").strip()
        # Exclude cloze syntax wrapper length `{{c1::...}}` when measuring fill prompts
        q_visible = re.sub(r"\{\{c\d+::([^:}]+)(?:::[^}]*)?\}\}", r"\1", q)
        if len(q_visible) > MAX_QUESTION_CHARS:
            errors.append(
                f"{cid}: 题干过长（{len(q_visible)} 字 > {MAX_QUESTION_CHARS} 字），违背最小信息原则；请删去背景叙述/括号定义，移到 notes。"
            )
        if card.get("type") == "choice":
            for i, opt in enumerate(str(card.get("options") or "").split("||"), start=1):
                if len(opt.strip()) > MAX_CHOICE_OPTION_CHARS:
                    errors.append(
                        f"{cid}: 选择题选项 {i} 过长（{len(opt.strip())} 字 > {MAX_CHOICE_OPTION_CHARS} 字）；长句对比请改用简短 qa/fill 卡。"
                    )
        if card.get("type") == "qa":
            ans = str(card.get("answer") or "").strip()
            if len(ans) > MAX_QA_ANSWER_CHARS:
                errors.append(
                    f"{cid}: QA 答案过长（{len(ans)} 字 > {MAX_QA_ANSWER_CHARS} 字）；请把核心结论压缩到 1 句话，展开解释放进 notes。"
                )
        extra_raw = card.get("extra")
        extra = json.loads(extra_raw) if isinstance(extra_raw, str) and extra_raw.strip() else (extra_raw if isinstance(extra_raw, dict) else {})
        for i, v in enumerate(extra.get("variants") or [], start=1):
            if len(str(v).strip()) > MAX_QUESTION_CHARS:
                errors.append(
                    f"{cid}: 变体 {i} 过长（{len(str(v).strip())} 字 > {MAX_QUESTION_CHARS} 字），请精简到 1-2 行。"
                )
    return errors


def build_agentic_card_prompt(
    ctx: dict[str, str],
    *,
    topic_dir: Path,
    draft_path: Path,
    validate_cmd: str,
    max_cards: int = 4,
) -> str:
    """Agentic card-authoring prompt grounded in Wozniak 20 Rules & rigorous-anki-card-authoring."""
    rigorous_skill = Path.home() / ".gemini" / "config" / "skills" / "rigorous-anki-card-authoring" / "SKILL.md"
    return (
        f"你是用户的「痛点驱动制卡 Agent」。请为主题「{ctx['term']}」（目录：`{topic_dir}`）"
        f"创作 **2 到 {max_cards} 张**高杠杆 Anki 痛点卡，并**直接写入文件** `{draft_path}`。\n\n"
        "工作步骤（必须用工具完成，不要只把 JSON 印在对话里）：\n"
        f"1. **先读规程与一手笔记**：先阅读 `{rigorous_skill}` 中的七大原则（重点：Context Independence、Minimum Information、Cloze Preference、Choice 质量），再读取 `{topic_dir}/state.md`、`{topic_dir}/README.md`（或 `dossier.md`）与 `git log --oneline -n 15`。\n"
        "2. **严格遵守制卡二十条（最小信息原则 + 精简措辞，违者校验直接报错）**：\n"
        "   - **极简题面**：正面 `question` 与每个 `variant` **理想 20–42 字（1–2 行，2 秒读完），硬上限 ≤ 65 字**；开头用紧凑域标签如 `[C99 restrict]` 锚定语境，**严禁往正面塞括号解释、名词定义或长段情景小作文**（所有背景解释与符号来历一律放背面 `notes`！）。\n"
        "   - **一卡一判断**：每张卡只测 1 个原子盲区，绝不把两个独立问题揉进同一题干。\n"
        "   - **默认优先简短 `qa` 或 `fill`（填空）**：只有极短标签辨析才用 `choice`，且单个选项 **硬上限 ≤ 28 字（单行扫完）**；`qa` 的 `answer` 压缩成 1 句话（≤ 75 字）。\n"
        "   - **反模式匹配**：每张 `qa`/`choice` 卡在 `extra.variants` 中写 1–2 个同样极简（≤ 65 字）的换角度问法。\n"
        "   - **解析放背面 `notes`**：用 2–4 句大白话讲清原理与符号来历，并标注 `[必然约束]` / `[维度取舍]` / `[具体实现]`。\n"
        "   - JSON 元素结构：`{\"id\", \"type\", \"question\", \"options\", \"answer\", \"notes\", \"extra\": {\"role\", \"subskill\", \"variants\": [...]}, \"tags\": [...]}`。\n"
        f"3. **落盘与自检**：把 JSON 数组写入 `{draft_path}`，然后执行校验命令：\n"
        f"   `{validate_cmd}`\n"
        "   若校验报格式或超长错误，必须当场精简改写并重新校验直到返回码为 0。\n"
        "4. 校验通过后，用 3 行中文汇报你写了哪几张卡以及各自对应哪个真实盲区。"
    )


def _extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    text = raw_text.strip()
    candidates = [text]
    for m in _JSON_BLOCK_RE.finditer(text):
        candidates.insert(0, m.group(1).strip())
    # Also try slicing outermost [...]
    first = text.find("[")
    last = text.rfind("]")
    if first != -1 and last > first:
        candidates.append(text[first : last + 1])

    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list) and all(isinstance(x, dict) for x in data):
            return data
        if isinstance(data, dict) and isinstance(data.get("cards"), list):
            return [x for x in data["cards"] if isinstance(x, dict)]
    raise ValueError("无法从模型输出中解析合法的卡片 JSON 数组。")


def _clean_tag(tag: str) -> str:
    cleaned = re.sub(r"\s+", "_", str(tag).strip())
    return cleaned


def parse_and_validate_cards(
    raw_text_or_items: str | list[dict[str, Any]],
    *,
    slug: str,
    topic_repo: str,
    mn_link: str = "",
) -> list[dict[str, Any]]:
    items = (
        _extract_json_array(raw_text_or_items)
        if isinstance(raw_text_or_items, str)
        else list(raw_text_or_items)
    )
    if not items:
        raise ValueError("卡片列表为空。")

    prefix = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "-", slug).strip("-") or "CARD"
    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []

    for idx, item in enumerate(items, start=1):
        card_id = str(item.get("id") or f"{prefix}-{idx:02d}").strip()
        if not card_id or card_id in seen_ids:
            card_id = f"{prefix}-{idx:02d}"
        seen_ids.add(card_id)

        raw_type = str(item.get("type") or "qa").strip().lower()
        if raw_type not in {"choice", "qa", "fill", "occlusion", "mindmap"}:
            raw_type = "qa"

        question = str(item.get("question") or "").strip()
        if not question:
            raise ValueError(f"卡片 {card_id} 缺少 question。")

        raw_options = item.get("options", "")
        if isinstance(raw_options, list):
            options_str = "||".join(str(o).strip() for o in raw_options if str(o).strip())
        else:
            options_str = str(raw_options or "").strip()
        if raw_type == "choice" and len([o for o in options_str.split("||") if o.strip()]) < 2:
            raise ValueError(f"选择题卡片 {card_id} 至少需要 2 个选项。")

        answer = str(item.get("answer") or "").strip()
        if not answer and raw_type != "qa":
            raise ValueError(f"卡片 {card_id} 缺少 answer。")

        notes = str(item.get("notes") or "").strip()

        raw_extra = item.get("extra")
        if isinstance(raw_extra, str) and raw_extra.strip():
            try:
                extra_dict = json.loads(raw_extra)
            except json.JSONDecodeError:
                extra_dict = {}
        elif isinstance(raw_extra, dict):
            extra_dict = dict(raw_extra)
        else:
            extra_dict = {}
        if not isinstance(extra_dict, dict):
            extra_dict = {}

        extra_dict.setdefault("topic_repo", topic_repo)
        if extra_dict.get("role") not in {"pain_point", "salience"}:
            extra_dict["role"] = "pain_point"
        if mn_link and not extra_dict.get("mn_link"):
            extra_dict["mn_link"] = mn_link
        if isinstance(extra_dict.get("variants"), list):
            extra_dict["variants"] = [
                str(v).strip()
                for v in extra_dict["variants"]
                if isinstance(v, str) and str(v).strip() and str(v).strip() != question
            ]

        extra_str = json.dumps(extra_dict, ensure_ascii=False)

        raw_tags = item.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = raw_tags.split()
        tags = [_clean_tag(t) for t in raw_tags if _clean_tag(t)]
        for base_tag in ("dual-track", f"topic::{_clean_tag(slug)}"):
            if base_tag not in tags:
                tags.append(base_tag)

        validated.append(
            {
                "id": card_id,
                "type": raw_type,
                "question": question,
                "options": options_str,
                "answer": answer,
                "notes": notes,
                "extra": extra_str,
                "audio": str(item.get("audio") or ""),
                "occlusion_image": str(item.get("occlusion_image") or ""),
                "tags": tags,
            }
        )
    return validated


def draft_cards_with_agy(
    topic_dir: Path,
    *,
    slug: str | None = None,
    model: str = agy_runner.DEFAULT_HEAVY_MODEL,
    max_cards: int = 4,
    learn_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Run an agentic card-authoring pass via `agy` (reads repo, writes & self-validates cards-draft.json)."""
    ctx = load_topic_context(topic_dir, slug=slug, learn_dir=learn_dir)
    out = topic_dir / "cards-draft.json"
    pre_mtime = out.stat().st_mtime_ns if out.is_file() else 0
    project_dir = Path(__file__).resolve().parent
    venv_py = project_dir / ".venv" / "bin" / "python"
    py_exe = str(venv_py) if venv_py.is_file() else "python3"
    validate_cmd = f"{py_exe} {project_dir / 'dual_track.py'} validate-cards {out} --slug {ctx['slug']}"

    prompt = build_agentic_card_prompt(
        ctx,
        topic_dir=topic_dir,
        draft_path=out,
        validate_cmd=validate_cmd,
        max_cards=max_cards,
    )
    add_dirs = [
        topic_dir,
        project_dir,
        Path.home() / "books_md",
        Path.home() / ".gemini" / "config" / "skills",
    ]
    res = agy_runner.run_agy_headless(
        prompt,
        model=model,
        cwd=topic_dir,
        add_dirs=add_dirs,
        timeout_seconds=240,
    )

    # Prefer the file written & self-validated by the agent; fallback to stdout JSON if agent printed it
    raw_source: str
    if out.is_file() and out.stat().st_mtime_ns != pre_mtime:
        raw_source = out.read_text(encoding="utf-8")
    else:
        raw_source = str(res.get("response") or "")

    cards = parse_and_validate_cards(
        raw_source,
        slug=ctx["slug"],
        topic_repo=ctx["topic_repo"],
        mn_link=ctx["mn_link"],
    )
    out.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf-8")
    return cards


def load_template_assets(template_dir: Path | None = None) -> dict[str, str]:
    tdir = Path(template_dir or DEFAULT_TEMPLATE_DIR).expanduser().resolve()
    front = tdir / "front.html"
    back = tdir / "back.html"
    css = tdir / "styles.css"
    for p in (front, back, css):
        if not p.is_file():
            raise FileNotFoundError(f"缺少模板文件：{p}（请先在 anki-open-template 运行 npm run build）")
    return {
        "front": front.read_text(encoding="utf-8"),
        "back": back.read_text(encoding="utf-8"),
        "css": css.read_text(encoding="utf-8"),
    }


def _escape_plain_field(value: str) -> str:
    return html.escape(str(value), quote=False)


# ── Anki-Connect Integration ─────────────────────────────────────────────────


def anki_connect_invoke(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    url: str = DEFAULT_ANKI_CONNECT_URL,
    timeout: float = 4.0,
) -> Any:
    payload = json.dumps(
        {"action": action, "version": 6, "params": params or {}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectionError(f"无法连接 Anki-Connect ({url})：{exc}") from exc
    if body.get("error"):
        raise RuntimeError(f"Anki-Connect `{action}` 错误：{body['error']}")
    return body.get("result")


def is_anki_connect_alive(*, url: str = DEFAULT_ANKI_CONNECT_URL) -> bool:
    try:
        ver = anki_connect_invoke("version", url=url, timeout=1.5)
        return isinstance(ver, int) and ver >= 6
    except Exception:
        return False


def sync_template_to_anki(
    *,
    template_dir: Path | None = None,
    model_name: str | None = None,
    url: str = DEFAULT_ANKI_CONNECT_URL,
) -> dict[str, Any]:
    """Push the latest built anki-open-template HTML/CSS into Anki Desktop via Anki-Connect."""
    assets = load_template_assets(template_dir)
    existing_models = anki_connect_invoke("modelNames", url=url) or []

    target_model = model_name
    if not target_model:
        for candidate in PREFERRED_MODEL_NAMES:
            if candidate in existing_models:
                target_model = candidate
                break
        if not target_model:
            target_model = PREFERRED_MODEL_NAMES[0]

    if target_model not in existing_models:
        anki_connect_invoke(
            "createModel",
            {
                "modelName": target_model,
                "inOrderFields": list(NOTE_FIELDS),
                "css": assets["css"],
                "cardTemplates": [
                    {
                        "Name": DEFAULT_TEMPLATE_NAME,
                        "Front": assets["front"],
                        "Back": assets["back"],
                    }
                ],
            },
            url=url,
        )
        return {"model": target_model, "action": "created", "template": DEFAULT_TEMPLATE_NAME}

    templates = anki_connect_invoke("modelTemplates", {"modelName": target_model}, url=url) or {}
    card_name = next(iter(templates.keys()), DEFAULT_TEMPLATE_NAME)
    anki_connect_invoke(
        "updateModelTemplates",
        {
            "model": {
                "name": target_model,
                "templates": {
                    card_name: {
                        "Front": assets["front"],
                        "Back": assets["back"],
                    }
                },
            }
        },
        url=url,
    )
    anki_connect_invoke(
        "updateModelStyling",
        {"model": {"name": target_model, "css": assets["css"]}},
        url=url,
    )
    return {"model": target_model, "action": "updated", "template": card_name}


def push_cards_via_anki_connect(
    cards: list[dict[str, Any]],
    *,
    deck_name: str,
    sync_template: bool = True,
    template_dir: Path | None = None,
    model_name: str | None = None,
    url: str = DEFAULT_ANKI_CONNECT_URL,
) -> dict[str, Any]:
    anki_connect_invoke("createDeck", {"deck": deck_name}, url=url)
    sync_info = None
    resolved_model = model_name
    if sync_template:
        sync_info = sync_template_to_anki(
            template_dir=template_dir, model_name=model_name, url=url
        )
        resolved_model = sync_info["model"]
    elif not resolved_model:
        existing_models = anki_connect_invoke("modelNames", url=url) or []
        resolved_model = next(
            (m for m in PREFERRED_MODEL_NAMES if m in existing_models),
            PREFERRED_MODEL_NAMES[0],
        )

    notes_payload = []
    for card in cards:
        fields = {field: _escape_plain_field(card.get(field, "")) for field in NOTE_FIELDS}
        notes_payload.append(
            {
                "deckName": deck_name,
                "modelName": resolved_model,
                "fields": fields,
                "options": {"allowDuplicate": False, "duplicateScope": "deck"},
                "tags": list(card.get("tags") or []),
            }
        )

    note_ids = anki_connect_invoke("addNotes", {"notes": notes_payload}, url=url)
    added = sum(1 for nid in (note_ids or []) if nid is not None)
    skipped = len(cards) - added
    return {
        "backend": "anki-connect",
        "deck": deck_name,
        "model": resolved_model,
        "added": added,
        "skipped": skipped,
        "note_ids": note_ids,
        "template_sync": sync_info,
    }


# ── Local Auto-Import Outbox (drained by dual_track_portal on Anki open) ────


def enqueue_cards_to_outbox(
    cards: list[dict[str, Any]],
    *,
    deck_name: str,
    slug: str,
    outbox_dir: Path | None = None,
) -> dict[str, Any]:
    """Write cards to `~/learn/_anki_outbox/pending/` for zero-click import next time Anki opens."""
    base = Path(outbox_dir or DEFAULT_OUTBOX_DIR).expanduser().resolve()
    pending_dir = base / "pending"
    pending_dir.mkdir(parents=True, exist_ok=True)
    safe_slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", slug).strip("-") or "cards"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = pending_dir / f"{safe_slug}-{ts}.json"
    envelope = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "slug": slug,
        "deck": deck_name,
        "cards": cards,
    }
    tmp_path = out_path.with_suffix(".json.part")
    tmp_path.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(out_path)
    return {
        "backend": "outbox",
        "deck": deck_name,
        "count": len(cards),
        "output": str(out_path),
    }


# ── Offline .apkg Export ─────────────────────────────────────────────────────


def _stable_deck_id(deck_name: str) -> int:
    digest = hashlib.sha256(deck_name.encode("utf-8")).digest()
    return 1_000_000_000 + (int.from_bytes(digest[:4], "big") % 1_000_000_000)


def export_cards_apkg(
    cards: list[dict[str, Any]],
    *,
    deck_name: str,
    output_path: Path,
    template_dir: Path | None = None,
) -> dict[str, Any]:
    import genanki

    assets = load_template_assets(template_dir)
    model = genanki.Model(
        ANKI_MODEL_ID,
        PREFERRED_MODEL_NAMES[0],
        fields=[{"name": name} for name in NOTE_FIELDS],
        templates=[
            {
                "name": DEFAULT_TEMPLATE_NAME,
                "qfmt": assets["front"],
                "afmt": assets["back"],
            }
        ],
        css=assets["css"],
    )
    deck_id = _stable_deck_id(deck_name)
    deck = genanki.Deck(deck_id, deck_name)
    for card in cards:
        fields = [_escape_plain_field(card.get(name, "")) for name in NOTE_FIELDS]
        note = genanki.Note(
            model=model,
            fields=fields,
            tags=list(card.get("tags") or []),
            guid=genanki.guid_for(str(deck_id), card["id"]),
        )
        deck.add_note(note)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    genanki.Package(deck).write_to_file(str(output_path))
    return {
        "backend": "apkg",
        "deck": deck_name,
        "deck_id": deck_id,
        "count": len(cards),
        "output": str(output_path),
    }


def format_cards_preview(cards: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for idx, card in enumerate(cards, start=1):
        extra = json.loads(card["extra"]) if card.get("extra") else {}
        role = extra.get("role", "pain_point")
        variants = extra.get("variants") or []
        lines.append(f"[{idx}] #{card['id']} ({card['type']} · {role})")
        lines.append(f"  Q: {card['question']}")
        if variants:
            lines.append(f"  变体({len(variants)}): {' / '.join(variants)}")
        if card.get("options"):
            opts = [f"{chr(65 + i)}. {opt}" for i, opt in enumerate(card["options"].split("||"))]
            lines.append(f"  选项: {' | '.join(opts)}")
        lines.append(f"  A: {card['answer']}")
        if card.get("notes"):
            lines.append(f"  注: {card['notes']}")
        lines.append("")
    return "\n".join(lines).rstrip()
