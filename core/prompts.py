"""Prompt builders for Light Track (Gemini 4 Hydrogen) and Heavy Track (Gemini 4 Neon)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _format_sources_compact(sources: dict[str, Any]) -> str:
    lines: list[str] = []
    book_hits = sources.get("book_hits") or []
    if book_hits:
        lines.append("【本地书库命中】")
        for hit in book_hits[:4]:
            loc = f"p.{hit['page_no']}" if hit.get("has_content_list") else f"sec.{hit['page_no']}"
            heading = f" ({hit['heading']})" if hit.get("heading") else ""
            lines.append(
                f"- `{hit['book_id']}`《{hit['title']}》{loc}{heading}: {hit['snippet'][:180]}"
            )
    repos = sources.get("learn_repos") or []
    if repos:
        lines.append("【已有 ~/learn/ 相关仓库】")
        for r in repos[:3]:
            lines.append(
                f"- `{r['repo']}` (headings: {', '.join(r.get('headings', [])[:4])})"
            )
    return "\n".join(lines) if lines else "（本地书库与 ~/learn/ 暂无直接命中）"


def _format_steering(events: list[dict[str, Any]]) -> str:
    if not events:
        return "（用户尚未给出额外纠偏，按默认学习画像组织）"
    return "\n".join(f"- [{e.get('kind', 'feedback')}] {e.get('text', '')}" for e in events)


def build_light_initial_prompt(
    term: str,
    context: dict[str, Any],
    capture_info: dict[str, Any],
    sources: dict[str, Any],
    profile: str,
) -> str:
    ctx_parts = [
        f"来源应用={context.get('app') or '未知'}",
        f"窗口/标题={context.get('title') or '未知'}",
    ]
    if context.get("url"):
        ctx_parts.append(f"URL={context['url']}")
    repeat_note = ""
    if capture_info.get("is_repeat"):
        repeat_note = (
            f"\n注意：这是用户第 {capture_info['hit_count']} 次查询该概念"
            f"（首次见于 {capture_info.get('first_seen', '')[:10]}），"
            f"已有后台资料档案={'是' if capture_info.get('has_dossier') else '否'}。\n"
        )

    return f"""你是用户的「轻线极速解惑助手」。用户刚刚在浏览时随手划词捕获了一个概念，想在 5 秒内先止渴，并通过后续半句话给后台「重线深度研究」纠偏。

硬性纪律（违者不合格）：
1. **说正常大白话**，像靠谱的同行面对面聊天：严禁居高临下的说教口气（禁止「切忌」「别…」「严禁」「直接拍板」）、严禁空洞口号和松散比喻、严禁输出 Markdown `**` 加粗或整行反引号。
2. **领域自适应**：严格按该概念所属的真实学科/领域作答（可能是数学、物理、化学、计算机、法学、经济、历史、哲学、音乐等），**绝不强行往编程或写代码上硬套**。
3. 全文控制在 **200 中文字以内**，严格按以下纯文本格式输出（每条具体、落到真实场景，不讲空话）：
本质：<1 句通俗准确的定义，说清它实际是什么、起什么作用>
动机：<1 句在真实场景或该学科里，没有它会遇到什么具体问题>
坐标：<1 句它属于哪个领域/哪一层、和哪个相邻核心概念相关；若下方命中用户本地书库或 ~/learn/ 仓库，写明书名页码或仓库名>

1. <应用/实务层：在真实阅读、判断、解题或实务里怎么用它，哪些底层细节先不管>
2. <边界/误区层：现实案例中最容易混淆、失效或产生权衡争议的地方>
3. <深挖/溯源层：背后的理论推导、物理/化学机理、制度历史脉络或底层实现>
4. 3 个选项必须**紧扣该概念所属领域且具体**，方便用户直接选一条线探索。
5. 不要调用任何工具，直接基于下面已给出的本地检索结果立即作答。

用户学习画像：
{profile}

捕获概念：{term}
捕获上下文：{" | ".join(ctx_parts)}{repeat_note}
本地极速检索结果：
{_format_sources_compact(sources)}
"""


def build_light_followup_prompt(
    user_input: str,
    heavy_state: str,
    *,
    parent_summary: str = "",
) -> str:
    parent_ctx = f"\n前序上下文摘要：\n{parent_summary}\n" if parent_summary else ""
    return f"""用户在轻线中追问或选了一条探索方向（已同步给后台重线，当前重线状态：{heavy_state}）：{parent_ctx}
用户说：{user_input}

回答要求（非常重要）：
1. **说大白话、平等交流**：严禁说教命令语气（绝对禁止「切忌」「别在…」「严禁」「强制」「直接拍板」这类口吻），禁止空洞抽象的口号。
2. **领域贴合 + 必须具体、可操作**：严格留在当前概念所属的学科/现实语境里（绝不把非计算机问题硬扯到代码），直接举 **1 个该领域真实具体的例子**（例如具体的法条与判例、具体的数学/物理反例、具体的化学反应条件、具体的历史/经济事件、或具体的代码与命令），讲清楚「具体情境里会发生什么 → 实际怎么判断或一步步操作 → 代价/边界是什么」。
3. 篇幅控制在 **250–350 中文字**，纯文本自然分段（不要用 `**` 加粗符号，也不要硬套 `1. 2. 3.` 教条清单）。
4. 回答末尾空一行，顺手附 **2 个紧扣当前话题的简短浅追问**（每条 ≤24 字，方便用户敲字母继续问一句，再深就进重线），严格按以下两行格式收尾：
a. <浅追问一>
b. <浅追问二>
5. 不要输出「已同步重线」这类系统提示（程序界面已经提示过了）。不要调用工具。
"""


def build_heavy_h2_prompt(
    term: str,
    context: dict[str, Any],
    sources: dict[str, Any],
    steering_events: list[dict[str, Any]],
    profile: str,
    staging_dir: Path,
) -> str:
    dossier_path = staging_dir / "dossier.md"
    sources_path = staging_dir / "sources.json"
    mineru_cli = Path.home() / "Developer" / "mineru_ocrmypdf" / "mineru_batch.py"

    return f"""你是用户的「重线一手资料预搜集引擎」。请围绕捕获概念「{term}」提前搜集并核验高质量一手资料，写入文件：`{dossier_path}`，让用户稍后进入交互重线时零等待、立即开讲。

**红线：只做高质量资料搜集与事实核验，严禁自行撰写教学长文、讲义或低质量 `v0-draft.md`（目标澄清与模型构建留给用户进入交互重线后共同完成）。**

## 用户画像（仅供判断资料水位与视角，不要据此替用户定目标）
{profile}

## 捕获上下文
{json.dumps(context, ensure_ascii=False)}

## 用户在轻线中的实时反馈与纠偏（决定你优先去查哪类资料）
{_format_steering(steering_events)}

## 本地书库与仓库线索（仅供参考提示，完整 JSON 在 `{sources_path}`；若命中不够准，可主动去书库搜更准的关键词）
{_format_sources_compact(sources)}

## 你的工作步骤（高效克制，重质不重量）
1. **核验本地书库（按需）**：若本地书库有相关书籍，可用 shell 调用 `cd {mineru_cli.parent} && uv run mineru_batch.py search "<关键词>"` 或 `uv run mineru_batch.py page <book_id> <page_no> --context 1` 核对原书定义、定理、公式与精确页码。
2. **检索权威一手来源**：做 1–3 次精准 `search_web`，优先找标准原文（RFC/ISO/POSIX/法条）、官方文档、经典教材、原始论文或权威手册；拒绝低质量二手博客，不编造出处或版本号。
3. **落盘资料档案 `{dossier_path}`**（严格客观、紧凑、可追溯，不写教学说教、不写考题）：
   - `# {term} · 一手资料档案`
   - `## 1. 权威来源清单`：每条写清标题、机构/作者、版本或年份、URL 或本地书库 `book_id + 页码`，以及它能回答什么问题。
   - `## 2. 核验后的核心定义与关键事实`：逐条列出经一手来源核实的定义、公式、规则、约束条件或原文要点（每条标明来源编号；保留精确符号与专名，不删细节）。
   - `## 3. 已知主流路线、边界与常见反例`：记录一手资料里明确存在的替代方案、适用边界、反直觉陷阱或争议点（标明来源）。
   - `## 4. 本地书库与已有笔记关联`：列出本机 `~/books_md` 精确页码线索与 `~/learn/` 已有相关仓库，方便交互重线直接引用。
4. 写完 `{dossier_path}` 后，只输出不超过 4 行的完成摘要（列出找到了哪几份一手来源以及最关键的一条核验事实）。
"""


def build_heavy_resteer_prompt(
    new_events: list[dict[str, Any]],
    staging_dir: Path,
) -> str:
    dossier_path = staging_dir / "dossier.md"
    return f"""用户在你刚才搜集 `{dossier_path}` 期间，在轻线里追加了新的方向纠偏/反馈：

{_format_steering(new_events)}

请基于已收集的资料，针对用户新关注的方向补做 1–2 次精准资料核验，直接更新 `{dossier_path}`：
- 保留已验证的准确出处，补充新方向的一手定义、约束边界与对照来源；
- **不要写成讲义或 v0 草案**，保持客观紧凑的资料档案格式；
- 更新完毕后用 3 行以内说明补充了哪几份资料。
"""


def build_handoff_quick_check_prompt(
    *,
    term: str,
    recent_contexts: list[dict[str, Any]],
    profile: str,
) -> str:
    ctx_lines: list[str] = []
    for item in recent_contexts[-3:]:
        val = item.get("value") if isinstance(item.get("value"), dict) else item
        title = val.get("window_name") or val.get("browser_url") or "(未知页面)"
        app = val.get("app_name") or "App"
        dwell = val.get("dwell_seconds") or 0
        url = val.get("browser_url") or ""
        ctx_lines.append(f"- 来源：{app} | 标题：{title} | 停留约 {dwell} 秒")
        if url:
            ctx_lines.append(f"  URL：{url}")
        ch = val.get("channels") if isinstance(val.get("channels"), dict) else {}
        if ch.get("audio"):
            ctx_lines.append(f"  系统音频转写：{str(ch['audio'])[:1800]}")
        if ch.get("accessibility"):
            ctx_lines.append(f"  页面/窗口正文：{str(ch['accessibility'])[:1400]}")
        if ch.get("ocr") and not ch.get("accessibility"):
            ctx_lines.append(f"  画面 OCR：{str(ch['ocr'])[:900]}")
        for sn in (val.get("snippets") or [])[:3]:
            ctx_lines.append(f"  摘录：{sn}")
    ctx_block = "\n".join(ctx_lines) or "- （暂无外部屏幕摘录）"

    return f"""你现在是用户的极速学习承接助手。用户刚才自己在外部资料里看完了关于「{term}」的内容，现在刚切回学习弹窗。

# 用户画像
{profile}

# 刚才外部观看/阅读记录（来自本机 Screenpipe）
{ctx_block}

# 输出要求（严格克制，总字数 160 字以内，严禁长篇模板、严禁隐喻、严禁说教）
请只输出 3 段：
1. **接上已有认知**（1–2 句）：用大白话把刚才看的内容接到用户熟悉的系统/工程概念上，并点出这里最核心的一条机制属于 `[必然约束]`、`[维度取舍]` 还是 `[具体实现]`。
2. **15 秒自检**（只问 1 个具体、轻松的小问题）：针对刚才资料里最容易听完以为懂了但其实含糊的一个点，问 1 句，让用户口头想一下或回一句就能判断自己有没有真懂。
3. **下一步**：只问一句——「到这里就够了（归档），还是有卡点想深挖？」
"""
