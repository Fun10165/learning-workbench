#!/usr/bin/env python3
"""Environment health checker for learning-workbench (macOS & cross-platform core).

Checks required runtime components (core venv, `agy` CLI, Kitty/Ghostty popup terminal,
`~/.local/bin/learn-capture`, Karabiner rules, `guided-concept-learning` skill) and
optional accelerators/integrations (`agy-warm` daemon, `learner-profile.md`, Anki
template/add-on/AnkiConnect, Go `learn-ctx`, MarginNote Bridge).

Usage:
    python3 scripts/doctor.py
    python3 scripts/doctor.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = ROOT / "core"


@dataclass(frozen=True)
class CheckResult:
    name: str
    required: bool
    status: str  # "OK" | "WARN" | "INFO" | "FAIL"
    detail: str
    fix: str = ""


def _find_binary(name: str, home: Path, extra_dirs: Sequence[Path] = ()) -> Path | None:
    found = shutil.which(name)
    if found:
        return Path(os.path.normpath(found))
    candidates = [
        home / ".local" / "bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
        *[(d / name) for d in extra_dirs],
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def _ping_agy_warm(socket_path: Path, timeout: float = 0.35) -> dict[str, Any] | None:
    if not socket_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(socket_path))
            s.sendall(b'{"action":"ping"}\n')
            raw = s.recv(4096).decode("utf-8", errors="ignore").strip()
            return json.loads(raw) if raw else None
    except (OSError, json.JSONDecodeError):
        return None


def _probe_ankiconnect(url: str, timeout: float = 0.3) -> int | None:
    req = urllib.request.Request(
        url,
        data=json.dumps({"action": "version", "version": 6}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(payload, dict) and payload.get("error") is None:
                res = payload.get("result")
                return int(res) if isinstance(res, int) else 6
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _find_popup_terminal(app_roots: Sequence[Path]) -> Path | None:
    rel_paths = (
        Path("kitty.app/Contents/MacOS/kitty"),
        Path("Ghostty.app/Contents/MacOS/ghostty"),
    )
    for root in app_roots:
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
    return None


def _find_anki_template_dir(home: Path, repo_root: Path) -> Path | None:
    env_dir = os.environ.get("ANKI_OPEN_TEMPLATE_DIR")
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.extend(
        [
            repo_root.parent / "agile-learning-example" / "anki-open-template",
            home / "Developer" / "agile-learning-example" / "anki-open-template",
        ]
    )
    required = ("front.html", "back.html", "styles.css")
    for cand in candidates:
        if cand.is_dir() and all((cand / f).is_file() for f in required):
            return cand
    return None


def run_checks(
    *,
    home: Path | None = None,
    repo_root: Path = ROOT,
    app_roots: Sequence[Path] | None = None,
    check_network: bool = True,
    check_path_binaries: bool = True,
) -> list[CheckResult]:
    """Run all deterministic environment checks without mutating anything."""
    base_home = (home or Path.home()).expanduser()
    core_dir = repo_root / "core"
    results: list[CheckResult] = []

    # 1. Core Python venv
    venv_py = core_dir / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        results.append(CheckResult("core_venv", True, "OK", f"核心虚拟环境就绪：{venv_py}"))
    else:
        results.append(
            CheckResult(
                "core_venv",
                True,
                "FAIL",
                f"未找到 {venv_py}",
                fix="cd core && uv sync --frozen",
            )
        )

    # 2. agy CLI
    if check_path_binaries:
        agy_bin = _find_binary("agy", base_home)
    else:
        cand = base_home / ".local" / "bin" / "agy"
        agy_bin = cand if (cand.is_file() and os.access(cand, os.X_OK)) else None
    if agy_bin is not None:
        results.append(CheckResult("agy_cli", True, "OK", f"已找到 agy：{agy_bin}"))
    else:
        results.append(
            CheckResult(
                "agy_cli",
                True,
                "FAIL",
                "未在 PATH 或 ~/.local/bin 中找到 agy CLI",
                fix="安装 Antigravity CLI（agy）并完成登录后重试",
            )
        )

    # 3. Popup terminal (Kitty or Ghostty)
    roots = list(app_roots) if app_roots is not None else [Path("/Applications"), base_home / "Applications"]
    term_bin = _find_popup_terminal(roots)
    if term_bin is not None:
        results.append(CheckResult("popup_terminal", True, "OK", f"弹窗终端就绪：{term_bin}"))
    else:
        results.append(
            CheckResult(
                "popup_terminal",
                True,
                "FAIL",
                "未在 /Applications 找到 Kitty 或 Ghostty（快捷键弹窗必需）",
                fix="brew install --cask kitty",
            )
        )

    # 4. ~/.local/bin/learn-capture launcher
    capture_bin = base_home / ".local" / "bin" / "learn-capture"
    if capture_bin.is_file() and os.access(capture_bin, os.X_OK):
        results.append(CheckResult("learn_capture", True, "OK", f"入口脚本就绪：{capture_bin}"))
    else:
        results.append(
            CheckResult(
                "learn_capture",
                True,
                "FAIL",
                f"未找到可执行入口：{capture_bin}",
                fix="python3 scripts/install.py --apply",
            )
        )

    # 5. Karabiner rules
    karabiner_json = base_home / ".config" / "karabiner" / "karabiner.json"
    karabiner_asset = (
        base_home
        / ".config"
        / "karabiner"
        / "assets"
        / "complex_modifications"
        / "learning-workbench.json"
    )
    karabiner_active = False
    if karabiner_json.is_file():
        try:
            karabiner_active = "learn-capture" in karabiner_json.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            karabiner_active = False
    if karabiner_active:
        results.append(CheckResult("karabiner_rules", True, "OK", f"Karabiner 已启用 learn-capture 快捷键（{karabiner_json}）"))
    elif karabiner_asset.is_file():
        results.append(
            CheckResult(
                "karabiner_rules",
                True,
                "WARN",
                f"快捷键规则已写入 {karabiner_asset}，但尚未并入 karabiner.json",
                fix="在 Karabiner-Elements -> Complex Modifications 启用 'Learning Workbench Hotkeys'，或执行 python3 scripts/install.py --apply --merge-karabiner",
            )
        )
    else:
        results.append(
            CheckResult(
                "karabiner_rules",
                True,
                "FAIL",
                "尚未安装 Karabiner 快捷键规则",
                fix="python3 scripts/install.py --apply --merge-karabiner",
            )
        )

    # 6. Companion core skill (guided-concept-learning)
    skills_root = base_home / ".gemini" / "config" / "skills"
    gcl_skill = skills_root / "guided-concept-learning" / "SKILL.md"
    if gcl_skill.is_file():
        linked_names = sorted(p.parent.name for p in skills_root.glob("*/SKILL.md"))
        results.append(
            CheckResult(
                "core_skills",
                True,
                "OK",
                f"已链接核心学习 Skill（{len(linked_names)} 个：{', '.join(linked_names[:6])}）",
            )
        )
    else:
        results.append(
            CheckResult(
                "core_skills",
                True,
                "FAIL",
                f"未找到 {gcl_skill}（重线深度讲解依赖它）",
                fix="git clone https://github.com/Fun10165/agile-learning-example.git ../agile-learning-example && python3 scripts/install.py --apply",
            )
        )

    # 7. Optional: agy-warm standby daemon
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or (base_home / ".cache"))
    sock_path = cache_home / "learning-workbench" / "agy-warm.sock"
    warm_info = _ping_agy_warm(sock_path) if check_network else None
    if warm_info and warm_info.get("ok"):
        model_label = warm_info.get("model") or "unknown"
        ready_label = "standby 已热机" if warm_info.get("standby_ready") else "正在补热"
        results.append(
            CheckResult(
                "agy_warm_daemon",
                False,
                "OK",
                f"agy-warm 常驻池在线（model={model_label}，{ready_label}）",
            )
        )
    else:
        results.append(
            CheckResult(
                "agy_warm_daemon",
                False,
                "WARN",
                "agy-warm 预热服务未运行（首次轻线弹窗会多 ~5 秒冷启动，但功能仍可用）",
                fix="python3 scripts/install.py --apply --with-launchagents --load",
            )
        )

    # 8. Optional: learner-profile.md
    learn_dir = Path(os.environ.get("DUAL_TRACK_LEARN_DIR") or (base_home / "learn")).expanduser()
    profile_path = learn_dir / "learner-profile.md"
    if profile_path.is_file():
        results.append(CheckResult("learner_profile", False, "OK", f"个人学习画像就绪：{profile_path}"))
    else:
        results.append(
            CheckResult(
                "learner_profile",
                False,
                "INFO",
                f"尚未生成 {profile_path}（首次划词/提问会自动创建，可按个人偏好编辑）",
            )
        )

    # 9. Optional: anki-open-template built assets
    tmpl_dir = _find_anki_template_dir(base_home, repo_root)
    if tmpl_dir is not None:
        results.append(CheckResult("anki_template", False, "OK", f"Anki 多题型模板已就绪：{tmpl_dir}"))
    else:
        results.append(
            CheckResult(
                "anki_template",
                False,
                "INFO",
                "未检测到 anki-open-template（仅导出 Anki 卡片时需要）",
                fix="在 agile-learning-example 目录执行 git submodule update --init",
            )
        )

    # 10. Optional: Anki Desktop add-on + AnkiConnect
    addon_dest = base_home / "Library" / "Application Support" / "Anki2" / "addons21" / "dual_track_portal"
    if addon_dest.exists():
        ac_ver = (
            _probe_ankiconnect(os.environ.get("ANKI_CONNECT_URL", "http://127.0.0.1:8765"))
            if check_network
            else None
        )
        ac_note = f"AnkiConnect v{ac_ver} 在线" if ac_ver is not None else "Anki 未启动（导卡会自动排队到 outbox，下次开 Anki 秒入库）"
        results.append(CheckResult("anki_integration", False, "OK", f"Anki 插件已链接（{ac_note}）"))
    else:
        results.append(
            CheckResult(
                "anki_integration",
                False,
                "INFO",
                "未链接 Anki dual_track_portal 插件（未装 Anki Desktop 可忽略）",
                fix="安装 Anki Desktop 与 AnkiConnect（插件码 2055492159）后运行 python3 scripts/install.py --apply",
            )
        )

    # 11. Optional: Go learn-ctx binary
    ctx_bin = base_home / ".local" / "bin" / "learn-ctx"
    if ctx_bin.is_file() and os.access(ctx_bin, os.X_OK):
        results.append(CheckResult("learn_ctx_bin", False, "OK", f"可选上下文工具就绪：{ctx_bin}"))
    else:
        results.append(
            CheckResult(
                "learn_ctx_bin",
                False,
                "INFO",
                "未编译可选 Go 工具 learn-ctx（仅使用 Screenpipe/窗口监听时需要）",
                fix="brew install go && python3 scripts/install.py --apply",
            )
        )

    # 12. Optional: MarginNote Bridge token presence (never read token content)
    mn_token = base_home / ".config" / "mn-bridge" / "token"
    if mn_token.is_file():
        results.append(CheckResult("mn_bridge", False, "OK", "已检测到 MarginNote Bridge 本地凭证"))
    else:
        results.append(
            CheckResult(
                "mn_bridge",
                False,
                "INFO",
                "未配置 MarginNote Bridge（不使用 MarginNote 5 可忽略）",
            )
        )

    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check learning-workbench local setup health")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    parser.add_argument("--home", type=Path, default=None, help="Override HOME directory (testing)")
    parser.add_argument("--no-network", action="store_true", help="Skip live daemon/socket/HTTP probes")
    args = parser.parse_args(argv)

    results = run_checks(home=args.home, check_network=not args.no_network)
    required_failures = [r for r in results if r.required and r.status == "FAIL"]

    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": not required_failures,
                    "required_failures": len(required_failures),
                    "checks": [asdict(r) for r in results],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if required_failures else 0

    print("Learning Workbench Doctor\n")
    print("核心必需项：")
    for r in results:
        if not r.required:
            continue
        print(f"  [{r.status:4s}] {r.name}: {r.detail}")
        if r.fix:
            print(f"         -> 修复：{r.fix}")

    print("\n加速与可选增强项：")
    for r in results:
        if r.required:
            continue
        print(f"  [{r.status:4s}] {r.name}: {r.detail}")
        if r.fix and r.status != "OK":
            print(f"         -> 建议：{r.fix}")

    print()
    if required_failures:
        print(f"检查未通过：{len(required_failures)} 个核心项缺失，按上方修复命令处理后重跑 python3 scripts/doctor.py。")
        return 1
    print("核心环境全部就绪！可以按 右⌘+K 立即弹窗体验。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
