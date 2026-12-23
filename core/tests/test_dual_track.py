from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import dual_track
import heavy_worker
import prompts
import staging


def test_capture_repeat_hit_tracking_and_steering_bus(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"
    first = staging.record_capture(
        "Speculative Decoding", app="QQ", title="AI Infra 群", learn_dir=learn_dir
    )
    assert first["hit_count"] == 1
    assert first["is_repeat"] is False
    sdir = Path(first["staging_dir"])

    rev1 = staging.append_steering(sdir, "别讲论文推导，讲 vLLM 显存调度", kind="feedback")
    assert rev1 == 1

    second = staging.record_capture(
        "  Speculative   Decoding ", app="Chrome", title="vLLM docs", learn_dir=learn_dir
    )
    assert second["slug"] == first["slug"]
    assert second["hit_count"] == 2
    assert second["is_repeat"] is True
    assert len(second["previous_steering"]) == 1


def test_h1_local_retrieval_finds_learn_repos_and_books(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"
    repo = learn_dir / "c-notes"
    repo.mkdir(parents=True)
    (repo / "README.md").write_text(
        "# C 语言存储管理\n\n## malloc 与空闲链表\nmalloc 返回未初始化内存。\n",
        encoding="utf-8",
    )

    cap = staging.record_capture("malloc", learn_dir=learn_dir)
    sources = staging.run_h1_local_retrieval(
        "malloc",
        Path(cap["staging_dir"]),
        learn_dir=learn_dir,
        library_db=Path.home() / "books_md" / "library.db",
    )
    assert any(r["repo"] == "c-notes" for r in sources["learn_repos"])
    if (Path.home() / "books_md" / "library.db").is_file():
        assert any(h["book_id"] == "kr-c" for h in sources["book_hits"])


def test_heavy_worker_wakes_on_steering_and_resteers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    learn_dir = tmp_path / "learn"
    cap = staging.record_capture("vtable", learn_dir=learn_dir)
    sdir = Path(cap["staging_dir"])
    staging.run_h1_local_retrieval("vtable", sdir, learn_dir=learn_dir)
    staging.append_steering(sdir, "重点讲 C++ 多继承下的布局", kind="feedback")

    calls: list[dict[str, Any]] = []

    def fake_headless(prompt: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"prompt": prompt, "kwargs": kwargs})
        dossier = sdir / "dossier.md"
        if len(calls) == 1:
            dossier.write_text("# vtable · 一手资料档案\n初始来源\n", encoding="utf-8")
            # Simulate user adding a second steering event while H2 was running
            staging.append_steering(sdir, "补上 Rust dyn Trait 对比", kind="feedback")
            return {"conversation_id": "heavy-123", "status": "SUCCESS", "response": "done 1"}
        dossier.write_text("# vtable · 一手资料档案\n含 Rust dyn Trait 一手出处\n", encoding="utf-8")
        return {"conversation_id": "heavy-123", "status": "SUCCESS", "response": "done 2"}

    monkeypatch.setattr(heavy_worker.agy_runner, "run_agy_headless", fake_headless)
    rc = heavy_worker.run_heavy_worker(
        sdir, steering_wait=0.0, notify=False, learn_dir=learn_dir
    )
    assert rc == 0
    assert len(calls) == 2
    assert calls[1]["kwargs"]["conversation_id"] == "heavy-123"
    assert not (sdir / "v0-draft.md").exists()
    assert "Rust dyn Trait" in (sdir / "dossier.md").read_text(encoding="utf-8")
    st = staging.read_heavy_status(sdir)
    assert st["state"] == "ready"
    assert st["heavy_conv_id"] == "heavy-123"
    assert st["steering_rev"] == 2


def test_promote_creates_git_repo_with_readme_dossier_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "CI Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "ci@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "CI Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "ci@example.com")
    learn_dir = tmp_path / "learn"
    cap = staging.record_capture("Sticky Bit", learn_dir=learn_dir)
    sdir = Path(cap["staging_dir"])
    (sdir / "dossier.md").write_text("# Sticky Bit · 一手资料档案\n\nPOSIX.1-2024\n", encoding="utf-8")

    repo = staging.promote_to_learn_repo(cap["slug"], learn_dir=learn_dir)
    assert (repo / ".git").is_dir()
    assert (repo / "README.md").is_file()
    assert (repo / "sources-dossier.md").is_file()
    assert (repo / "state.md").is_file()
    assert "POSIX.1-2024" in (repo / "sources-dossier.md").read_text(encoding="utf-8")


def test_fork_parser_cjk_wrap_and_prompt_builders() -> None:
    sample = (
        "本质：Karabiner-Elements 是 macOS 下的内核/驱动级键盘定制工具，通过虚拟 HID 设备拦截并重写底层按键事件流。\n"
        "动机：原生修饰键互换功能极弱。\n"
        "坐标：macOS IOKit/DriverKit 层。\n\n"
        "1. 底层实现与汇编\n"
        "- `[2] 工程避坑`\n"
        "3. 对比 malloc\n"
    )
    forks = dual_track._extract_forks(sample)
    assert forks == {
        "1": "底层实现与汇编",
        "2": "工程避坑",
        "3": "对比 malloc",
    }
    rendered = dual_track.render_light_response(sample, parse_forks=True)
    assert "**" not in rendered
    assert "本质" in rendered
    # Every wrapped line stays within comfortable CJK reading width
    import ui

    for line in rendered.splitlines():
        assert ui.display_width(line) <= 62

    # Follow-up numbered lists must NOT be hijacked into a fork box, while a/b subforks parse cleanly
    followup_text = (
        "具体做法：\n1. 先固定证据链\n2. 再比对条款\n\n"
        "a. 举证责任倒置在哪些情况触发？\n"
        "b. 协商一致和违法解除的赔偿差在哪？\n"
    )
    assert dual_track._extract_subforks(followup_text) == {
        "a": "举证责任倒置在哪些情况触发？",
        "b": "协商一致和违法解除的赔偿差在哪？",
    }
    followup_rendered = dual_track.render_light_response(followup_text, parse_forks=False)
    assert "╭─" not in followup_rendered
    assert "继续浅追" in followup_rendered

    # Docked branch quick-list above prompt marks explored vs pending branches
    footer = ui.render_footer(
        "ready",
        forks={"1": "上层怎么用", "2": "常见坑与取舍", "3": "底层机制"},
        explored={"1"},
    )
    assert "上层怎么用" in footer and "常见坑与取舍" in footer and "底层机制" in footer

    p = prompts.build_light_initial_prompt(
        "calloc",
        {"app": "QQ", "title": "群聊"},
        {"is_repeat": False},
        {"book_hits": [], "learn_repos": []},
        "profile",
    )
    assert "200 中文字" in p
    assert "设计空间坐标" in p


def test_heavy_enter_prompt_includes_light_log_when_present(tmp_path: Path) -> None:
    sdir = tmp_path / "苏格拉底教学法"
    sdir.mkdir()
    (sdir / "dossier.md").write_text("# dossier\n", encoding="utf-8")

    _, prompt_without = dual_track._build_heavy_enter_prompt("苏格拉底教学法", sdir, mode="understand")
    assert "dossier.md" in prompt_without
    assert "steering.jsonl" in prompt_without
    assert "light-log.md" not in prompt_without

    (sdir / "light-log.md").write_text("### Light (Initial)\n示例回答\n", encoding="utf-8")
    _, prompt_with = dual_track._build_heavy_enter_prompt("苏格拉底教学法", sdir, mode="understand")
    assert "light-log.md" in prompt_with
    assert "跳过轻线里重复的基础铺垫" in prompt_with

    (sdir / "capture.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    _, prompt_with_img = dual_track._build_heavy_enter_prompt("截图测试", sdir, mode="understand")
    assert "capture.png" in prompt_with_img

    # All Heavy Track modes load hand-written guided-concept-learning as SSOT (never layered-use-learning),
    # include Turn 1 prereq check, promote target, and silent P0/P1 card protocol without duplicating SKILL.md prose
    for mode in ("understand", "agile", "task", "probe"):
        _, mp = dual_track._build_heavy_enter_prompt("对偶空间", sdir, mode=mode, slug="dual-space")
        assert "guided-concept-learning/SKILL.md" in mp
        assert "layered-use-learning" not in mp
        assert "本层给你的抽象契约" not in mp
        assert "Use Mode" not in mp
        assert "唯一真源" in mp
        assert "熟 / 模糊 / 不了解" in mp
        assert "【候选复习卡】" in mp
        assert "Dual-Track::巩固::对偶空间" in mp
        assert "validate-cards cards-draft.json --slug dual-space" in mp
        assert "cards dual-space --from-json cards-draft.json -y" in mp
        assert "mindmap" in mp
    _, agile_prompt = dual_track._build_heavy_enter_prompt("对偶空间", sdir, mode="agile", slug="dual-space")
    assert "promote dual-space" in agile_prompt
    assert "严禁在 `_staging/` 目录里嵌套建 `notes/`" in agile_prompt
    assert "随时可切到模式一" in agile_prompt
    _, direct_prompt = dual_track._build_heavy_enter_prompt("对偶空间", sdir, mode="understand", slug="dual-space")
    assert "随时可切到模式二" in direct_prompt

    light_img_prompt = prompts.build_light_initial_prompt(
        "截图测试",
        {"app": "Safari", "title": "论文"},
        {"is_repeat": False},
        {"book_hits": [], "learn_repos": []},
        "profile",
        image_path=sdir / "capture.png",
    )
    assert "read_file" in light_img_prompt
    assert str(sdir / "capture.png") in light_img_prompt

    h2_img_prompt = prompts.build_heavy_h2_prompt(
        term="截图测试",
        context={"app": "Safari"},
        sources={"book_hits": [], "learn_repos": []},
        steering_events=[],
        profile="profile",
        staging_dir=sdir,
    )
    assert "capture.png" in h2_img_prompt


def test_enter_heavy_always_starts_clean_session_and_resume_extracts_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "CI Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "ci@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "CI Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "ci@example.com")

    learn_dir = tmp_path / "learn"
    cap = staging.record_capture("红黑树", learn_dir=learn_dir)
    sdir = Path(cap["staging_dir"])
    staging.write_heavy_status(sdir, "ready", heavy_conv_id="bg-dossier-worker-999")
    staging.update_capture_fields(cap["slug"], learn_dir=learn_dir, heavy_conv_id="bg-dossier-worker-999")

    launched: list[dict[str, Any]] = []

    def fake_exec(**kwargs: Any) -> None:
        launched.append(kwargs)

    monkeypatch.setattr(dual_track.agy_runner, "exec_interactive_agy", fake_exec)
    dual_track._enter_heavy(cap["slug"], mode="agile", heavy_model="gemini-4-neon-high", learn_dir=learn_dir)
    assert len(launched) == 1
    # Must NEVER inherit background H2 dossier worker conversation_id
    assert launched[0]["conversation_id"] is None

    # Test deterministic cold-start resume snapshot on a promoted repo
    repo = staging.promote_to_learn_repo(cap["slug"], learn_dir=learn_dir)
    (repo / "README.md").write_text(
        "# 红黑树 · 敏捷学习笔记\n\n## 动机\nBST 在递增插入时退化为链表。\n\n## 模型\n很长的正文细节…\n\n## 缺口清单\n- 内在矛盾：多键节点指针难写\n",
        encoding="utf-8",
    )
    (repo / "state.md").write_text(
        "## Reality Map\n- blocks: 删除时的双黑修复\n- fuzzy: 2-3树与红边对应\n",
        encoding="utf-8",
    )
    ctx = staging.build_resume_context(repo, slug="红黑树", learn_dir=learn_dir)
    assert ctx["term"] == "红黑树 · 敏捷学习笔记"
    assert ctx["git_log"]
    assert "删除时的双黑修复" in ctx["state_md"]
    assert "## 动机" in ctx["readme_skeleton"]
    assert "## 缺口清单" in ctx["readme_skeleton"]
    assert "很长的正文细节" not in ctx["readme_skeleton"]

    snap = staging.format_resume_snapshot(ctx)
    assert "热启动快照" in snap
    assert "删除时的双黑修复" in snap

    _, resume_prompt = dual_track._build_resume_enter_prompt(ctx, mode="agile")
    assert "严禁让我从头重读整篇初学长文" in resume_prompt
    assert "1–2 道遇阻即停的轻探针" in resume_prompt
    assert "【候选复习卡】" in resume_prompt
    assert "- terms:" in resume_prompt

    _, agile_prompt = dual_track._build_heavy_enter_prompt("物理层编码", sdir, mode="agile")
    assert "原型期延迟式术语集中校准" in agile_prompt
    assert "领域标准术语" in agile_prompt

    _, practice_prompt = dual_track._build_heavy_enter_prompt("虚拟内存", sdir, mode="practice", slug="vm")
    assert "deliberate-practice/SKILL.md" in practice_prompt
    assert "母题" in practice_prompt
    assert "priority::p0_misconception" in practice_prompt

    h2_prompt = prompts.build_heavy_h2_prompt(
        term="虚拟内存",
        context={"app": "Terminal"},
        sources={"book_hits": [], "learn_repos": []},
        steering_events=[],
        profile="profile",
        staging_dir=sdir,
    )
    assert "反直觉" not in h2_prompt
