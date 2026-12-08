#!/usr/bin/env python3
"""One-command local installer for learning-workbench (dry-run by default).

Links ~/.local/bin launchers, optionally builds the macOS Go `learn-ctx` binary,
links companion `agile-learning-example` skills into ~/.gemini/config/skills,
links the Anki Desktop `dual_track_portal` add-on, installs Karabiner-Elements
complex-modification rules (and migrates legacy paths with .bak backups), and
renders LaunchAgent plist templates (core `agy-warm` vs optional daemons).

Usage:
    python3 scripts/install.py
    python3 scripts/install.py --apply
    python3 scripts/install.py --apply --merge-karabiner --with-launchagents --load
    python3 scripts/install.py --apply --with-launchagents --with-optional-agents
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = ROOT / "core"
MACOS_DIR = ROOT / "os" / "macos"
MACOS_BIN_DIR = MACOS_DIR / "bin"
LEARN_CTX_DIR = MACOS_DIR / "learn-ctx"
KARABINER_TMPL = MACOS_DIR / "karabiner-rule.template.json"
LAUNCHAGENTS_TMPL_DIR = MACOS_DIR / "launchagents"

CORE_LAUNCHAGENT_TEMPLATES = ("com.dualtrack.agy-warm.plist.tmpl",)
OPTIONAL_LAUNCHAGENT_TEMPLATES = (
    "com.dualtrack.learn-watcher.plist.tmpl",
    "com.dualtrack.deepseek-asr-proxy.plist.tmpl",
    "com.screenpipe.agent.plist.tmpl",
)


def _backup_file(path: Path, ts: str) -> Path:
    backup = path.with_name(f"{path.name}.bak.{ts}")
    shutil.copy2(path, backup)
    return backup


def _ensure_symlink(src: Path, dest: Path, *, apply: bool, ts: str) -> str:
    if dest.is_symlink() and dest.resolve() == src.resolve():
        return f"OK      {dest} -> {src}"
    if dest.is_symlink():
        msg = f"RELINK  {dest} -> {src} (was {dest.readlink()})"
        if apply:
            dest.unlink()
            dest.symlink_to(src)
        return msg
    if dest.exists():
        backup = dest.with_name(f"{dest.name}.bak.{ts}")
        msg = f"BACKUP  {dest} -> {backup} && LINK {dest} -> {src}"
        if apply:
            dest.rename(backup)
            dest.symlink_to(src)
        return msg
    msg = f"LINK    {dest} -> {src}"
    if apply:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(src)
    return msg


def install_launchers(local_bin: Path, *, apply: bool, ts: str) -> list[str]:
    actions: list[str] = []
    if apply:
        local_bin.mkdir(parents=True, exist_ok=True)
    for name in ("learn-capture", "learn-handoff", "learn-screenpipe"):
        src = MACOS_BIN_DIR / name
        if src.is_file():
            actions.append(_ensure_symlink(src, local_bin / name, apply=apply, ts=ts))
    return actions


def build_learn_ctx(local_bin: Path, *, apply: bool, ts: str) -> list[str]:
    actions: list[str] = []
    target_bin = local_bin / "learn-ctx"
    go_bin = shutil.which("go") or (
        "/opt/homebrew/bin/go" if Path("/opt/homebrew/bin/go").is_file() else ""
    )
    if not go_bin:
        return ["SKIP    go not found; skipping optional os/macos/learn-ctx build"]
    actions.append(f"BUILD   {LEARN_CTX_DIR} -> {target_bin}")
    if apply:
        local_bin.mkdir(parents=True, exist_ok=True)
        tmp_bin = local_bin / "learn-ctx.new"
        env = os.environ.copy()
        env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
        subprocess.run(
            [go_bin, "build", "-o", str(tmp_bin), "."],
            cwd=str(LEARN_CTX_DIR),
            env=env,
            check=True,
        )
        tmp_bin.replace(target_bin)
    actions.append(_ensure_symlink(target_bin, local_bin / "learn-watch", apply=apply, ts=ts))
    return actions


def resolve_skills_repo(
    explicit: Path | None = None,
    *,
    home: Path | None = None,
    repo_root: Path = ROOT,
) -> Path | None:
    """Locate sibling or ~/Developer/agile-learning-example companion repository."""
    base_home = (home or Path.home()).expanduser()
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit.expanduser())
    else:
        candidates.extend(
            [
                repo_root.parent / "agile-learning-example",
                base_home / "Developer" / "agile-learning-example",
            ]
        )
    for cand in candidates:
        if cand.is_dir() and any(
            p.parent.name != "anki-open-template" for p in cand.glob("*/SKILL.md")
        ):
            return cand.resolve()
    return None


def link_companion_skills(
    *,
    home: Path | None = None,
    skills_repo: Path | None = None,
    apply: bool,
    ts: str,
    repo_root: Path = ROOT,
) -> list[str]:
    base_home = (home or Path.home()).expanduser()
    found = resolve_skills_repo(skills_repo, home=base_home, repo_root=repo_root)
    if found is None:
        return [
            "SKIP    agile-learning-example not found; clone it next to this repo "
            "or pass --skills-repo <path> so Heavy Track can load guided-concept-learning"
        ]

    actions: list[str] = []
    target_dir = base_home / ".gemini" / "config" / "skills"
    skill_dirs = sorted(
        p.parent for p in found.glob("*/SKILL.md") if p.parent.name != "anki-open-template"
    )
    for src in skill_dirs:
        actions.append(_ensure_symlink(src, target_dir / src.name, apply=apply, ts=ts))

    tmpl_dir = Path(
        os.environ.get("ANKI_OPEN_TEMPLATE_DIR") or str(found / "anki-open-template")
    ).expanduser()
    required_assets = ("front.html", "back.html", "styles.css")
    if tmpl_dir.is_dir() and all((tmpl_dir / f).is_file() for f in required_assets):
        actions.append(f"OK      anki-open-template built assets ready at {tmpl_dir}")
    else:
        actions.append(
            f"HINT    anki-open-template assets not found at {tmpl_dir} "
            "(optional; run `git submodule update --init` inside agile-learning-example for Anki export)"
        )
    return actions


def install_anki_addon(*, home: Path | None = None, apply: bool, ts: str) -> list[str]:
    base_home = (home or Path.home()).expanduser()
    addons_dir = base_home / "Library" / "Application Support" / "Anki2" / "addons21"
    if not addons_dir.is_dir():
        return [f"SKIP    Anki addons21 directory not found at {addons_dir} (optional)"]
    src = CORE_DIR / "anki_addon"
    dest = addons_dir / "dual_track_portal"
    return [_ensure_symlink(src, dest, apply=apply, ts=ts)]


def _render_karabiner_template(home: Path) -> str:
    return KARABINER_TMPL.read_text(encoding="utf-8").replace("{{HOME}}", str(home))


def _merge_rules_into_karabiner_json(
    karabiner_json: Path,
    rendered_text: str,
    *,
    apply: bool,
    ts: str,
) -> list[str]:
    if not karabiner_json.is_file():
        return [
            f"HINT    {karabiner_json} not found yet; launch Karabiner-Elements once, "
            "then enable 'Learning Workbench Hotkeys' in Complex Modifications"
        ]
    try:
        cfg = json.loads(karabiner_json.read_text(encoding="utf-8"))
        bundle = json.loads(rendered_text)
    except json.JSONDecodeError as exc:
        return [f"WARN    cannot parse Karabiner JSON ({exc.msg}); skipping merge"]

    profiles = cfg.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        return [f"WARN    {karabiner_json} has no profiles; enable the asset rule via Karabiner UI"]

    target_profile = next(
        (p for p in profiles if isinstance(p, dict) and p.get("selected")),
        profiles[0],
    )
    cm = target_profile.setdefault("complex_modifications", {})
    existing_rules = cm.setdefault("rules", [])
    if not isinstance(existing_rules, list):
        return [f"WARN    invalid complex_modifications.rules in {karabiner_json}"]

    existing_descs = {
        str(r.get("description") or "") for r in existing_rules if isinstance(r, dict)
    }
    incoming_rules = [r for r in bundle.get("rules") or [] if isinstance(r, dict)]
    to_add = [r for r in incoming_rules if str(r.get("description") or "") not in existing_descs]
    if not to_add:
        return [f"OK      {karabiner_json} already includes all {len(incoming_rules)} Learning Workbench rules"]

    msg = (
        f"MERGE   {karabiner_json}: add {len(to_add)} Learning Workbench rule(s) "
        f"into profile '{target_profile.get('name', 'Default')}' (with .bak.{ts})"
    )
    if apply:
        _backup_file(karabiner_json, ts)
        existing_rules.extend(to_add)
        karabiner_json.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=4) + "\n",
            encoding="utf-8",
        )
    return [msg]


def install_karabiner_rules(
    *,
    home: Path | None = None,
    apply: bool,
    ts: str,
    merge: bool = False,
) -> list[str]:
    """Install Karabiner complex-modification asset file, migrate legacy paths, and optionally merge."""
    base_home = (home or Path.home()).expanduser()
    actions: list[str] = []

    if KARABINER_TMPL.is_file():
        rendered = _render_karabiner_template(base_home)
        asset_dest = (
            base_home
            / ".config"
            / "karabiner"
            / "assets"
            / "complex_modifications"
            / "learning-workbench.json"
        )
        if asset_dest.is_file() and asset_dest.read_text(encoding="utf-8") == rendered:
            actions.append(f"OK      {asset_dest} up to date")
        else:
            actions.append(f"RENDER  {KARABINER_TMPL.name} -> {asset_dest}")
            if apply:
                asset_dest.parent.mkdir(parents=True, exist_ok=True)
                if asset_dest.is_file():
                    _backup_file(asset_dest, ts)
                asset_dest.write_text(rendered, encoding="utf-8")
    else:
        rendered = ""

    karabiner_json = base_home / ".config" / "karabiner" / "karabiner.json"
    if karabiner_json.is_file():
        text = karabiner_json.read_text(encoding="utf-8")
        old_cmd = f"{base_home}/Developer/dual-track-learn/bin/learn-capture"
        new_cmd = f"{base_home}/.local/bin/learn-capture"
        if old_cmd in text:
            actions.append(f"UPDATE  {karabiner_json}: {old_cmd} -> {new_cmd} (with .bak.{ts})")
            if apply:
                _backup_file(karabiner_json, ts)
                karabiner_json.write_text(text.replace(old_cmd, new_cmd), encoding="utf-8")
        elif new_cmd in text:
            actions.append(f"OK      {karabiner_json} already uses portable learn-capture path")
        elif not merge:
            actions.append(
                f"HINT    enable 'Learning Workbench Hotkeys' in Karabiner-Elements -> "
                f"Complex Modifications -> Add your own rule (or re-run with --merge-karabiner)"
            )

    if merge and rendered:
        actions.extend(
            _merge_rules_into_karabiner_json(karabiner_json, rendered, apply=apply, ts=ts)
        )
    elif not karabiner_json.is_file():
        actions.append(
            f"HINT    {karabiner_json} not found yet; install & open Karabiner-Elements, "
            "then enable 'Learning Workbench Hotkeys' in Complex Modifications"
        )
    return actions


def migrate_karabiner(*, home: Path | None = None, apply: bool, ts: str) -> list[str]:
    """Backwards-compatible alias for installing/migrating Karabiner rules."""
    return install_karabiner_rules(home=home, apply=apply, ts=ts, merge=False)


def _format_extra_env_xml(
    *,
    light_model: str | None = None,
    heavy_model: str | None = None,
) -> str:
    entries: list[tuple[str, str]] = []
    if light_model:
        entries.append(("DUAL_TRACK_LIGHT_MODEL", light_model))
    if heavy_model:
        entries.append(("DUAL_TRACK_HEAVY_MODEL", heavy_model))
    if not entries:
        return ""
    lines = []
    for k, v in entries:
        lines.append(f"\n    <key>{xml_escape(k)}</key>")
        lines.append(f"\n    <string>{xml_escape(v)}</string>")
    return "".join(lines)


def _bootstrap_launchagent(plist_path: Path) -> str:
    uid = os.getuid()
    domain = f"gui/{uid}"
    subprocess.run(
        ["launchctl", "bootout", domain, str(plist_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    proc = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return f"LOAD    launchctl bootstrap {domain} {plist_path}"
    detail = (proc.stderr or proc.stdout).strip()
    return f"WARN    launchctl bootstrap failed for {plist_path.name}: {detail}"


def render_launchagents(
    *,
    home: Path | None = None,
    apply: bool,
    ts: str,
    include_optional: bool = False,
    light_model: str | None = None,
    heavy_model: str | None = None,
    load: bool = False,
    repo_root: Path = ROOT,
) -> list[str]:
    base_home = (home or Path.home()).expanduser()
    actions: list[str] = []
    dest_dir = base_home / "Library" / "LaunchAgents"
    logs_dir = base_home / "Library" / "Logs" / "dual-track-learn"
    home_str = str(base_home)
    user_str = os.environ.get("USER") or getpass.getuser()

    if not logs_dir.is_dir():
        actions.append(f"MKDIR   {logs_dir}")
        if apply:
            logs_dir.mkdir(parents=True, exist_ok=True)

    template_names = list(CORE_LAUNCHAGENT_TEMPLATES)
    if include_optional:
        template_names.extend(OPTIONAL_LAUNCHAGENT_TEMPLATES)

    extra_env_xml = _format_extra_env_xml(light_model=light_model, heavy_model=heavy_model)
    rendered_paths: list[Path] = []
    for name in template_names:
        tmpl = LAUNCHAGENTS_TMPL_DIR / name
        if not tmpl.is_file():
            continue
        rendered = (
            tmpl.read_text(encoding="utf-8")
            .replace("{{HOME}}", home_str)
            .replace("{{USER}}", user_str)
            .replace("{{REPO_ROOT}}", str(repo_root))
            .replace("{{EXTRA_ENV_XML}}", extra_env_xml)
        )
        dest = dest_dir / tmpl.name.removesuffix(".tmpl")
        if dest.is_file() and dest.read_text(encoding="utf-8") == rendered:
            actions.append(f"OK      {dest} up to date")
        else:
            actions.append(f"RENDER  {tmpl.name} -> {dest}")
            if apply:
                dest_dir.mkdir(parents=True, exist_ok=True)
                if dest.is_file():
                    _backup_file(dest, ts)
                dest.write_text(rendered, encoding="utf-8")
            rendered_paths.append(dest)

    if load:
        load_targets = [dest_dir / n.removesuffix(".tmpl") for n in template_names]
        for dest in load_targets:
            if apply and dest.is_file():
                actions.append(_bootstrap_launchagent(dest))
            else:
                actions.append(f"LOAD    launchctl bootstrap gui/{os.getuid()} {dest}")
    elif rendered_paths:
        for dest in rendered_paths:
            actions.append(f"HINT    start now: launchctl bootstrap gui/$(id -u) {dest}")
    return actions


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install learning-workbench links, Karabiner rules, skills, and macOS daemons"
    )
    parser.add_argument("--apply", action="store_true", help="Apply changes (omit for dry-run preview)")
    parser.add_argument(
        "--skills-repo",
        type=Path,
        default=None,
        help="Path to companion agile-learning-example checkout (auto-detected if omitted)",
    )
    parser.add_argument(
        "--merge-karabiner",
        action="store_true",
        help="Also merge Learning Workbench rules directly into ~/.config/karabiner/karabiner.json",
    )
    parser.add_argument(
        "--with-launchagents",
        action="store_true",
        help="Render core LaunchAgent (com.dualtrack.agy-warm.plist) into ~/Library/LaunchAgents/",
    )
    parser.add_argument(
        "--with-optional-agents",
        action="store_true",
        help="Also render optional LaunchAgents (learn-watcher, deepseek-asr-proxy, screenpipe)",
    )
    parser.add_argument(
        "--light-model",
        default=None,
        help="Optional DUAL_TRACK_LIGHT_MODEL override injected into com.dualtrack.agy-warm.plist",
    )
    parser.add_argument(
        "--heavy-model",
        default=None,
        help="Optional DUAL_TRACK_HEAVY_MODEL override injected into com.dualtrack.agy-warm.plist",
    )
    parser.add_argument(
        "--load",
        action="store_true",
        help="After rendering LaunchAgents with --apply, immediately load them via launchctl bootstrap",
    )
    args = parser.parse_args(argv)

    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    home = Path.home()
    local_bin = home / ".local" / "bin"
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] learning-workbench root: {ROOT}")

    actions: list[str] = []
    actions.extend(install_launchers(local_bin, apply=args.apply, ts=ts))
    actions.extend(build_learn_ctx(local_bin, apply=args.apply, ts=ts))
    actions.extend(
        link_companion_skills(home=home, skills_repo=args.skills_repo, apply=args.apply, ts=ts)
    )
    actions.extend(install_anki_addon(home=home, apply=args.apply, ts=ts))
    actions.extend(
        install_karabiner_rules(home=home, apply=args.apply, ts=ts, merge=args.merge_karabiner)
    )
    if args.with_launchagents or args.with_optional_agents:
        actions.extend(
            render_launchagents(
                home=home,
                apply=args.apply,
                ts=ts,
                include_optional=args.with_optional_agents,
                light_model=args.light_model,
                heavy_model=args.heavy_model,
                load=args.load,
            )
        )

    for line in actions:
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
