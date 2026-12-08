from __future__ import annotations

import json
import os
import plistlib
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import doctor  # noqa: E402
import install  # noqa: E402


def _make_executable(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def test_install_karabiner_asset_and_idempotent_merge(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    karabiner_json = fake_home / ".config" / "karabiner" / "karabiner.json"
    karabiner_json.parent.mkdir(parents=True, exist_ok=True)
    karabiner_json.write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "name": "Default",
                        "selected": True,
                        "complex_modifications": {
                            "rules": [{"description": "Existing user rule", "manipulators": []}]
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # Dry-run writes nothing
    dry_actions = install.install_karabiner_rules(home=fake_home, apply=False, ts="20261208T180000", merge=True)
    asset_file = (
        fake_home / ".config" / "karabiner" / "assets" / "complex_modifications" / "learning-workbench.json"
    )
    assert not asset_file.exists()
    assert any("RENDER" in a for a in dry_actions)
    assert any("MERGE" in a for a in dry_actions)

    # Apply renders asset + merges 4 rules + preserves existing rule + creates .bak backup
    apply_actions = install.install_karabiner_rules(home=fake_home, apply=True, ts="20261208T180000", merge=True)
    assert asset_file.is_file()
    asset_data = json.loads(asset_file.read_text(encoding="utf-8"))
    assert len(asset_data["rules"]) == 4
    assert f"{fake_home}/.local/bin/learn-capture" in asset_file.read_text(encoding="utf-8")
    assert "{{HOME}}" not in asset_file.read_text(encoding="utf-8")

    merged = json.loads(karabiner_json.read_text(encoding="utf-8"))
    rules = merged["profiles"][0]["complex_modifications"]["rules"]
    assert len(rules) == 5
    assert rules[0]["description"] == "Existing user rule"
    assert (karabiner_json.parent / "karabiner.json.bak.20261208T180000").is_file()
    assert any("MERGE" in a for a in apply_actions)

    # Second merge is idempotent (no duplicate rules)
    second_actions = install.install_karabiner_rules(home=fake_home, apply=True, ts="20261208T180001", merge=True)
    merged_again = json.loads(karabiner_json.read_text(encoding="utf-8"))
    assert len(merged_again["profiles"][0]["complex_modifications"]["rules"]) == 5
    assert any("already includes all 4" in a for a in second_actions)


def test_install_companion_skills_and_template_detection(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    skills_repo = tmp_path / "agile-learning-example"
    for name in ("guided-concept-learning", "rigorous-anki-card-authoring", "socratic-tutor"):
        skill_md = skills_repo / name / "SKILL.md"
        skill_md.parent.mkdir(parents=True, exist_ok=True)
        skill_md.write_text(f"# {name}\n", encoding="utf-8")
    tmpl_dir = skills_repo / "anki-open-template"
    tmpl_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("front.html", "back.html", "styles.css"):
        (tmpl_dir / fname).write_text("ok", encoding="utf-8")

    actions = install.link_companion_skills(
        home=fake_home,
        skills_repo=skills_repo,
        apply=True,
        ts="20261208T180000",
    )
    target = fake_home / ".gemini" / "config" / "skills"
    assert (target / "guided-concept-learning").is_symlink()
    assert (target / "guided-concept-learning" / "SKILL.md").is_file()
    assert not (target / "anki-open-template").exists()
    assert any("anki-open-template built assets ready" in a for a in actions)


def test_render_launchagents_core_vs_optional_and_model_override(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    # Core only -> only com.dualtrack.agy-warm.plist + logs dir created + valid XML plist
    core_actions = install.render_launchagents(
        home=fake_home,
        apply=True,
        ts="20261208T180000",
        include_optional=False,
        light_model="gemini-custom-fast",
        heavy_model="gemini-custom-pro",
        load=False,
    )
    la_dir = fake_home / "Library" / "LaunchAgents"
    assert (fake_home / "Library" / "Logs" / "dual-track-learn").is_dir()
    warm_plist = la_dir / "com.dualtrack.agy-warm.plist"
    assert warm_plist.is_file()
    assert not (la_dir / "com.dualtrack.learn-watcher.plist").exists()
    assert not (la_dir / "com.screenpipe.agent.plist").exists()
    assert any("launchctl bootstrap" in a for a in core_actions)

    parsed = plistlib.loads(warm_plist.read_bytes())
    assert parsed["Label"] == "com.dualtrack.agy-warm"
    assert parsed["EnvironmentVariables"]["DUAL_TRACK_LIGHT_MODEL"] == "gemini-custom-fast"
    assert parsed["EnvironmentVariables"]["DUAL_TRACK_HEAVY_MODEL"] == "gemini-custom-pro"

    # Optional adds remaining templates
    install.render_launchagents(
        home=fake_home,
        apply=True,
        ts="20261208T180001",
        include_optional=True,
        load=False,
    )
    assert (la_dir / "com.dualtrack.learn-watcher.plist").is_file()
    assert (la_dir / "com.dualtrack.deepseek-asr-proxy.plist").is_file()
    assert (la_dir / "com.screenpipe.agent.plist").is_file()


def test_doctor_reports_failures_on_empty_home_and_passes_when_configured(tmp_path: Path) -> None:
    fake_home = tmp_path / "empty_home"
    fake_repo = tmp_path / "repo"
    fake_apps = tmp_path / "Applications"
    fake_home.mkdir()
    fake_repo.mkdir()
    fake_apps.mkdir()

    missing = doctor.run_checks(
        home=fake_home,
        repo_root=fake_repo,
        app_roots=[fake_apps],
        check_network=False,
        check_path_binaries=False,
    )
    failed_names = {r.name for r in missing if r.required and r.status == "FAIL"}
    assert failed_names == {
        "core_venv",
        "agy_cli",
        "popup_terminal",
        "learn_capture",
        "karabiner_rules",
        "core_skills",
    }

    # Now populate all 6 required pieces
    _make_executable(fake_repo / "core" / ".venv" / "bin" / "python")
    _make_executable(fake_home / ".local" / "bin" / "agy")
    _make_executable(fake_apps / "kitty.app" / "Contents" / "MacOS" / "kitty")
    _make_executable(fake_home / ".local" / "bin" / "learn-capture")
    k_json = fake_home / ".config" / "karabiner" / "karabiner.json"
    k_json.parent.mkdir(parents=True, exist_ok=True)
    k_json.write_text('{"cmd": "learn-capture --ask"}', encoding="utf-8")
    skill_md = fake_home / ".gemini" / "config" / "skills" / "guided-concept-learning" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("# guided-concept-learning\n", encoding="utf-8")

    ready = doctor.run_checks(
        home=fake_home,
        repo_root=fake_repo,
        app_roots=[fake_apps],
        check_network=False,
        check_path_binaries=False,
    )
    req_results = {r.name: r.status for r in ready if r.required}
    assert all(st == "OK" for st in req_results.values()), req_results
