#!/usr/bin/env python3
"""Detached background Heavy Track worker.

Flow:
1. Phase H1 (`sources.json`) is already produced deterministically before spawn.
2. Wait up to `--steering-wait` seconds for user feedback in `steering.jsonl`
   (wakes immediately on first steering event; 0s wait in silent mode).
3. Run Phase H2 via `agy` (Gemini 4 Neon High) to gather verified primary sources into `dossier.md`.
4. If new steering events arrived during H2, run one targeted resume turn (`-r`)
   to supplement `dossier.md`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import agy_runner
import prompts
import staging


def _notify_macos(title: str, subtitle: str, message: str) -> None:
    if sys.platform != "darwin":
        return
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:180]
    script = (
        f'display notification "{esc(message)}" '
        f'with title "{esc(title)}" subtitle "{esc(subtitle)}"'
    )
    subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def run_heavy_worker(
    staging_dir: Path,
    *,
    model: str = agy_runner.DEFAULT_HEAVY_MODEL,
    steering_wait: float = 25.0,
    notify: bool = False,
    learn_dir: Path | None = None,
    timeout_seconds: int = 300,
) -> int:
    sdir = staging_dir.expanduser().resolve()
    log_path = sdir / "heavy-log.txt"

    def log(msg: str) -> None:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")

    try:
        meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        sources = (
            json.loads((sdir / "sources.json").read_text(encoding="utf-8"))
            if (sdir / "sources.json").is_file()
            else {"book_hits": [], "learn_repos": []}
        )
        slug = str(meta["slug"])
        term = str(meta["term"])
        context = meta.get("context") or {}
        profile = staging.ensure_learner_profile(learn_dir)

        initial_events = staging.read_steering(sdir)
        initial_count = len(initial_events)

        # Smart steering wait: give user time to react in Light Track without wasting H2
        if steering_wait > 0:
            staging.write_heavy_status(
                sdir,
                "waiting_steering",
                pid=os.getpid(),
                model=model,
                wait_seconds=steering_wait,
                steering_rev=initial_count,
            )
            log(f"Waiting up to {steering_wait:.0f}s for Light Track steering (rev={initial_count})")
            deadline = time.monotonic() + steering_wait
            while time.monotonic() < deadline:
                current = staging.read_steering(sdir)
                if len(current) > initial_count:
                    # Wait 2 extra seconds in case user follows immediately, then proceed
                    time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
                    log(f"Steering received! Waking H2 early (rev={len(current)})")
                    break
                time.sleep(0.5)

        steering_events = staging.read_steering(sdir)
        used_rev = len(steering_events)
        staging.write_heavy_status(
            sdir,
            "h2_synthesizing",
            pid=os.getpid(),
            model=model,
            steering_rev=used_rev,
        )
        log(f"Starting H2 synthesis with {model} (steering_rev={used_rev})")

        h2_prompt = prompts.build_heavy_h2_prompt(
            term=term,
            context=context,
            sources=sources,
            steering_events=steering_events,
            profile=profile,
            staging_dir=sdir,
        )
        add_dirs = [
            sdir,
            Path.home() / "books_md",
            Path.home() / "Developer" / "mineru_ocrmypdf",
            staging.get_paths(learn_dir)["learn_dir"],
        ]
        result = agy_runner.run_agy_headless(
            h2_prompt,
            model=model,
            conversation_id=meta.get("heavy_conv_id"),
            cwd=sdir,
            add_dirs=add_dirs,
            timeout_seconds=timeout_seconds,
        )
        heavy_conv_id = result.get("conversation_id")
        summary = str(result.get("response") or "").strip()
        if heavy_conv_id:
            staging.update_capture_fields(slug, learn_dir=learn_dir, heavy_conv_id=heavy_conv_id)
        log(f"H2 complete: conv_id={heavy_conv_id}, summary={summary[:160]}")

        # Fallback: if model returned markdown directly instead of writing dossier.md
        dossier_path = sdir / "dossier.md"
        if not dossier_path.is_file() and summary:
            dossier_path.write_text(summary + "\n", encoding="utf-8")

        # Post-H2 re-steering pass if user added more feedback during synthesis
        latest_events = staging.read_steering(sdir)
        if len(latest_events) > used_rev and heavy_conv_id:
            delta = latest_events[used_rev:]
            used_rev = len(latest_events)
            staging.write_heavy_status(
                sdir,
                "h2_resteering",
                pid=os.getpid(),
                model=model,
                heavy_conv_id=heavy_conv_id,
                steering_rev=used_rev,
            )
            log(f"Re-steering H2 with {len(delta)} new event(s)")
            resteer_prompt = prompts.build_heavy_resteer_prompt(delta, sdir)
            result = agy_runner.run_agy_headless(
                resteer_prompt,
                model=model,
                conversation_id=heavy_conv_id,
                cwd=sdir,
                add_dirs=add_dirs,
                timeout_seconds=timeout_seconds,
            )
            summary = str(result.get("response") or summary).strip()
            log("Re-steer complete")

        staging.write_heavy_status(
            sdir,
            "ready",
            model=model,
            heavy_conv_id=heavy_conv_id,
            steering_rev=used_rev,
            dossier_path=str(dossier_path),
            summary=summary[:400],
        )
        if notify:
            _notify_macos("重线资料已备齐", term, f"一手资料档案已就绪 ({sdir.name})")
        return 0
    except Exception as exc:
        log(f"ERROR: {exc}")
        staging.write_heavy_status(sdir, "failed", model=model, error=str(exc))
        if notify:
            _notify_macos("重线备料失败", sdir.name, str(exc))
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Detached Heavy Track worker")
    parser.add_argument("staging_dir", type=Path)
    parser.add_argument("--model", default=agy_runner.DEFAULT_HEAVY_MODEL)
    parser.add_argument("--steering-wait", type=float, default=25.0)
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--learn-dir", type=Path, default=None)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    return run_heavy_worker(
        args.staging_dir,
        model=args.model,
        steering_wait=args.steering_wait,
        notify=args.notify,
        learn_dir=args.learn_dir,
        timeout_seconds=args.timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
