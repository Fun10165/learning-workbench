#!/usr/bin/env python3
"""Dual-Track Speculative Learning CLI (Light Track + Steerable Heavy Track).

Commands:
    capture <term>   Run H1 local retrieval + spawn Heavy Track + stream Light Track
    enter <slug>     Preview v0-draft.md & drop into interactive Heavy Track `agy` TUI
    promote <slug>   Promote `_staging/<slug>` into a git-versioned `~/learn/<slug>-notes`
    list             List staged/promoted concepts ordered by repeat hit frequency
    status <slug>    Inspect staging status & steering log for a concept
    profile          Print path & contents of `~/learn/learner-profile.md`
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import readline  # noqa: F401 — enables proper arrow keys & CJK line editing in input()
except ImportError:
    pass

import agy_runner
import anki_bridge
import mn_bridge
import prompts
import source_acquire
import staging
import ui


def _extract_forks(response_text: str) -> dict[str, str]:
    forks: dict[str, str] = {}
    for line in response_text.splitlines():
        m = ui._FORK_LINE_RE.match(line)
        if m:
            num = m.group(1) or m.group(2)
            forks[num] = m.group(3).strip()
    return forks


def _extract_subforks(response_text: str) -> dict[str, str]:
    subforks: dict[str, str] = {}
    for line in response_text.splitlines():
        m = ui._SUBFORK_LINE_RE.match(line)
        if m:
            key = (m.group(1) or m.group(2)).lower()
            subforks[key] = m.group(3).strip()
    return subforks


def render_light_response(response_text: str, *, parse_forks: bool = True) -> str:
    return ui.render_light_card(response_text, parse_forks=parse_forks)


def spawn_heavy_background(
    staging_dir: Path,
    *,
    heavy_model: str,
    steering_wait: float,
    notify: bool,
    learn_dir: Path | None,
) -> subprocess.Popen[Any]:
    worker = Path(__file__).resolve().parent / "heavy_worker.py"
    cmd = [
        sys.executable,
        str(worker),
        str(staging_dir),
        "--model",
        heavy_model,
        "--steering-wait",
        str(steering_wait),
    ]
    if notify:
        cmd.append("--notify")
    if learn_dir:
        cmd.extend(["--learn-dir", str(learn_dir)])
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _print_header(
    term: str,
    capture_info: dict[str, Any],
    sources: dict[str, Any],
    *,
    clear_screen: bool = False,
    has_image: bool = False,
) -> None:
    print(
        ui.render_header(
            term, capture_info, sources, clear_screen=clear_screen, has_image=has_image
        )
    )


def _touch_learning_session(slug: str, learn_dir: Path | None, reason: str, ttl: str = "45m") -> None:
    """Start/extend on-demand Screenpipe recording lease in the background (0ms UI latency)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    ctx_bin = Path.home() / ".local" / "bin" / "learn-ctx"
    if not ctx_bin.is_file():
        return
    cmd = [str(ctx_bin), "session", "start", "--slug", slug, "--ttl", ttl, "--reason", reason]
    if learn_dir is not None:
        cmd.extend(["--learn-dir", str(learn_dir)])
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


def _load_ctx_file(ctx_file: Path | None, *, max_wait_s: float = 0.08) -> tuple[str, str, str]:
    """Read async `app\\ttitle\\turl` context written in parallel by learn-capture."""
    if ctx_file is None:
        return "", "", ""
    import time

    deadline = time.monotonic() + max_wait_s
    raw = ""
    while True:
        if ctx_file.is_file():
            try:
                raw = ctx_file.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                raw = ""
            if raw:
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    try:
        ctx_file.unlink(missing_ok=True)
    except OSError:
        pass
    if not raw:
        return "", "", ""
    parts = raw.split("\t")
    app = parts[0] if len(parts) > 0 else ""
    title = parts[1] if len(parts) > 1 else ""
    url = parts[2] if len(parts) > 2 else ""
    return app, title, url


def _cmd_capture(args: argparse.Namespace) -> int:
    if getattr(args, "ctx_file", None) and not (args.app or args.title or args.url):
        c_app, c_title, c_url = _load_ctx_file(args.ctx_file)
        args.app = args.app or c_app
        args.title = args.title or c_title
        args.url = args.url or c_url

    image_arg = getattr(args, "image", None)
    image_src: Path | None = Path(image_arg).expanduser() if image_arg else None
    if image_src is not None and not image_src.is_file():
        print(f"❌ 截图文件不存在：{image_src}", file=sys.stderr)
        return 1

    term = " ".join(args.term).strip()
    if not term and image_src is not None:
        ts_label = time.strftime("%m%d-%H%M%S")
        term = f"截图 {args.app} {ts_label}".strip() if args.app else f"截图 {ts_label}"
    if not term and not args.ask and not sys.stdin.isatty():
        term = sys.stdin.read().strip()
    if not term and (args.ask or sys.stdin.isatty()):
        print(
            ui.render_ask_prompt(
                app=args.app, title=args.title, clear_screen=args.popup
            )
        )
        try:
            term = input(ui.prompt_str()).strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if not term or term.lower() in {"q", "quit", "exit"}:
            return 0
        if args.popup:
            ui.set_window_title(f"Quick Learn - {term[:40]}")
    if not term:
        print("❌ 请提供要捕获的概念文本。", file=sys.stderr)
        return 1

    profile = staging.ensure_learner_profile(args.learn_dir)
    capture_info = staging.record_capture(
        term,
        app=args.app,
        title=args.title,
        url=args.url,
        learn_dir=args.learn_dir,
    )
    slug = capture_info["slug"]
    sdir = Path(capture_info["staging_dir"])

    staged_image: Path | None = None
    if image_src is not None:
        staged_image = sdir / "capture.png"
        shutil.copy2(image_src, staged_image)
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "learning-workbench"
        try:
            if image_src.resolve().is_relative_to(cache_dir.resolve()):
                image_src.unlink(missing_ok=True)
        except OSError:
            pass
        if args.popup:
            ui.set_window_title(f"Quick Learn - {term[:40]}")

    # Phase H1: instant deterministic local retrieval (<150ms)
    sources = staging.run_h1_local_retrieval(
        term, sdir, learn_dir=args.learn_dir, library_db=args.library
    )

    if args.silent:
        if not args.no_heavy:
            spawn_heavy_background(
                sdir,
                heavy_model=args.heavy_model,
                steering_wait=0.0,
                notify=True,
                learn_dir=args.learn_dir,
            )
        if args.json:
            print(
                json.dumps(
                    {"mode": "silent", "capture": capture_info, "sources": sources},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"已静默入重线池：{term} → {sdir}")
        return 0

    # Launch Heavy Track in parallel BEFORE Light Track starts
    if not args.no_heavy:
        spawn_heavy_background(
            sdir,
            heavy_model=args.heavy_model,
            steering_wait=args.steering_wait,
            notify=False,
            learn_dir=args.learn_dir,
        )
    # Start/extend on-demand Screenpipe learning session (audio + accessibility, no pixel screenshots)
    _touch_learning_session(slug, args.learn_dir, "learn_capture")

    _print_header(
        term,
        capture_info,
        sources,
        clear_screen=args.popup,
        has_image=staged_image is not None,
    )

    initial_prompt = prompts.build_light_initial_prompt(
        term=term,
        context=capture_info["context"],
        capture_info=capture_info,
        sources=sources,
        profile=profile,
        image_path=staged_image,
    )

    def _on_init(cid: str) -> None:
        staging.update_capture_fields(slug, learn_dir=args.learn_dir, light_conv_id=cid)

    spinner_label = "看图解析中…" if staged_image is not None else "速解中…"
    with agy_runner.LightSession(model=args.light_model, cwd=sdir) as light_session:
        with ui.LiveStreamPrinter(spinner_label, parse_forks=True, leading_blank=True) as stream_ui:
            result = light_session.send_turn(
                initial_prompt,
                on_delta=stream_ui.write,
                on_init=_on_init,
                on_status=stream_ui.set_status,
            )
            response_text = result.get("response", "")
            stream_ui.finish(response_text)
        light_conv_id = result.get("conversation_id")
        if light_conv_id:
            staging.update_capture_fields(slug, learn_dir=args.learn_dir, light_conv_id=light_conv_id)
        staging.append_light_log(sdir, "Light (Initial)", response_text)
        forks = _extract_forks(response_text)
        subforks: dict[str, str] = {}
        explored_forks: set[str] = set()

        if args.once or not sys.stdin.isatty():
            return 0

        show_dock = False  # Initial card already shows the full 1/2/3 options; show compact dock after turn 1

        # Interactive feedback & steering loop (reuses the SAME live warm `agy` process!)
        while True:
            state = staging.read_heavy_status(sdir).get("state", "not_started")
            print(
                ui.render_footer(
                    state,
                    forks=forks if show_dock else None,
                    explored=explored_forks,
                    has_subforks=bool(subforks),
                )
            )
            try:
                raw = input(ui.prompt_str()).strip()
            except (EOFError, KeyboardInterrupt):
                return 0

            if not raw:
                continue
            low = raw.lower()
            if low in {"q", "quit", "exit"}:
                return 0
            if low in {"s", "status"}:
                print(json.dumps(staging.read_heavy_status(sdir), ensure_ascii=False, indent=2))
                continue
            if low in {"v", "view"}:
                dossier = sdir / "dossier.md"
                legacy_v0 = sdir / "v0-draft.md"
                target = dossier if dossier.is_file() else (legacy_v0 if legacy_v0.is_file() else None)
                if target is not None:
                    print("\n" + target.read_text(encoding="utf-8"))
                else:
                    print(ui.fg(ui.SUBTEXT0, "后台资料尚在搜集中…"))
                continue
            if low in {"p", "promote"}:
                repo = staging.promote_to_learn_repo(slug, learn_dir=args.learn_dir)
                print(ui.fg(ui.GREEN, f"{ui.ICON_CHECK} 已建库 → {repo}", bold=True))
                continue
            if low in {"e", "e1", "enter"}:
                light_session.close()
                _enter_heavy(slug, mode="understand", heavy_model=args.heavy_model, learn_dir=args.learn_dir)
                return 0
            if low in {"t", "e2", "a", "agile", "task"}:
                light_session.close()
                _enter_heavy(slug, mode="agile", heavy_model=args.heavy_model, learn_dir=args.learn_dir)
                return 0
            if low in {"x", "e3", "probe", "quiz"}:
                light_session.close()
                _enter_heavy(slug, mode="probe", heavy_model=args.heavy_model, learn_dir=args.learn_dir)
                return 0
            if low in {"d", "dp", "practice"}:
                light_session.close()
                _enter_heavy(slug, mode="practice", heavy_model=args.heavy_model, learn_dir=args.learn_dir)
                return 0

            # Direct 1/2/3 horizontal branch, a/b vertical light follow-up, or free-form input
            if raw in forks:
                explored_forks.add(raw)
                kind = "fork"
                steering_text = f"讲一下方向 {raw}：{forks[raw]}"
            elif low in subforks:
                kind = "subfork"
                steering_text = subforks[low]
            else:
                kind = "feedback"
                steering_text = raw

            rev = staging.append_steering(sdir, steering_text, kind=kind)
            staging.append_light_log(sdir, f"User ({kind} #{rev})", steering_text)
            print(ui.fg(ui.OVERLAY0, f"↳ 已同步重线 #{rev}"))

            heavy_state = staging.read_heavy_status(sdir).get("state", "unknown")
            followup_prompt = prompts.build_light_followup_prompt(steering_text, heavy_state)
            with ui.LiveStreamPrinter("思考中…", parse_forks=False, leading_blank=True) as followup_ui:
                followup = light_session.send_turn(
                    followup_prompt,
                    on_delta=followup_ui.write,
                    on_status=followup_ui.set_status,
                )
                reply = followup.get("response", "")
                followup_ui.finish(reply)
            if followup.get("conversation_id"):
                light_conv_id = followup["conversation_id"]
            subforks = _extract_subforks(reply)
            show_dock = True
            staging.append_light_log(sdir, "Light (Follow-up)", reply)


def _build_card_protocol(
    term: str,
    resolved_slug: str,
    *,
    py_exe: str,
    dual_track_py: Path,
    rigorous_skill: Path,
) -> str:
    return (
        "\n\n【后台静默追踪与自然断点主动提议制卡（workbench 编排层，无需等我提醒）】\n"
        "- 对话过程中静默记录两档候选记忆点（不要在讲一半时打断），并同步把原型期集中校准出的标准术语写入 `state.md`（`- terms:` 字段）防丢：\n"
        f"  1) P0 硬卡点（`blocks` → 主牌组 `Dual-Track::{term}`）：答错、直觉偏差、前提记混、明确遗忘的点，以及会引发推理歧义的关键术语辨析（如「改晶振频率 vs 位同步相位校准」「码元周期 vs 比特时间」）→ 极简原子 `qa`/单空 `fill`；\n"
        f"  2) P1 半生不熟与术语集群（`fuzzy` / `terms` → 低负荷巩固牌组 `Dual-Track::巩固::{term}`）：摸底标「模糊」、反复追问的点，以及同阶段校准出的一组「直觉说法 ↔ 领域标准术语」→ 把 2–4 个有内在逻辑关系的点或术语串成 1 张 `mindmap` 树内 `{{{{c1::...}}}}` 挖空卡或因果链多空 `fill` 卡（领域语言与术语天然适合 Anki 复习）。\n"
        "- 主动提议时机（满足任一条就在回复末尾附 3–5 行 `【候选复习卡】`，否则保持安静）：① 刚完成一版迭代（如 `v0→v1`）、刚完成一次集中术语校准，或自测补丁讲完；② 我说「懂了 / 清楚了 / 先到这 / 差不多了」或更新 `state.md` 收尾前；③ 深入追问满 3 轮或定位出明确真实盲区且本轮还没提议过。\n"
        "- 提议格式：每条 1 行标清 `[P0·原子]` 或 `[P1·串联]`，末尾附一句「回复『制』全做、『只要P0』只做硬卡点、回编号挑选，或继续追问忽略。」\n"
        f"- 我点头后同会话直出：先读 `{rigorous_skill}` 保持正面极简（P0 题干 ≤ 65 字；P1 导图卡 `type:\"mindmap\", answer:\"\"` 且节点含 `{{{{c1::...}}}}`，`extra` 标 `\"priority\":\"p1\",\"tier\":\"fuzzy\",\"role\":\"consolidation\"`），写入当前目录 `cards-draft.json`，依次运行 "
        f"`{py_exe} {dual_track_py} validate-cards cards-draft.json --slug {resolved_slug}`（直到退出码 0）和 "
        f"`{py_exe} {dual_track_py} cards {resolved_slug} --from-json cards-draft.json -y` 分流推入 Anki 或收件箱。"
    )


def _build_heavy_enter_prompt(
    term: str,
    sdir: Path,
    *,
    mode: str = "understand",
    slug: str | None = None,
    skills_dir: Path | None = None,
) -> tuple[str, str]:
    """Build `(mode_label, initial_prompt)` for handing off a staging concept into Heavy Track."""
    base_skills = skills_dir or (Path.home() / ".gemini" / "config" / "skills")
    guided_skill = base_skills / "guided-concept-learning" / "SKILL.md"
    socratic_skill = base_skills / "socratic-tutor" / "SKILL.md"
    practice_skill = base_skills / "deliberate-practice" / "SKILL.md"
    rigorous_skill = base_skills / "rigorous-anki-card-authoring" / "SKILL.md"

    resolved_slug = slug or sdir.name
    project_dir = Path(__file__).resolve().parent
    venv_py = project_dir / ".venv" / "bin" / "python"
    py_exe = str(venv_py) if venv_py.is_file() else "python3"
    dual_track_py = project_dir / "dual_track.py"
    promote_cmd = f"{py_exe} {dual_track_py} promote {resolved_slug}"

    dossier_path = sdir / "dossier.md"
    legacy_v0_path = sdir / "v0-draft.md"
    light_log_path = sdir / "light-log.md"
    capture_img_path = sdir / "capture.png"
    mn_source_path = sdir / "mn-source.json"
    refs_path = sdir / "screenpipe-refs.jsonl"
    practice_log_path = sdir / "practice-log.md"

    image_hint = (
        "本目录包含用户框选的原始截图或手写笔记图 `capture.png`（如有 `mn-part-*.png` 一并查看），如尚未查看请先调用 `read_file` 看图；"
        if capture_img_path.is_file()
        else ""
    )
    mn_hint = (
        "同时请读取本目录的 `mn-source.json`（来自 MarginNote 的原书页码、摘录与回源链接）；"
        if mn_source_path.is_file()
        else ""
    )
    light_log_hint = (
        "同时请一并读取本目录的 `light-log.md`（记录了刚才在轻线里的完整问答和已经举过的例子），"
        "直接顺着已聊到的点往下接，跳过轻线里重复的基础铺垫和相同例子；"
        if light_log_path.is_file()
        else ""
    )
    extra_ctx = (
        "若本目录有 `screenpipe-refs.jsonl`，可运行 `learn-ctx query <slug> --json` 实时拉取完整外部观看/音频记录；"
        if refs_path.is_file()
        else ""
    )
    practice_log_hint = (
        "本目录已有 `practice-log.md`（记录了过往刻意练习的卡点、错过的线索与延迟变式），请先读取衔接；"
        if practice_log_path.is_file()
        else ""
    )
    if dossier_path.is_file():
        files_hint = (
            "后台已提前备好一手资料档案 `dossier.md`（以及 `sources.json` 和 `steering.jsonl`），"
            f"请直接读取并复用已核验资料，无需重新慢搜。{image_hint}{mn_hint}{light_log_hint}{practice_log_hint}{extra_ctx}"
        )
    elif legacy_v0_path.is_file():
        files_hint = (
            "先读取本目录的 `v0-draft.md`、`sources.json` 和 `steering.jsonl`（若已读过直接复用）。"
            f"{image_hint}{mn_hint}{light_log_hint}{practice_log_hint}{extra_ctx}"
        )
    elif (sdir / "README.md").is_file():
        files_hint = (
            "本目录为已有主题笔记仓，请先读取 `README.md`（及 `state.md` 若存在）掌握当前模型版本与既有缺口。"
            f"{image_hint}{mn_hint}{light_log_hint}{practice_log_hint}{extra_ctx}"
        )
    elif (sdir / "sources.json").is_file():
        files_hint = (
            "重线资料尚在搜集中，请先读取本目录的 `sources.json` 和 `steering.jsonl`。"
            f"{image_hint}{mn_hint}{light_log_hint}{practice_log_hint}{extra_ctx}"
        )
    else:
        files_hint = (
            "本目录为独立练习工作区，按需查看当前目录下的已有文件或源码即可。"
            f"{image_hint}{mn_hint}{light_log_hint}{practice_log_hint}{extra_ctx}"
        )

    workbench_guard = (
        f"讲解规程、前置多次摸底（可配合 `{socratic_skill}` 轻探针）、设计空间坐标、信息密度、`v0` 防公理切片作弊、`v1+` 苏格拉底共同建构与原型期延迟式术语集中校准（原型阶段允许非规范日常表达，静默记账；遇表达受阻、歧义过大或阶段收尾时主动一次校清全部偏差），一律以 `{guided_skill}` 为唯一真源执行；"
        "另外禁用「不是……而是……」「要……而不是……」对比否定句式，禁用固定分栏公文模板和方括号标签。"
    )
    prereq_src = "轻线记录或 `steering.jsonl`" if light_log_path.is_file() else "`steering.jsonl`"
    turn1_gate = (
        f"除非我在{prereq_src}里已经明确交代过对各前置概念的掌握度，第一轮先按 `{guided_skill}` 发一条 ≤ 8 行的前置摸底（列 3–5 个直接前置概念速标「熟 / 模糊 / 不了解」，若层次不清顺带确认），不要在首轮直接倾倒长篇正文或完整 `v0`。"
    )
    promote_hint = (
        f"若需要建敏捷学习 git 仓库，先执行 `{promote_cmd}` 在 `~/learn/{resolved_slug}-notes` 落仓，再在那里写 `README.md` 并按 `v0: <动机> → <机制>` 提交，严禁在 `_staging/` 目录里嵌套建 `notes/` 子仓库。"
    )
    card_protocol = _build_card_protocol(
        term,
        resolved_slug,
        py_exe=py_exe,
        dual_track_py=dual_track_py,
        rigorous_skill=rigorous_skill,
    )

    normalized_mode = "agile" if mode == "task" else mode
    if normalized_mode == "agile":
        mode_label = "敏捷迭代 v0→vN（反例共同建构）"
        prompt = (
            f"我进入「{term}」的重线【敏捷学习模式（`guided-concept-learning` 模式二）】。"
            f"请务必先阅读 `{guided_skill}`。{files_hint}{workbench_guard}{turn1_gate}{promote_hint}"
            "两种模式共存：过程中若我觉得某段太简单，随时可切到模式一直接讲透。"
            f"{card_protocol}"
        )
    elif normalized_mode == "probe":
        mode_label = "苏格拉底自测（遇阻即停）"
        prompt = (
            f"我进入「{term}」的重线【自测模式】。"
            f"请先阅读 `{socratic_skill}`（负责目标水位上限、诊断节奏与遇阻熔断）和 `{guided_skill}`（负责补讲时的定义严谨与正常表达）。"
            f"{files_hint}{workbench_guard}{turn1_gate}"
            "确认水位上限与前置范围后，从本层最基础的 1 道具体问题开始，问完停下等我答。"
            f"{card_protocol}"
        )
    elif normalized_mode == "practice":
        mode_label = "刻意练习（双轨禁代工）"
        prompt = (
            f"我进入「{term}」的【刻意练习模式（`deliberate-practice`）】。"
            f"请务必先阅读 `{practice_skill}`（全程严禁代工、遵循 L1/L2/L3 三级最小提示、客观环境优先做裁判，并按四路失败归因将 4 行复盘追加写入当前目录 `practice-log.md`）。"
            f"{files_hint}"
            "首轮先用 ≤ 6 行确认四件事（目标薄弱子技能、轨道 A 结构良好 / 轨道 B 结构不良与前沿、本地客观验证环境、专注时长），不要直接倾倒题海或代写解答；"
            f"练习中暴露的机制盲区可随时切回 `{guided_skill}` 补讲，暴露的术语与线索触发缺口按下方协议沉淀为卡片。"
            f"{card_protocol}"
        )
    else:
        mode_label = "直接讲清（guided-concept-learning 模式一）"
        prompt = (
            f"我进入「{term}」的重线【单次讲解模式（`guided-concept-learning` 模式一）】。"
            f"请务必先阅读 `{guided_skill}`。{files_hint}{workbench_guard}{turn1_gate}{promote_hint}"
            "两种模式共存：过程中若我感到困惑或想沿反例一步步建模型，随时可切到模式二敏捷学习 `v0 → vN`。"
            f"{card_protocol}"
        )
    return mode_label, prompt


def _build_resume_enter_prompt(
    ctx: dict[str, Any],
    *,
    mode: str = "agile",
    skills_dir: Path | None = None,
) -> tuple[str, str]:
    """Build `(mode_label, initial_prompt)` for deterministic cold-start recovery of a dormant topic."""
    base_skills = skills_dir or (Path.home() / ".gemini" / "config" / "skills")
    guided_skill = base_skills / "guided-concept-learning" / "SKILL.md"
    socratic_skill = base_skills / "socratic-tutor" / "SKILL.md"
    practice_skill = base_skills / "deliberate-practice" / "SKILL.md"
    rigorous_skill = base_skills / "rigorous-anki-card-authoring" / "SKILL.md"

    project_dir = Path(__file__).resolve().parent
    venv_py = project_dir / ".venv" / "bin" / "python"
    py_exe = str(venv_py) if venv_py.is_file() else "python3"
    dual_track_py = project_dir / "dual_track.py"

    snapshot = staging.format_resume_snapshot(ctx)
    card_protocol = _build_card_protocol(
        str(ctx["term"]),
        str(ctx["slug"]),
        py_exe=py_exe,
        dual_track_py=dual_track_py,
        rigorous_skill=rigorous_skill,
    )
    mode_label = f"冷启动热恢复 → {ctx['term']}（距上次 {ctx['days_idle']} 天）"
    prompt = (
        f"我回到搁置的主题「{ctx['term']}」（工作目录：`{ctx['topic_dir']}`，本次偏好模式：{mode}）。\n"
        f"请先阅读 `{guided_skill}`（以及按需使用 `{socratic_skill}` 的遇阻即停轻探针），严禁让我从头重读整篇初学长文 `README.md`。\n\n"
        "下面是工具已经帮我抽好的确定性热启动快照：\n\n"
        f"{snapshot}\n\n"
        "请你直接做三步热启动（正常流畅汉语、禁用对比否定与公文标签）：\n"
        "1. 用 ≤ 15 行把上面演进脉络、当前完整模型骨架和上次停下的缺口浓缩出来，让我 30 秒恢复上下文；\n"
        "2. 只出 1–2 道遇阻即停的轻探针（优先测上次 `blocks` / `fuzzy` 或进入下一缺口必需的核心前提），问完停下等我答；\n"
        "3. 答对的直接跳过，忘掉的当场用 2–3 句补齐并记入 P0 候选，随即直接切入下一条缺口（并可随时在单次讲解与敏捷迭代间切换）。"
        f"{card_protocol}"
    )
    return mode_label, prompt


def _enter_heavy(
    slug: str,
    *,
    mode: str = "understand",
    heavy_model: str,
    learn_dir: Path | None,
) -> None:
    paths = staging.get_paths(learn_dir)
    sdir = paths["staging_root"] / slug
    if not sdir.is_dir():
        raise FileNotFoundError(f"Staging dir not found: {sdir}")
    meta = (
        json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        if (sdir / "meta.json").is_file()
        else {"term": slug}
    )
    term = str(meta.get("term") or slug)
    _touch_learning_session(slug, learn_dir, f"enter_{mode}")

    dossier_path = sdir / "dossier.md"
    legacy_v0_path = sdir / "v0-draft.md"
    mode_label, prompt = _build_heavy_enter_prompt(term, sdir, mode=mode, slug=slug)

    if dossier_path.is_file() or legacy_v0_path.is_file():
        print(ui.fg(ui.GREEN, f"\n{ui.ICON_CHECK} 资料已就绪 → {mode_label}", bold=True))
    else:
        print(ui.fg(ui.PEACH, f"\n{ui.ICON_COG} 正在交接 → {mode_label}"))
    # Always start a clean interactive session (never inherit background H2 web-search worker context)
    agy_runner.exec_interactive_agy(
        conversation_id=None,
        model=heavy_model,
        cwd=sdir,
        initial_prompt=prompt,
    )


def _cmd_practice(args: argparse.Namespace) -> int:
    raw_target = str(args.topic or "").strip()
    try:
        slug, topic_dir = anki_bridge.resolve_topic_source(raw_target, learn_dir=args.learn_dir)
    except FileNotFoundError:
        cap = staging.record_capture(raw_target, learn_dir=args.learn_dir)
        slug = cap["slug"]
        topic_dir = Path(cap["staging_dir"])

    meta = (
        json.loads((topic_dir / "meta.json").read_text(encoding="utf-8"))
        if (topic_dir / "meta.json").is_file()
        else {}
    )
    term = str(meta.get("term") or raw_target or slug)
    mode_label, prompt = _build_heavy_enter_prompt(term, topic_dir, mode="practice", slug=slug)
    if args.dry_run:
        print(f"Target: {topic_dir}\nMode: {mode_label}\n\n{prompt}")
        return 0
    _touch_learning_session(slug, args.learn_dir, "enter_practice")
    print(ui.fg(ui.GREEN, f"\n{ui.ICON_CHECK} 进入 {mode_label} → {topic_dir}", bold=True))
    agy_runner.exec_interactive_agy(
        conversation_id=None,
        model=args.heavy_model,
        cwd=topic_dir,
        initial_prompt=prompt,
    )
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    try:
        slug, topic_dir = anki_bridge.resolve_topic_source(args.topic, learn_dir=args.learn_dir)
        ctx = staging.build_resume_context(topic_dir, slug=slug, learn_dir=args.learn_dir)
    except Exception as exc:
        print(f"❌ 冷启动失败：{exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(ctx, ensure_ascii=False, indent=2))
        return 0

    snapshot = staging.format_resume_snapshot(ctx)
    if args.dry_run:
        print(snapshot)
        return 0

    _touch_learning_session(slug, args.learn_dir, f"resume_{args.mode}")
    mode_label, prompt = _build_resume_enter_prompt(ctx, mode=args.mode)
    print(ui.fg(ui.GREEN, f"\n{ui.ICON_CHECK} {mode_label}", bold=True))
    agy_runner.exec_interactive_agy(
        conversation_id=None,
        model=args.heavy_model,
        cwd=topic_dir,
        initial_prompt=prompt,
    )
    return 0


def _cmd_enter(args: argparse.Namespace) -> int:
    try:
        _enter_heavy(
            args.slug,
            mode=args.mode,
            heavy_model=args.heavy_model,
            learn_dir=args.learn_dir,
        )
        return 0
    except Exception as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def _cmd_promote(args: argparse.Namespace) -> int:
    try:
        repo = staging.promote_to_learn_repo(
            args.slug, learn_dir=args.learn_dir, repo_name=args.repo_name
        )
        if args.json:
            print(json.dumps({"slug": args.slug, "repo": str(repo)}, ensure_ascii=False))
        else:
            print(f"🚀 已晋升为 git 仓库：{repo}")
        return 0
    except Exception as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def _cmd_list(args: argparse.Namespace) -> int:
    items = staging.list_staging(learn_dir=args.learn_dir, limit=args.limit)
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
    elif not items:
        print("暂存池为空。")
    else:
        for it in items:
            dflag = "资料✓" if it["has_dossier"] else "备料中"
            rel = f" → {it['related_repo']}" if it.get("related_repo") else ""
            print(
                f"- [{it['hit_count']}x] {it['slug']} ({it['term']}) "
                f"| {it['status']} | {it['heavy_state']} | {dflag}{rel}"
            )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    sdir = staging.get_paths(args.learn_dir)["staging_root"] / args.slug
    if not sdir.is_dir():
        print(f"❌ 未找到暂存目录：{sdir}", file=sys.stderr)
        return 1
    payload = {
        "meta": json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        if (sdir / "meta.json").is_file()
        else {},
        "heavy_status": staging.read_heavy_status(sdir),
        "steering": staging.read_steering(sdir),
        "has_dossier": (sdir / "dossier.md").is_file() or (sdir / "v0-draft.md").is_file(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _stop_slug(sdir: Path) -> bool:
    st = staging.read_heavy_status(sdir)
    pid = st.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if st.get("state") in {"ready", "failed", "stopped", "not_started"}:
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    staging.write_heavy_status(sdir, "stopped", prev_pid=pid)
    return True


def _cmd_stop(args: argparse.Namespace) -> int:
    root = staging.get_paths(args.learn_dir)["staging_root"]
    if args.all:
        stopped = []
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if child.is_dir() and _stop_slug(child):
                    stopped.append(child.name)
        print(f"已停止 {len(stopped)} 个重线任务" + (f": {', '.join(stopped)}" if stopped else "。"))
        return 0
    if not args.slug:
        print("❌ 请指定 <slug> 或 --all。", file=sys.stderr)
        return 1
    sdir = root / args.slug
    if not sdir.is_dir():
        print(f"❌ 未找到暂存目录：{sdir}", file=sys.stderr)
        return 1
    if _stop_slug(sdir):
        print(f"已停止重线任务：{args.slug}")
    else:
        print(f"无运行中的重线任务：{args.slug}")
    return 0


def _cmd_profile(args: argparse.Namespace) -> int:
    text = staging.ensure_learner_profile(args.learn_dir)
    path = staging.get_paths(args.learn_dir)["profile"]
    print(f"# Path: {path}\n")
    print(text)
    return 0


def _cmd_cards(args: argparse.Namespace) -> int:
    try:
        slug, topic_dir = anki_bridge.resolve_topic_source(args.slug, learn_dir=args.learn_dir)
        ctx = anki_bridge.load_topic_context(topic_dir, slug=slug, learn_dir=args.learn_dir)
        if args.interactive:
            draft_path = topic_dir / "cards-draft.json"
            project_dir = Path(__file__).resolve().parent
            venv_py = project_dir / ".venv" / "bin" / "python"
            py_exe = str(venv_py) if venv_py.is_file() else sys.executable
            validate_cmd = f"{py_exe} {project_dir / 'dual_track.py'} validate-cards {draft_path} --slug {slug}"
            prompt = anki_bridge.build_agentic_card_prompt(
                ctx,
                topic_dir=topic_dir,
                draft_path=draft_path,
                validate_cmd=validate_cmd,
                max_cards=args.max_cards,
            ) + (
                f"\n5. 在落盘并通过校验后，把卡片预览给我确认；我点头后再帮我运行 "
                f"`{py_exe} {project_dir / 'dual_track.py'} cards {slug} --from-json {draft_path} -y` 推入 Anki / 收件箱。"
            )
            agy_runner.exec_interactive_agy(
                conversation_id=None,
                model=args.heavy_model,
                cwd=topic_dir,
                initial_prompt=prompt,
            )
            return 0
        if args.from_json:
            raw = Path(args.from_json).expanduser().read_text(encoding="utf-8")
            cards = anki_bridge.parse_and_validate_cards(
                raw, slug=slug, topic_repo=ctx["topic_repo"], mn_link=ctx["mn_link"]
            )
        else:
            with ui.Spinner(f"Agent 正在读取 {ctx['term']} 笔记并起草校验卡片…"):
                cards = anki_bridge.draft_cards_with_agy(
                    topic_dir,
                    slug=slug,
                    model=args.heavy_model,
                    max_cards=args.max_cards,
                    learn_dir=args.learn_dir,
                )
    except Exception as exc:
        print(f"❌ 制卡失败：{exc}", file=sys.stderr)
        return 1

    if args.json and args.dry_run:
        print(json.dumps(cards, ensure_ascii=False, indent=2))
        return 0

    p0_count = sum(1 for c in cards if anki_bridge.card_priority(c) != "p1")
    p1_count = len(cards) - p0_count
    print(
        ui.fg(
            ui.MAUVE,
            f"\n已起草 {len(cards)} 张分级卡片（P0 主牌组 {p0_count} 张 · P1 巩固 {p1_count} 张，保存于 {topic_dir / 'cards-draft.json'}）：\n",
            bold=True,
        )
    )
    print(anki_bridge.format_cards_preview(cards))

    if args.dry_run:
        return 0

    if not args.yes and sys.stdin.isatty():
        try:
            ans = input("\n确认写入 Anki / 导出 .apkg？[Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return 0
        if ans in {"n", "no"}:
            print("已取消写入（草案已保留在 cards-draft.json）。")
            return 0

    explicit_deck = bool(args.deck)
    deck_name = args.deck or f"Dual-Track::{ctx['term']}"
    try:
        if not args.apkg_only and anki_bridge.is_anki_connect_alive(url=args.anki_url):
            res = anki_bridge.push_cards_by_priority_via_anki_connect(
                cards,
                base_deck_name=deck_name,
                explicit_deck=explicit_deck,
                sync_template=not args.no_sync_template,
                template_dir=args.template_dir,
                url=args.anki_url,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                deck_summary = " / ".join(
                    f"「{d['deck']}」(+{d['added']}，跳过{d['skipped']})" for d in res["decks"]
                )
                print(
                    ui.fg(
                        ui.GREEN,
                        f"\n✓ 已通过 Anki-Connect 推送：{deck_summary}（模板：{res['model']}）",
                        bold=True,
                    )
                )
                if any(d["priority"] == "p1" for d in res["decks"]):
                    print(
                        ui.fg(
                            ui.SUBTEXT0,
                            "  提示：可在 Anki 中为父牌组「Dual-Track::巩固」单独设低每日新卡上限与宽松目标保留率（如 0.85），所有主题的 P1 串联卡自动继承。",
                        )
                    )
            return 0

        if args.apkg_only:
            out_path = Path(args.output).expanduser() if args.output else (topic_dir / f"{slug}-cards.apkg")
            res = anki_bridge.export_cards_apkg(
                cards,
                deck_name=deck_name,
                output_path=out_path,
                template_dir=args.template_dir,
                split_by_priority=True,
                explicit_deck=explicit_deck,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                deck_summary = " / ".join(f"「{d['deck']}」({d['count']}张)" for d in res["decks"])
                print(ui.fg(ui.GREEN, f"\n✓ 已导出离线包 → {res['output']}（{deck_summary}，双击即可导入）", bold=True))
            return 0

        res = anki_bridge.enqueue_cards_by_priority_to_outbox(
            cards,
            base_deck_name=deck_name,
            slug=slug,
            explicit_deck=explicit_deck,
            outbox_dir=args.outbox_dir,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            deck_summary = " / ".join(f"「{d['deck']}」({d['count']}张)" for d in res["decks"])
            outputs_text = "\n  ".join(res["outputs"])
            print(
                ui.fg(
                    ui.GREEN,
                    f"\n✓ Anki Desktop 未运行，已写入自动收件箱（{deck_summary}）：\n  {outputs_text}\n"
                    "  下次打开 Anki Desktop 时 `dual_track_portal` 插件会自动同步最新模板并分牌组导入（无需手动导入）。",
                    bold=True,
                )
            )
            if any(d["priority"] == "p1" for d in res["decks"]):
                print(
                    ui.fg(
                        ui.SUBTEXT0,
                        "  提示：可在 Anki 中为父牌组「Dual-Track::巩固」单独设低每日新卡上限与宽松目标保留率（如 0.85），所有主题的 P1 串联卡自动继承。",
                    )
                )
        return 0
    except Exception as exc:
        print(f"❌ 导出/推送失败：{exc}", file=sys.stderr)
        return 1


def _cmd_acquire(args: argparse.Namespace) -> int:
    try:
        if args.ingest_pdf:
            res = source_acquire.ingest_local_pdf_whole(
                Path(args.ingest_pdf),
                book_id=args.book_id,
                title=args.title,
                library_db=args.library,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(ui.fg(ui.GREEN, f"✓ 整本解析并入库完成：{res['book_id']} ({res['title']})", bold=True))
            return 0

        if args.ingest_url:
            url = args.ingest_url.strip()
            check = source_acquire.verify_source_url(url)
            fmt = args.format or check.get("format", "pdf")
            final_url = check.get("final_url", url) if check.get("ok") else url
            title = args.title or args.book_id or Path(final_url).stem or "remote-source"
            bid = args.book_id or source_acquire.slugify_book_id(title)
            res = source_acquire.ingest_remote_source(
                final_url,
                book_id=bid,
                title=title,
                fmt=fmt,
                library_db=args.library,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(ui.fg(ui.GREEN, f"✓ 公开一手源已解析入库：{res['book_id']} ({res['title']})", bold=True))
            return 0

        topic = " ".join(args.topic).strip()
        if not topic:
            print("❌ 请提供要寻源的主题，或使用 --ingest-pdf / --ingest-url。", file=sys.stderr)
            return 1

        with ui.Spinner(f"L0/L1/L2 三级寻源中：{topic}…"):
            report = source_acquire.cascade_discover(
                topic,
                include_web=not args.local_only,
                library_db=args.library,
                model=args.heavy_model,
            )

        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

        print(ui.fg(ui.LAVENDER, f"\n=== 寻源报告：{topic} ===\n", bold=True))
        l0 = report["l0_indexed"]
        print(ui.fg(ui.GREEN, f"[L0 已索引书库] 命中 {len(l0)} 条", bold=True))
        for h in l0[:5]:
            print(f"  - {h['book_id']} p.{h['page_no']} | {h.get('title', '')}")

        l1 = report["l1_local_unparsed"]
        print(ui.fg(ui.PEACH, f"\n[L1 本地未解析 PDF（建议整本入库复用）] 命中 {len(l1)} 本", bold=True))
        for item in l1[:6]:
            print(f"  - {item['title']} ({item['size_mb']} MB, {item['source_dir']})")
            print(f"    入库命令: dual_track.py acquire --ingest-pdf \"{item['path']}\" --book-id {item['suggested_book_id']}")

        l2 = report["l2_open_sources"]
        if not args.local_only:
            print(ui.fg(ui.SAPPHIRE, f"\n[L2 官方公开一手源] 发现 {len(l2)} 份", bold=True))
            for item in l2:
                mark = "✓可访问" if item.get("verified") else f"⚠ {item.get('verify_error', '未验证')}"
                print(f"  - [{item['format']}] {item['title']} ({mark})")
                print(f"    URL: {item['url']}")
                if item.get("why"):
                    print(f"    价值: {item['why']}")
                print(f"    入库命令: dual_track.py acquire --ingest-url \"{item['url']}\" --book-id {item['book_id']} --title \"{item['title']}\"")

            paid = report["l2_paid_recommendations"]
            if paid:
                print(ui.fg(ui.SUBTEXT0, "\n[付费经典参考书（可自行导入 MarginNote 后走 L1 整本入库）]"))
                for p in paid:
                    print(f"  - 《{p.get('title', '')}》({p.get('author', '')})：{p.get('why', '')}")
        return 0
    except Exception as exc:
        print(f"❌ 寻源/入库失败：{exc}", file=sys.stderr)
        return 1


def _cmd_validate_cards(args: argparse.Namespace) -> int:
    try:
        path = Path(args.file).expanduser().resolve()
        raw = path.read_text(encoding="utf-8")
        slug = args.slug or path.parent.name
        topic_repo = args.topic_repo or slug
        cards = anki_bridge.parse_and_validate_cards(raw, slug=slug, topic_repo=topic_repo)
        if not args.allow_long:
            lint_errors = anki_bridge.lint_card_conciseness(cards)
            if lint_errors:
                for err in lint_errors:
                    print(f"❌ {err}", file=sys.stderr)
                return 1
        # Normalize in-place when --fix is requested
        if args.fix:
            path.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf-8")
        p0_count = sum(1 for c in cards if anki_bridge.card_priority(c) != "p1")
        p1_count = len(cards) - p0_count
        print(
            f"✓ 校验通过：{len(cards)} 张卡片（P0 主牌组 {p0_count} 张 / P1 巩固 {p1_count} 张）符合 9 字段契约与精简规范。"
        )
        return 0
    except Exception as exc:
        print(f"❌ 校验失败：{exc}", file=sys.stderr)
        return 1


def _query_live_screenpipe_context(slug: str, learn_dir: Path | None) -> list[dict[str, Any]]:
    ctx_bin = Path.home() / ".local" / "bin" / "learn-ctx"
    if not ctx_bin.is_file():
        return []
    cmd = [str(ctx_bin), "query", slug, "--json"]
    if learn_dir is not None:
        cmd.extend(["--learn-dir", str(learn_dir)])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
    except Exception:
        return []
    latest = data.get("latest")
    if not isinstance(latest, dict):
        return []
    audio = "\n".join(data.get("audio") or [])
    a11y = "\n".join(data.get("accessibility") or [])
    ocr = "\n".join(data.get("ocr") or [])
    return [
        {
            "value": {
                **latest,
                "channels": {
                    "audio": audio,
                    "accessibility": a11y,
                    "ocr": ocr,
                },
            }
        }
    ]


def _cmd_handoff(args: argparse.Namespace) -> int:
    paths = staging.get_paths(args.learn_dir)
    sdir = paths["staging_root"] / args.slug
    if not sdir.is_dir():
        print(f"❌ 未找到暂存主题：{sdir}", file=sys.stderr)
        return 1

    meta = (
        json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        if (sdir / "meta.json").is_file()
        else {"term": args.slug, "status": "staging"}
    )
    term = str(meta.get("term") or args.slug)
    recent = _query_live_screenpipe_context(args.slug, args.learn_dir)

    if args.popup:
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()
        ui.set_window_title(f"QuickLearn - Handoff - {term[:36]}")

    print(
        ui.pill("上下文已同步", fg_rgb=ui.BASE, bg_rgb=ui.GREEN, bold=True)
        + "  "
        + ui.fg(ui.TEXT, term, bold=True)
        + "  "
        + ui.fg(ui.OVERLAY0, f"({args.slug})")
    )
    print(ui.fg(ui.SURFACE1, "─" * 60))

    if recent:
        latest = recent[-1].get("value") or {}
        title = str(latest.get("window_name") or latest.get("browser_url") or "(未知页面)")
        app = str(latest.get("app_name") or "App")
        dwell = int(latest.get("dwell_seconds") or 0)
        dur = f"{max(1, round(dwell / 60))} 分钟" if dwell >= 60 else f"{dwell} 秒"
        url = str(latest.get("browser_url") or "")
        print(f"  {ui.fg(ui.SAPPHIRE, '刚看资料：', bold=True)}{title}")
        print(f"  {ui.fg(ui.SUBTEXT0, '来源时长：')}{app} · {dur}")
        if url:
            print(f"  {ui.fg(ui.SUBTEXT0, '页面链接：')}{ui.osc8_link(url, url[:58])}")
        ch = latest.get("channels") if isinstance(latest.get("channels"), dict) else {}
        ch_badges: list[str] = []
        if ch.get("audio"):
            ch_badges.append(f"音频转写 {len(ch['audio'])} 字")
        if ch.get("accessibility"):
            ch_badges.append(f"页面正文 {len(ch['accessibility'])} 字")
        if ch.get("ocr"):
            ch_badges.append(f"画面 OCR {len(ch['ocr'])} 字")
        if ch_badges:
            print(f"  {ui.fg(ui.SUBTEXT0, '同步通道：')}{' · '.join(ch_badges)}")
        preview = (
            str(ch.get("audio") or ch.get("accessibility") or ch.get("ocr") or "").splitlines()[:1]
        )
        if preview:
            print(f"  {ui.fg(ui.SUBTEXT0, '内容预览：')}{preview[0][:110]}")
        elif latest.get("snippets"):
            print(f"  {ui.fg(ui.SUBTEXT0, '屏幕摘录：')}{str(latest['snippets'][0])[:110]}")
        if len(recent) > 1:
            print(ui.fg(ui.OVERLAY0, f"  （累计已同步 {len(recent)} 段外部上下文 → context-timeline.md）"))
    else:
        print(ui.fg(ui.SUBTEXT0, "  暂无 Screenpipe 同步记录，可直接选择下方动作。"))

    dossier_file = sdir / "dossier.md"
    legacy_v0_file = sdir / "v0-draft.md"
    view_target = dossier_file if dossier_file.is_file() else (legacy_v0_file if legacy_v0_file.is_file() else None)
    print(ui.fg(ui.SURFACE1, "─" * 60))
    print(f"  {ui.fg(ui.GREEN, '[a]', bold=True)} 已建立印象，直接归档收工")
    print(f"  {ui.fg(ui.SAPPHIRE, '[q]', bold=True)} 15 秒衔接与自检（基于刚才看的资料）")
    print(f"  {ui.fg(ui.MAUVE, '[e]', bold=True)} 有具体卡点，带上下文进入重线")
    if view_target is not None:
        print(f"  {ui.fg(ui.SUBTEXT0, '[v]')} 查看后台搜集的一手资料 ({view_target.name})")
    print(f"  {ui.fg(ui.OVERLAY0, '[x]')} 稍后再说（关闭弹窗）")

    if not sys.stdin.isatty():
        return 0

    while True:
        try:
            choice = input("\n" + ui.prompt_str()).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return 0

        if choice in {"", "x", "quit", "exit"}:
            return 0
        if choice in {"a", "archive", "done"}:
            staging.update_capture_fields(args.slug, learn_dir=args.learn_dir, status="understood")
            staging.append_steering(sdir, "用户确认已建立基本印象，归档收工。", kind="handoff_archive")
            print(ui.fg(ui.GREEN, f"\n{ui.ICON_CHECK} 已归档为 understood（已建立印象）：{term}", bold=True))
            return 0
        if choice in {"v", "view"} and view_target is not None:
            print("\n" + view_target.read_text(encoding="utf-8"))
            continue
        if choice in {"e", "enter"}:
            _enter_heavy(
                args.slug,
                mode="understand",
                heavy_model=args.heavy_model,
                learn_dir=args.learn_dir,
            )
            return 0
        if choice in {"q", "quiz", "check"}:
            profile = staging.ensure_learner_profile(args.learn_dir)
            prompt = prompts.build_handoff_quick_check_prompt(
                term=term,
                recent_contexts=recent,
                profile=profile,
            )
            with ui.Spinner("正在基于刚才看的资料生成 15 秒衔接…"):
                res = agy_runner.stream_agy_turn(
                    prompt,
                    model=args.light_model,
                    cwd=sdir,
                )
            reply = res.get("response", "")
            conv_id = res.get("conversation_id")
            staging.append_light_log(sdir, "Handoff Quick Check", reply)
            print("\n" + render_light_response(reply, parse_forks=False))
            print(ui.fg(ui.OVERLAY0, "\n可直接回复你的想法，或输入 [a] 归档 / [e] 进重线 / [x] 关闭"))
            while True:
                try:
                    ans = input(ui.prompt_str()).strip()
                except (EOFError, KeyboardInterrupt):
                    return 0
                ans_l = ans.lower()
                if ans_l in {"", "x", "quit", "exit"}:
                    return 0
                if ans_l in {"a", "archive"}:
                    staging.update_capture_fields(args.slug, learn_dir=args.learn_dir, status="understood")
                    staging.append_steering(sdir, "15秒衔接后归档为已建立印象。", kind="handoff_archive")
                    print(ui.fg(ui.GREEN, f"\n{ui.ICON_CHECK} 已归档：{term}", bold=True))
                    return 0
                if ans_l in {"e", "enter"}:
                    _enter_heavy(
                        args.slug,
                        mode="understand",
                        heavy_model=args.heavy_model,
                        learn_dir=args.learn_dir,
                    )
                    return 0
                staging.append_steering(sdir, ans, kind="handoff_reply")
                with ui.Spinner("回应中…"):
                    fu = agy_runner.stream_agy_turn(
                        f"用户回复：{ans}\n请用 3 句以内大白话直接对齐对错或点破缺口，不要长篇大论。",
                        model=args.light_model,
                        conversation_id=conv_id,
                        cwd=sdir,
                    )
                if fu.get("conversation_id"):
                    conv_id = fu["conversation_id"]
                print("\n" + render_light_response(fu.get("response", ""), parse_forks=False))
                staging.append_light_log(sdir, "Handoff Follow-up", fu.get("response", ""))
        else:
            # Treat free-form text as a direct steering note and offer to enter Heavy Track
            staging.append_steering(sdir, choice, kind="handoff_note")
            print(ui.fg(ui.OVERLAY0, "↳ 已记录到 steering.jsonl。输入 [q] 衔接 / [e] 进重线 / [a] 归档 / [x] 退出"))


def _cmd_mn(args: argparse.Namespace) -> int:
    try:
        client = mn_bridge.MNClient()
        action = args.mn_action
        if action == "status":
            st = client.check_connection()
            ctx = client.get_context()
            docs = ctx.get("documents") or []
            focused = next((d for d in docs if isinstance(d, dict) and d.get("focused")), None)
            payload = {
                **st,
                "focused_document": focused.get("title") if focused else None,
                "focused_page": focused.get("page") if focused else None,
                "selected_notes": len(ctx.get("selectedNotes") or []),
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    f"✓ MarginNote {payload['app_version']} (Bridge v{payload['bridge_api_version']}, "
                    f"authorized={payload['authorized']}, routes={payload['route_count']})"
                )
                if payload["focused_document"]:
                    print(
                        f"  当前打开：{payload['focused_document']} (p.{payload['focused_page']}, "
                        f"选中卡片={payload['selected_notes']})"
                    )
            return 0

        if action == "sets":
            sets = client.list_study_sets(args.query or "")
            if args.json:
                print(json.dumps(sets, ensure_ascii=False, indent=2))
            else:
                for s in sets[: args.limit]:
                    print(f"- {s.get('title')} ({s.get('noteCount')} notes) [{s.get('topicid')}]")
            return 0

        if action == "inspect":
            info = client.inspect_study_set(
                args.study_set,
                color_index=args.color,
                sample_limit=args.limit,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(
                    f"学习集：{info['title']} | 脑图节点={info['tree_node_count']} | "
                    f"总笔记={info['note_count']} | 文档数={info['document_count']}"
                )
                print("颜色分布：")
                for c in info["colors"]:
                    print(
                        f"  - idx={c['color_index']} (#{c['color_number']} {c['hex']}): {c['count']}"
                    )
                print(f"抽样卡片（前 {len(info['samples'])} 条）：")
                for sp in info["samples"]:
                    print(
                        f"  - [{sp['noteid'][:10]}] p.{sp['page']} parts={sp['part_kinds']} "
                        f"{sp['title'] or sp['preview']}"
                    )
            return 0

        if action == "page":
            info = client.inspect_page(
                args.book,
                args.page,
                save_images_dir=args.save_dir,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(
                    f"文档：{info['title']} p.{info['page']} | "
                    f"页手写={info['has_page_handwriting']} | 留白={info['blank_count']} | "
                    f"摘录={info['excerpt_count']}"
                )
                for p in info["saved_images"]:
                    print(f"  已保存图：{p}")
                for ex in info["excerpts"][:10]:
                    print(f"  - [{ex['noteid'][:10]}] color={ex['color_index']} {ex['preview']}")
            return 0

        if action == "recent":
            if args.init_baseline:
                res = client.init_baseline(study_set=args.study_set)
                if args.json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                else:
                    print(
                        f"✓ 已建立历史基线：记录 {res['study_sets_indexed']} 个学习集共 "
                        f"{res['seen_note_count']} 张旧卡 → {res['watermark_path']}"
                    )
                    print("  之后跑 `dual_track.py mn recent` 只会显示新划的卡和新写的手写页。")
                return 0

            res = client.scan_recent(
                since=args.since,
                study_set=args.study_set,
                book_query_or_md5=args.book,
                color_index=args.color,
                include_doc_ink=not args.no_doc_ink,
                page_limit=args.page_limit,
                card_limit=args.limit,
                mark_seen=args.mark_seen,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                sets_str = ", ".join(str(s["title"]) for s in res["active_study_sets"]) or "无"
                print(f"最近 {res['since']} 活跃学习集：{sets_str}")
                if not res["has_baseline"]:
                    print("  提示：尚未建立旧账基线；执行 `dual_track.py mn recent --init-baseline` 可屏蔽历史旧卡。")
                print(f"新增卡片：{res['new_cards_total']} 张（显示前 {len(res['new_cards'])} 张）")
                for c in res["new_cards"]:
                    print(
                        f"  - [{c['study_set']}] p.{c['page']} color={c['color_index']} "
                        f"parts={c['part_kinds']} {c['title'] or c['preview']}"
                    )
                    print(f"      → dual_track.py mn pull --note {c['noteid']} --enter understand")
                for rep in res["doc_ink"]:
                    hw_pages = rep["handwriting_pages"]
                    print(
                        f"文档层 PDF 手写/留白：《{rep['book_title']}》"
                        f"（扫描 {rep['scanned_pages']}/{rep['candidate_pages']} 页，命中 {len(hw_pages)} 页）"
                    )
                    for p in hw_pages[:15]:
                        print(
                            f"  - p.{p['page']} hw={len(p['handwriting_ids'])} blanks={p['blank_count']} "
                            f"→ dual_track.py mn pull --book {p['bookmd5']} --page {p['page']} --enter understand"
                        )
                if res["marked_seen"]:
                    print(f"✓ 已更新已读水位线：{res['watermark_path']}")
            return 0

        if action == "pull":
            pulled = client.pull_to_staging(
                note_id=args.note,
                book_query_or_md5=args.book,
                page=args.page,
                learn_dir=args.learn_dir,
            )
            if args.json:
                print(json.dumps(pulled, ensure_ascii=False, indent=2))
            else:
                print(f"✓ 已拉入暂存池：{pulled['slug']} → {pulled['staging_dir']}")
                if pulled.get("primary_image"):
                    print(f"  主图：{pulled['primary_image']}")
                print(f"  下一步：dual_track.py enter {pulled['slug']} --mode understand")
            if args.enter:
                _enter_heavy(
                    pulled["slug"],
                    mode=args.enter,
                    heavy_model=args.heavy_model,
                    learn_dir=args.learn_dir,
                )
            return 0

        return 1
    except Exception as exc:
        print(f"❌ MarginNote Bridge 错误：{exc}", file=sys.stderr)
        return 1


def _cmd_sync_template(args: argparse.Namespace) -> int:
    try:
        res = anki_bridge.sync_template_to_anki(
            template_dir=args.template_dir,
            model_name=args.model_name,
            url=args.anki_url,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"✓ 已同步 anki-open-template → {res['model']} ({res['template']}, {res['action']})")
        return 0
    except Exception as exc:
        print(f"❌ 模板同步失败：{exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Dual-Track Speculative Learning CLI (agy + Gemini)"
    )
    parser.add_argument("--learn-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    pc = sub.add_parser("capture", help="Capture a concept and launch Light + Heavy tracks")
    pc.add_argument("term", nargs="*", help="Concept/term text (or read from stdin)")
    pc.add_argument("--app", default="", help="Frontmost app name")
    pc.add_argument("--title", default="", help="Window/page title")
    pc.add_argument("--url", default="", help="Browser URL if applicable")
    pc.add_argument("--ctx-file", type=Path, default=None, help="Async TSV file containing app/title/url")
    pc.add_argument("--image", type=Path, default=None, help="Screenshot/image file path to explain")
    pc.add_argument("--silent", action="store_true", help="Queue Heavy Track quietly without Light UI")
    pc.add_argument("--ask", action="store_true", help="Prompt interactively for a term/question inside the popup")
    pc.add_argument("--popup", action="store_true", help="Clear screen for clean popup card mode")
    pc.add_argument("--once", action="store_true", help="Print initial Light Track answer and exit")
    pc.add_argument("--no-heavy", action="store_true", help="Run Light Track only (debug)")
    pc.add_argument("--light-model", default=agy_runner.DEFAULT_LIGHT_MODEL)
    pc.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pc.add_argument("--steering-wait", type=float, default=25.0)
    pc.add_argument("--library", type=Path, default=None, help="Book FTS5 library path")
    pc.add_argument("--json", action="store_true")
    pc.set_defaults(func=_cmd_capture)

    pe = sub.add_parser("enter", help="Enter Heavy Track interactive agy TUI for a staged slug")
    pe.add_argument("slug")
    pe.add_argument(
        "--mode",
        choices=["understand", "agile", "task", "probe", "practice"],
        default="understand",
        help="understand (direct explain) | agile (v0->vN counterexample co-construction; alias: task) | probe (socratic quiz) | practice (no-crutch deliberate practice)",
    )
    pe.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pe.set_defaults(func=_cmd_enter)

    pdp = sub.add_parser(
        "practice",
        help="Start no-crutch dual-track deliberate practice (exam / CTF / frontier) for a topic or directory",
    )
    pdp.add_argument("topic", help="Topic repo name, staged slug, local CTF/exercise dir, or new topic name")
    pdp.add_argument("--dry-run", action="store_true", help="Print resolved practice prompt and exit")
    pdp.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pdp.set_defaults(func=_cmd_practice)

    pr = sub.add_parser(
        "resume",
        help="Cold-start hot-recovery for a dormant ~/learn/<topic> repo (git log + skeleton + state.md)",
    )
    pr.add_argument("topic", help="Topic repo name (e.g. formal-verification), slug, or directory path")
    pr.add_argument("--mode", choices=["agile", "understand", "probe", "practice"], default="agile")
    pr.add_argument("--dry-run", action="store_true", help="Print deterministic hot-start snapshot and exit")
    pr.add_argument("--json", action="store_true", help="Output deterministic resume context JSON")
    pr.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pr.set_defaults(func=_cmd_resume)

    pp = sub.add_parser("promote", help="Promote staged concept to ~/learn/<slug>-notes git repo")
    pp.add_argument("slug")
    pp.add_argument("--repo-name", default=None)
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=_cmd_promote)

    pl = sub.add_parser("list", help="List staged & promoted concepts")
    pl.add_argument("--limit", type=int, default=30)
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(func=_cmd_list)

    ps = sub.add_parser("status", help="Inspect heavy worker status and steering events")
    ps.add_argument("slug")
    ps.set_defaults(func=_cmd_status)

    pst = sub.add_parser("stop", help="Stop running background heavy worker(s) cleanly")
    pst.add_argument("slug", nargs="?", default=None)
    pst.add_argument("--all", action="store_true", help="Stop all running heavy workers")
    pst.set_defaults(func=_cmd_stop)

    ppr = sub.add_parser("profile", help="Show ~/learn/learner-profile.md")
    ppr.set_defaults(func=_cmd_profile)

    pk = sub.add_parser(
        "cards",
        help="Draft P0 pain-point + P1 linked consolidation Anki cards and push/export by priority deck",
    )
    pk.add_argument("slug", help="Staged slug, promoted repo name, or topic directory path")
    pk.add_argument("--deck", default=None, help="Target P0 Anki deck (default: Dual-Track::<term>; P1 -> Dual-Track::巩固::<term>)")
    pk.add_argument("--max-cards", type=int, default=6)
    pk.add_argument("--from-json", default=None, help="Load pre-drafted JSON cards instead of calling agy")
    pk.add_argument("--interactive", "-i", action="store_true", help="Open interactive agy session to co-author cards")
    pk.add_argument("--dry-run", action="store_true", help="Draft and preview cards without pushing/exporting")
    pk.add_argument("--yes", "-y", action="store_true", help="Skip interactive confirmation")
    pk.add_argument("--apkg-only", action="store_true", help="Export portable .apkg instead of Anki-Connect/outbox")
    pk.add_argument("--output", default=None, help="Custom .apkg output path")
    pk.add_argument("--outbox-dir", type=Path, default=None, help="Custom Anki outbox directory")
    pk.add_argument("--no-sync-template", action="store_true", help="Do not update Anki note type HTML/CSS")
    pk.add_argument("--template-dir", type=Path, default=None)
    pk.add_argument("--anki-url", default=anki_bridge.DEFAULT_ANKI_CONNECT_URL)
    pk.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pk.add_argument("--json", action="store_true")
    pk.set_defaults(func=_cmd_cards)

    pa = sub.add_parser("acquire", help="L0/L1/L2 source discovery & whole-book / open-source MinerU ingestion")
    pa.add_argument("topic", nargs="*", help="Topic or domain to search for primary sources")
    pa.add_argument("--local-only", action="store_true", help="Only search L0 library + L1 local PDFs")
    pa.add_argument("--ingest-pdf", default=None, help="Whole-book parse and index a local PDF into library.db")
    pa.add_argument("--ingest-url", default=None, help="Parse and index an authoritative remote PDF/HTML URL")
    pa.add_argument("--book-id", default=None, help="Custom book slug when ingesting")
    pa.add_argument("--title", default=None, help="Custom book title when ingesting")
    pa.add_argument("--format", choices=["pdf", "html"], default=None)
    pa.add_argument("--library", type=Path, default=None)
    pa.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pa.add_argument("--json", action="store_true")
    pa.set_defaults(func=_cmd_acquire)

    psync = sub.add_parser("sync-template", help="Sync built anki-open-template HTML/CSS to Anki Desktop")
    psync.add_argument("--model-name", default=None)
    psync.add_argument("--template-dir", type=Path, default=None)
    psync.add_argument("--anki-url", default=anki_bridge.DEFAULT_ANKI_CONNECT_URL)
    psync.add_argument("--json", action="store_true")
    psync.set_defaults(func=_cmd_sync_template)

    pmn = sub.add_parser("mn", help="Read-only MarginNote Agent Bridge inspection & staging pull")
    mn_sub = pmn.add_subparsers(dest="mn_action", required=True)

    pmn_st = mn_sub.add_parser("status", help="Check MarginNote Bridge connection & focused book/page")
    pmn_st.add_argument("--json", action="store_true")
    pmn_st.set_defaults(func=_cmd_mn)

    pmn_sets = mn_sub.add_parser("sets", help="List MarginNote study sets")
    pmn_sets.add_argument("query", nargs="?", default="")
    pmn_sets.add_argument("--limit", type=int, default=30)
    pmn_sets.add_argument("--json", action="store_true")
    pmn_sets.set_defaults(func=_cmd_mn)

    pmn_ins = mn_sub.add_parser("inspect", help="Inspect study set colors, docs, and sample cards")
    pmn_ins.add_argument("study_set", help="Study set title or topicid (e.g. 分析, 代数)")
    pmn_ins.add_argument("--color", type=int, default=None, help="Filter by 0-based colorIndex")
    pmn_ins.add_argument("--limit", type=int, default=8)
    pmn_ins.add_argument("--json", action="store_true")
    pmn_ins.set_defaults(func=_cmd_mn)

    pmn_pg = mn_sub.add_parser("page", help="Inspect excerpts, Pencil ink, and blank sheets on a book page")
    pmn_pg.add_argument("book", help="Book title query or bookmd5")
    pmn_pg.add_argument("page", type=int, help="1-based PDF page number")
    pmn_pg.add_argument("--save-dir", type=Path, default=None, help="Optional dir to save Pencil/blank PNGs")
    pmn_pg.add_argument("--json", action="store_true")
    pmn_pg.set_defaults(func=_cmd_mn)

    pmn_rec = mn_sub.add_parser(
        "recent",
        help="Scan recently modified study sets (--since 7d) + PDF margin handwriting/blanks",
    )
    pmn_rec.add_argument("--since", default="7d", help="Relative window (24h, 7d, 2w, all) or YYYY-MM-DD")
    pmn_rec.add_argument("--study-set", default=None, help="Limit to one study set title or topicid")
    pmn_rec.add_argument("--book", default=None, help="Explicit book title/md5 for PDF handwriting scan")
    pmn_rec.add_argument("--color", type=int, default=None, help="Filter cards by 0-based colorIndex (e.g. 7=red)")
    pmn_rec.add_argument("--no-doc-ink", action="store_true", help="Skip PDF document-level handwriting scan")
    pmn_rec.add_argument("--page-limit", type=int, default=30, help="Max candidate pages to scan for PDF ink")
    pmn_rec.add_argument("--limit", type=int, default=20, help="Max new cards to show")
    pmn_rec.add_argument(
        "--init-baseline",
        action="store_true",
        help="Snapshot all current MarginNote cards as historical baseline so only future additions appear",
    )
    pmn_rec.add_argument("--mark-seen", action="store_true", help="Mark scanned cards & pages as seen in watermark")
    pmn_rec.add_argument("--json", action="store_true")
    pmn_rec.set_defaults(func=_cmd_mn)

    pmn_pull = mn_sub.add_parser("pull", help="Pull selected MN card or book page (+ Pencil PNGs) into _staging/")
    pmn_pull.add_argument("--note", default=None, help="Specific MarginNote card noteid")
    pmn_pull.add_argument("--book", default=None, help="Book title query or bookmd5 (requires --page)")
    pmn_pull.add_argument("--page", type=int, default=None, help="1-based PDF page number")
    pmn_pull.add_argument(
        "--enter",
        choices=["understand", "agile", "task", "probe", "practice"],
        default=None,
        help="Immediately drop into interactive Heavy Track after pulling",
    )
    pmn_pull.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    pmn_pull.add_argument("--json", action="store_true")
    pmn_pull.set_defaults(func=_cmd_mn)

    pval = sub.add_parser("validate-cards", help="Deterministically validate a cards-draft.json file (for agent self-check)")
    pval.add_argument("file", help="Path to cards-draft.json")
    pval.add_argument("--slug", default=None)
    pval.add_argument("--topic-repo", default=None)
    pval.add_argument("--fix", action="store_true", help="Normalize validated 9-field JSON in-place")
    pval.add_argument("--allow-long", action="store_true", help="Skip minimum-information length lint")
    pval.set_defaults(func=_cmd_validate_cards)

    ph = sub.add_parser("handoff", help="Open low-friction handoff card for synced external Screenpipe context")
    ph.add_argument("slug", help="Staged concept slug (e.g. ebpf)")
    ph.add_argument("--popup", action="store_true", help="Clear screen for clean Kitty popup mode")
    ph.add_argument("--light-model", default=agy_runner.DEFAULT_LIGHT_MODEL)
    ph.add_argument("--heavy-model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    ph.set_defaults(func=_cmd_handoff)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
