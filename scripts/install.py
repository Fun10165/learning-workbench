#!/usr/bin/env python3
"""One-command local installer for learning-workbench (dry-run by default).

Links ~/.local/bin launchers, builds and installs the macOS Go `learn-ctx` binary,
links the Anki Desktop `dual_track_portal` add-on, migrates legacy Karabiner capture paths
to ~/.local/bin/learn-capture (with ISO-8601 .bak backup), and optionally renders
LaunchAgent plist templates.

Usage:
    python3 scripts/install.py
    python3 scripts/install.py --apply
    python3 scripts/install.py --apply --with-launchagents
"""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = ROOT / "core"
MACOS_DIR = ROOT / "os" / "macos"
MACOS_BIN_DIR = MACOS_DIR / "bin"
LEARN_CTX_DIR = MACOS_DIR / "learn-ctx"
LAUNCHAGENTS_TMPL_DIR = MACOS_DIR / "launchagents"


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
        return ["SKIP    go not found; cannot build os/macos/learn-ctx"]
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


def install_anki_addon(*, apply: bool, ts: str) -> list[str]:
    addons_dir = Path.home() / "Library" / "Application Support" / "Anki2" / "addons21"
    if not addons_dir.is_dir():
        return [f"SKIP    Anki addons21 directory not found at {addons_dir}"]
    src = CORE_DIR / "anki_addon"
    dest = addons_dir / "dual_track_portal"
    return [_ensure_symlink(src, dest, apply=apply, ts=ts)]


def migrate_karabiner(*, apply: bool, ts: str) -> list[str]:
    karabiner = Path.home() / ".config" / "karabiner" / "karabiner.json"
    if not karabiner.is_file():
        return [f"SKIP    Karabiner config not found at {karabiner}"]
    text = karabiner.read_text(encoding="utf-8")
    old_cmd = f"{Path.home()}/Developer/dual-track-learn/bin/learn-capture"
    new_cmd = f"{Path.home()}/.local/bin/learn-capture"
    if old_cmd not in text:
        return [f"OK      {karabiner} already uses portable learn-capture path"]
    msg = f"UPDATE  {karabiner}: {old_cmd} -> {new_cmd} (with .bak.{ts})"
    if apply:
        _backup_file(karabiner, ts)
        karabiner.write_text(text.replace(old_cmd, new_cmd), encoding="utf-8")
    return [msg]


def render_launchagents(*, apply: bool, ts: str) -> list[str]:
    actions: list[str] = []
    dest_dir = Path.home() / "Library" / "LaunchAgents"
    home_str = str(Path.home())
    user_str = os.environ.get("USER") or getpass.getuser()
    for tmpl in sorted(LAUNCHAGENTS_TMPL_DIR.glob("*.plist.tmpl")):
        rendered = (
            tmpl.read_text(encoding="utf-8")
            .replace("{{HOME}}", home_str)
            .replace("{{USER}}", user_str)
            .replace("{{REPO_ROOT}}", str(ROOT))
        )
        dest = dest_dir / tmpl.name.removesuffix(".tmpl")
        if dest.is_file() and dest.read_text(encoding="utf-8") == rendered:
            actions.append(f"OK      {dest} up to date")
            continue
        actions.append(f"RENDER  {tmpl.name} -> {dest}")
        if apply:
            dest_dir.mkdir(parents=True, exist_ok=True)
            if dest.is_file():
                _backup_file(dest, ts)
            dest.write_text(rendered, encoding="utf-8")
    return actions


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install learning-workbench links and macOS daemons")
    parser.add_argument("--apply", action="store_true", help="Apply changes (omit for dry-run preview)")
    parser.add_argument(
        "--with-launchagents",
        action="store_true",
        help="Also render LaunchAgent plist templates into ~/Library/LaunchAgents/",
    )
    args = parser.parse_args(argv)

    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    local_bin = Path.home() / ".local" / "bin"
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] learning-workbench root: {ROOT}")

    actions: list[str] = []
    actions.extend(install_launchers(local_bin, apply=args.apply, ts=ts))
    actions.extend(build_learn_ctx(local_bin, apply=args.apply, ts=ts))
    actions.extend(install_anki_addon(apply=args.apply, ts=ts))
    actions.extend(migrate_karabiner(apply=args.apply, ts=ts))
    if args.with_launchagents:
        actions.extend(render_launchagents(apply=args.apply, ts=ts))

    for line in actions:
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
