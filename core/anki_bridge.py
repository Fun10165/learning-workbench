"""Pain-driven & tiered consolidation Anki card drafting, Anki-Connect sync, and offline .apkg export.

Design rules:
- Two-tier priority so important-but-shaky concepts are covered without review overload:
  - P0 (`blocks` / hard pain points) -> atomic `qa` / single-cloze `fill` in `Dual-Track::<topic>`.
  - P1 (`fuzzy` / shaky clusters) -> 2-4 related points packed into 1 linked `mindmap` cloze or
    causal-chain `fill` card in `Dual-Track::巩固::<topic>` (low-burden preset).
- Strictly follow `anki-open-template`'s 9-field schema (`id, type, question, options, answer, notes, extra, audio, occlusion_image`).
- Embed umbilical metadata (`topic_repo`, `role`, `priority`, `tier`, `variants`, optional `mn_link` / `mindmap`) inside `extra` JSON.
- Push live via Anki-Connect (and sync latest template HTML/CSS) when Anki Desktop is open;
  queue to local outbox or export `.apkg` when Anki is closed.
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
_CLOZE_RE = re.compile(r"\{\{c\d+::([^:}]+)(?:::[^}]*)?\}\}")
CONSOLIDATION_SUBDECK = "巩固"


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
    practice_log = (
        (resolved / "practice-log.md").read_text(encoding="utf-8", errors="ignore").strip()[-2500:]
        if (resolved / "practice-log.md").is_file()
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
        "fuzzy": _extract_state_section(state_md, "fuzzy"),
        "terms": _extract_state_section(state_md, "terms"),
        "practice_log": practice_log,
        "layer": _extract_state_section(state_md, "layer"),
        "draft_md": draft_md[:8000],
        "git_log": git_log,
        "clarify_commits": clarify_commits,
        "mn_link": mn_link,
    }


MAX_QUESTION_CHARS = 65
MAX_CHAINED_FILL_CHARS = 95
MAX_CHOICE_OPTION_CHARS = 28
MAX_QA_ANSWER_CHARS = 75
MAX_MINDMAP_NODES = 10
MAX_MINDMAP_NODE_CHARS = 48


def _strip_cloze(text: str) -> str:
    return _CLOZE_RE.sub(r"\1", text)


def _count_clozes(text: str) -> int:
    return len(_CLOZE_RE.findall(text))


def _parse_extra_dict(card: dict[str, Any]) -> dict[str, Any]:
    raw = card.get("extra")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def card_priority(card: dict[str, Any]) -> str:
    """Return normalized priority (`'p0'` or `'p1'`) for a validated or raw card."""
    extra = _parse_extra_dict(card)
    raw = str(card.get("priority") or extra.get("priority") or "").strip().lower()
    if raw in {"p1", "low", "fuzzy", "consolidation"}:
        return "p1"
    if raw in {"p0", "high", "block", "pain_point"}:
        return "p0"
    if str(extra.get("tier") or "").strip().lower() == "fuzzy":
        return "p1"
    if str(extra.get("role") or "").strip().lower() == "consolidation":
        return "p1"
    tags = card.get("tags") or []
    if isinstance(tags, list) and "priority::p1" in tags:
        return "p1"
    return "p0"


def consolidation_deck_name(base_deck_name: str, *, explicit_deck: bool = False) -> str:
    """Route P1 consolidation cards into `Dual-Track::巩固::<topic>` (or `<custom>::巩固`)."""
    base = base_deck_name.strip() or "Dual-Track"
    if (
        not explicit_deck
        and base.startswith("Dual-Track::")
        and not base.startswith(f"Dual-Track::{CONSOLIDATION_SUBDECK}::")
    ):
        suffix = base[len("Dual-Track::") :]
        return f"Dual-Track::{CONSOLIDATION_SUBDECK}::{suffix}"
    if base.endswith(f"::{CONSOLIDATION_SUBDECK}"):
        return base
    return f"{base}::{CONSOLIDATION_SUBDECK}"


def split_cards_by_deck(
    cards: list[dict[str, Any]],
    base_deck_name: str,
    *,
    explicit_deck: bool = False,
) -> list[tuple[str, str, list[dict[str, Any]]]]:
    """Split cards into `(priority, target_deck, subset)` groups preserving order."""
    p0_cards = [c for c in cards if card_priority(c) != "p1"]
    p1_cards = [c for c in cards if card_priority(c) == "p1"]
    groups: list[tuple[str, str, list[dict[str, Any]]]] = []
    if p0_cards:
        groups.append(("p0", base_deck_name, p0_cards))
    if p1_cards:
        groups.append(("p1", consolidation_deck_name(base_deck_name, explicit_deck=explicit_deck), p1_cards))
    return groups


def _validate_mindmap_nodes(nodes: Any, card_id: str, *, depth: int = 0) -> list[dict[str, Any]]:
    if depth > 8:
        raise ValueError(f"思维导图卡片 {card_id} 层级过深（> 8 层）。")
    if not isinstance(nodes, list) or (depth == 0 and not nodes):
        raise ValueError(f"思维导图卡片 {card_id} 需要在 extra.mindmap 中提供非空节点数组。")
    normalized: list[dict[str, Any]] = []
    for raw_node in nodes:
        if not isinstance(raw_node, dict):
            raise ValueError(f"思维导图卡片 {card_id} 的节点必须是对象（含 text 字段）。")
        text = str(raw_node.get("text") or "").strip()
        if not text:
            raise ValueError(f"思维导图卡片 {card_id} 存在空文本节点。")
        node_out: dict[str, Any] = {"text": text}
        children = raw_node.get("children")
        if children is not None:
            if not isinstance(children, list):
                raise ValueError(f"思维导图卡片 {card_id} 的 children 必须是数组。")
            if children:
                node_out["children"] = _validate_mindmap_nodes(children, card_id, depth=depth + 1)
        normalized.append(node_out)
    return normalized


def _walk_mindmap_texts(nodes: Any, out: list[str] | None = None, *, depth: int = 0) -> list[str]:
    acc = out if out is not None else []
    if depth > 12 or not isinstance(nodes, list):
        return acc
    for node in nodes:
        if not isinstance(node, dict):
            continue
        acc.append(str(node.get("text") or "").strip())
        if isinstance(node.get("children"), list):
            _walk_mindmap_texts(node["children"], acc, depth=depth + 1)
    return acc


def lint_card_conciseness(cards: list[dict[str, Any]]) -> list[str]:
    """Enforce Wozniak Minimum Information Principle & compact linked-card guardrails."""
    errors: list[str] = []
    for card in cards:
        cid = card.get("id", "?")
        ctype = card.get("type")
        prio = card_priority(card)
        q = str(card.get("question") or "").strip()
        q_visible = _strip_cloze(q)
        max_q = (
            MAX_CHAINED_FILL_CHARS
            if (ctype == "fill" and prio == "p1" and _count_clozes(q) >= 2)
            else MAX_QUESTION_CHARS
        )
        if len(q_visible) > max_q:
            errors.append(
                f"{cid}: 题干过长（{len(q_visible)} 字 > {max_q} 字），违背最小信息原则；请删去背景叙述/括号定义，移到 notes。"
            )
        if ctype == "choice":
            for i, opt in enumerate(str(card.get("options") or "").split("||"), start=1):
                if len(opt.strip()) > MAX_CHOICE_OPTION_CHARS:
                    errors.append(
                        f"{cid}: 选择题选项 {i} 过长（{len(opt.strip())} 字 > {MAX_CHOICE_OPTION_CHARS} 字）；长句对比请改用简短 qa/fill 卡。"
                    )
        if ctype == "qa":
            ans = str(card.get("answer") or "").strip()
            if len(ans) > MAX_QA_ANSWER_CHARS:
                errors.append(
                    f"{cid}: QA 答案过长（{len(ans)} 字 > {MAX_QA_ANSWER_CHARS} 字）；请把核心结论压缩到 1 句话，展开解释放进 notes。"
                )
        extra = _parse_extra_dict(card)
        if ctype == "mindmap":
            node_texts = _walk_mindmap_texts(extra.get("mindmap"))
            if len(node_texts) > MAX_MINDMAP_NODES:
                errors.append(
                    f"{cid}: 思维导图节点过多（{len(node_texts)} 个 > {MAX_MINDMAP_NODES} 个）；串联卡请控制在 2–4 个紧密关联点以内。"
                )
            cloze_total = 0
            for i, txt in enumerate(node_texts, start=1):
                cloze_total += _count_clozes(txt)
                vis = _strip_cloze(txt)
                if len(vis) > MAX_MINDMAP_NODE_CHARS:
                    errors.append(
                        f"{cid}: 导图节点 {i} 过长（{len(vis)} 字 > {MAX_MINDMAP_NODE_CHARS} 字），请精简为短语。"
                    )
            if cloze_total == 0:
                errors.append(
                    f"{cid}: 思维导图卡至少需要 1 处 `{{{{c1::...}}}}` 节点挖空，避免复习变成纯被动阅读。"
                )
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
    max_cards: int = 6,
) -> str:
    """Agentic card-authoring prompt supporting P0 atomic blocks & P1 linked consolidation cards."""
    rigorous_skill = Path.home() / ".gemini" / "config" / "skills" / "rigorous-anki-card-authoring" / "SKILL.md"
    terms_hint = (
        f"\n   - **本主题已记录的校准术语**（优先覆盖）：{ctx['terms']}"
        if ctx.get("terms")
        else ""
    )
    practice_hint = (
        f"\n   - **本主题已有刻意练习复盘 `{topic_dir}/practice-log.md`**（优先抽取其中错过的异常线索、遗忘前提与反转边界制成 P0 线索卡/原子卡；纯操作手感步骤不要硬制卡）。"
        if ctx.get("practice_log")
        else ""
    )
    return (
        f"你是用户的「分级痛点与串联制卡 Agent」。请为主题「{ctx['term']}」（目录：`{topic_dir}`）"
        f"创作 **1 到 {max_cards} 张**分级 Anki 卡片，并**直接写入文件** `{draft_path}`。\n\n"
        "工作步骤（必须用工具完成，不要只把 JSON 印在对话里）：\n"
        f"1. **先读规程与一手笔记**：先阅读 `{rigorous_skill}` 中的七大原则（重点：Context Independence、Minimum Information、Cloze Preference、Choice 质量），再读取 `{topic_dir}/state.md`、`{topic_dir}/README.md`（或 `dossier.md` / `light-log.md` / `practice-log.md`）与 `git log --oneline -n 15`。\n"
        "2. **两档分级制卡（含原型期术语校准，避免只收彻底遗忘的点，同时不爆牌组负担）**：\n"
        "   - **P0 硬卡点与关键术语辨析（`blocks` / 易混 `terms` → 自动路由到主牌组 `Dual-Track::<主题>`）**：\n"
        f"     - 适用：真实卡壳、直觉猜错、核心前提记混的高价值盲区，以及原型讨论中会造成实质歧义的关键术语辨析（如「改晶振频率 vs 位同步相位校准」）。{practice_hint}\n"
        "     - 形式：一卡一判断，默认极简 `qa` 或单空 `fill`；`question` 与每个 `variant` 理想 20–42 字（硬上限 ≤ 65 字），`qa` 的 `answer` ≤ 75 字；严禁往正面塞括号解释或长段背景（展开原理解析放 `notes`）。\n"
        "     - 字段：`extra` 中写 `\"priority\": \"p0\", \"tier\": \"block\", \"role\": \"pain_point\"`（术语辨析可写 `\"role\": \"terminology\"`），`qa`/`choice` 附 1–2 个换角度 `variants`。\n"
        "   - **P1 半生不熟·串联巩固与标准术语集群（`fuzzy` / `terms` → 自动路由到低负荷牌组 `Dual-Track::巩固::<主题>`）**：\n"
        f"     - 适用：听懂了但还不够熟、容易模糊的点，以及原型搭建期集中校准出的一组「自然说法 ↔ 领域标准术语」（语言与标准术语非常适合 Anki 复习）。{terms_hint}\n"
        "     - 形式：**优先把 2–4 个有内在逻辑关系的点串成 1 张串联卡**（不要拆成 4 张零碎小卡）：\n"
        "       1) **`mindmap` 挖空卡**（树状框架/对比聚类首选）：`type: \"mindmap\"`，`question` 为紧凑锚点标题（≤ 65 字），`answer: \"\"`，在 `extra.mindmap` 中给 1 棵 ≤ 10 节点的小树（单节点 ≤ 48 字）并在关键槽位放 `{{c1::...}}` / `{{c2::...}}` 挖空。\n"
        "          示例：`{\"id\":\"XX-P1-01\",\"type\":\"mindmap\",\"question\":\"[主题] 补全这条核心结构树\",\"options\":\"\",\"answer\":\"\",\"notes\":\"用 2 句大白话写清因果与设计取舍。\",\"extra\":{\"priority\":\"p1\",\"tier\":\"fuzzy\",\"role\":\"consolidation\",\"mindmap\":[{\"text\":\"根节点\",\"children\":[{\"text\":\"分支1：{{c1::关键结论}}\"},{\"text\":\"分支2：{{c2::对应边界}}\"}]}]}}`\n"
        "       2) **链式多空 `fill` 卡**（线性因果/推导链首选）：`type: \"fill\"`，在一句紧凑因果链（≤ 95 可见字）里串 2–3 个 `{{c1::...}}`/`{{c2::...}}` 挖空，`answer` 用 `||` 连接各空答案，`extra` 写 `\"priority\": \"p1\", \"tier\": \"fuzzy\", \"role\": \"consolidation\"`。\n"
        "   - **通用纪律**：背面 `notes` 用 2–4 句正常大白话讲清原理与取舍边界（不要套方括号标签、不用比喻式术语、不用「不是……而是……」句式）；选择题 `choice` 仅用于极短标签辨析且单选项 ≤ 28 字。\n"
        f"3. **落盘与自检**：把 JSON 数组写入 `{draft_path}`，然后执行校验命令：\n"
        f"   `{validate_cmd}`\n"
        "   若校验报格式或超长错误，必须当场精简改写并重新校验直到返回码为 0。\n"
        "4. 校验通过后，用 3–5 行中文按 `[P0]` / `[P1·串联]` 汇报你写了哪几张卡以及各自覆盖哪些点。"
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
        if not answer and raw_type not in {"qa", "mindmap"}:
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

        if raw_type == "mindmap":
            extra_dict["mindmap"] = _validate_mindmap_nodes(extra_dict.get("mindmap"), card_id)

        raw_prio = str(item.get("priority") or extra_dict.get("priority") or "").strip().lower()
        if raw_prio in {"p1", "low", "fuzzy", "consolidation"}:
            priority = "p1"
        elif raw_prio in {"p0", "high", "block", "pain_point"}:
            priority = "p0"
        elif (
            str(extra_dict.get("tier") or "").strip().lower() == "fuzzy"
            or str(extra_dict.get("role") or "").strip().lower() == "consolidation"
        ):
            priority = "p1"
        else:
            priority = "p0"

        tier = "fuzzy" if priority == "p1" else "block"
        extra_dict.setdefault("topic_repo", topic_repo)
        extra_dict["priority"] = priority
        extra_dict["tier"] = tier
        if extra_dict.get("role") not in {"pain_point", "salience", "consolidation"}:
            extra_dict["role"] = "consolidation" if priority == "p1" else "pain_point"
        if mn_link and not extra_dict.get("mn_link"):
            extra_dict["mn_link"] = mn_link
        if isinstance(extra_dict.get("variants"), list):
            extra_dict["variants"] = [
                str(v).strip()
                for v in extra_dict["variants"]
                if isinstance(v, str) and str(v).strip() and str(v).strip() != question
            ]

        is_linked = (
            raw_type == "mindmap"
            or (raw_type == "fill" and _count_clozes(question) >= 2)
            or bool(extra_dict.get("chain"))
        )

        extra_str = json.dumps(extra_dict, ensure_ascii=False)

        raw_tags = item.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = raw_tags.split()
        tags = [_clean_tag(t) for t in raw_tags if _clean_tag(t)]
        auto_tags = [
            "dual-track",
            f"topic::{_clean_tag(slug)}",
            f"priority::{priority}",
            f"tier::{tier}",
        ]
        if is_linked:
            auto_tags.append("linked")
        for base_tag in auto_tags:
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
    max_cards: int = 6,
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


def push_cards_by_priority_via_anki_connect(
    cards: list[dict[str, Any]],
    *,
    base_deck_name: str,
    explicit_deck: bool = False,
    sync_template: bool = True,
    template_dir: Path | None = None,
    model_name: str | None = None,
    url: str = DEFAULT_ANKI_CONNECT_URL,
) -> dict[str, Any]:
    """Push cards split across P0 (`Dual-Track::<topic>`) and P1 (`Dual-Track::巩固::<topic>`)."""
    groups = split_cards_by_deck(cards, base_deck_name, explicit_deck=explicit_deck)
    deck_results: list[dict[str, Any]] = []
    total_added = 0
    total_skipped = 0
    resolved_model = model_name
    sync_info = None
    for idx, (prio, target_deck, subset) in enumerate(groups):
        res = push_cards_via_anki_connect(
            subset,
            deck_name=target_deck,
            sync_template=(sync_template and idx == 0),
            template_dir=template_dir,
            model_name=resolved_model,
            url=url,
        )
        resolved_model = res["model"]
        if idx == 0:
            sync_info = res["template_sync"]
        total_added += int(res["added"])
        total_skipped += int(res["skipped"])
        deck_results.append(
            {
                "priority": prio,
                "deck": target_deck,
                "added": res["added"],
                "skipped": res["skipped"],
                "count": len(subset),
            }
        )
    return {
        "backend": "anki-connect",
        "deck": base_deck_name,
        "decks": deck_results,
        "model": resolved_model,
        "added": total_added,
        "skipped": total_skipped,
        "template_sync": sync_info,
    }


# ── Local Auto-Import Outbox (drained by dual_track_portal on Anki open) ────


def enqueue_cards_to_outbox(
    cards: list[dict[str, Any]],
    *,
    deck_name: str,
    slug: str,
    outbox_dir: Path | None = None,
    filename_suffix: str = "",
) -> dict[str, Any]:
    """Write cards to `~/learn/_anki_outbox/pending/` for zero-click import next time Anki opens."""
    base = Path(outbox_dir or DEFAULT_OUTBOX_DIR).expanduser().resolve()
    pending_dir = base / "pending"
    pending_dir.mkdir(parents=True, exist_ok=True)
    safe_slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", slug).strip("-") or "cards"
    safe_suffix = re.sub(r"[^\w-]+", "-", filename_suffix).strip("-")
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"{safe_slug}-{safe_suffix}-{ts}" if safe_suffix else f"{safe_slug}-{ts}"
    out_path = pending_dir / f"{stem}.json"
    counter = 2
    while out_path.exists():
        out_path = pending_dir / f"{stem}-{counter}.json"
        counter += 1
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


def enqueue_cards_by_priority_to_outbox(
    cards: list[dict[str, Any]],
    *,
    base_deck_name: str,
    slug: str,
    explicit_deck: bool = False,
    outbox_dir: Path | None = None,
) -> dict[str, Any]:
    """Enqueue P0 and P1 cards as separate non-colliding outbox envelopes by deck."""
    groups = split_cards_by_deck(cards, base_deck_name, explicit_deck=explicit_deck)
    deck_results: list[dict[str, Any]] = []
    outputs: list[str] = []
    for prio, target_deck, subset in groups:
        res = enqueue_cards_to_outbox(
            subset,
            deck_name=target_deck,
            slug=slug,
            outbox_dir=outbox_dir,
            filename_suffix=prio if len(groups) > 1 or prio == "p1" else "",
        )
        outputs.append(res["output"])
        deck_results.append(
            {
                "priority": prio,
                "deck": target_deck,
                "count": res["count"],
                "output": res["output"],
            }
        )
    return {
        "backend": "outbox",
        "deck": base_deck_name,
        "decks": deck_results,
        "count": len(cards),
        "output": outputs[0] if len(outputs) == 1 else "",
        "outputs": outputs,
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
    split_by_priority: bool = False,
    explicit_deck: bool = False,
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
    groups = (
        split_cards_by_deck(cards, deck_name, explicit_deck=explicit_deck)
        if split_by_priority
        else [("all", deck_name, cards)]
    )
    decks: list[Any] = []
    deck_summaries: list[dict[str, Any]] = []
    for prio, target_deck, subset in groups:
        did = _stable_deck_id(target_deck)
        deck = genanki.Deck(did, target_deck)
        for card in subset:
            fields = [_escape_plain_field(card.get(name, "")) for name in NOTE_FIELDS]
            note = genanki.Note(
                model=model,
                fields=fields,
                tags=list(card.get("tags") or []),
                guid=genanki.guid_for(str(did), card["id"]),
            )
            deck.add_note(note)
        decks.append(deck)
        deck_summaries.append({"priority": prio, "deck": target_deck, "deck_id": did, "count": len(subset)})

    output_path.parent.mkdir(parents=True, exist_ok=True)
    genanki.Package(decks if len(decks) > 1 else decks[0]).write_to_file(str(output_path))
    return {
        "backend": "apkg",
        "deck": deck_summaries[0]["deck"] if deck_summaries else deck_name,
        "deck_id": deck_summaries[0]["deck_id"] if deck_summaries else _stable_deck_id(deck_name),
        "decks": deck_summaries,
        "count": len(cards),
        "output": str(output_path),
    }


def _format_mindmap_lines(nodes: Any, indent: int = 2) -> list[str]:
    lines: list[str] = []
    if not isinstance(nodes, list):
        return lines
    prefix = " " * indent
    for node in nodes:
        if not isinstance(node, dict):
            continue
        lines.append(f"{prefix}- {str(node.get('text') or '').strip()}")
        children = node.get("children")
        if isinstance(children, list) and children:
            lines.extend(_format_mindmap_lines(children, indent=indent + 2))
    return lines


def format_cards_preview(cards: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for idx, card in enumerate(cards, start=1):
        extra = _parse_extra_dict(card)
        prio = card_priority(card)
        prio_badge = "P1·巩固" if prio == "p1" else "P0·主牌组"
        is_linked = "linked" in (card.get("tags") or []) or card.get("type") == "mindmap"
        if is_linked:
            prio_badge += "·串联"
        role = extra.get("role", "pain_point")
        variants = extra.get("variants") or []
        lines.append(f"[{idx}] [{prio_badge}] #{card['id']} ({card['type']} · {role})")
        lines.append(f"  Q: {card['question']}")
        if variants:
            lines.append(f"  变体({len(variants)}): {' / '.join(variants)}")
        if card.get("options"):
            opts = [f"{chr(65 + i)}. {opt}" for i, opt in enumerate(card["options"].split("||"))]
            lines.append(f"  选项: {' | '.join(opts)}")
        if card.get("type") == "mindmap" and extra.get("mindmap"):
            lines.append("  导图:")
            lines.extend(_format_mindmap_lines(extra["mindmap"], indent=4))
        elif card.get("answer"):
            lines.append(f"  A: {card['answer']}")
        if card.get("notes"):
            lines.append(f"  注: {card['notes']}")
        lines.append("")
    return "\n".join(lines).rstrip()
