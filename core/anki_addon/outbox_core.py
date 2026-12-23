"""Pure-Python Anki Outbox auto-importer & template syncer (zero `aqt` imports).

When Anki Desktop opens a profile (`profile_did_open`), the thin add-on calls
`drain_outbox_into_collection(mw.col)` to:
1. Sync the latest built `anki-open-template` HTML/CSS into the note type.
2. Import all queued `~/learn/_anki_outbox/pending/*.json` pain-point cards cleanly
   with zero duplicates, then archive each envelope to `imported/`.
"""

from __future__ import annotations

import html
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_OUTBOX_DIR = Path.home() / "learn" / "_anki_outbox"
DEFAULT_TEMPLATE_DIR = Path(
    os.environ.get(
        "ANKI_OPEN_TEMPLATE_DIR",
        str(Path.home() / "Developer" / "agile-learning-example" / "anki-open-template"),
    )
).expanduser()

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


def _load_template_assets(template_dir: Path | None = None) -> dict[str, str] | None:
    tdir = Path(template_dir or DEFAULT_TEMPLATE_DIR).expanduser()
    front = tdir / "front.html"
    back = tdir / "back.html"
    css = tdir / "styles.css"
    if not (front.is_file() and back.is_file() and css.is_file()):
        return None
    return {
        "front": front.read_text(encoding="utf-8"),
        "back": back.read_text(encoding="utf-8"),
        "css": css.read_text(encoding="utf-8"),
    }


def ensure_template_model(
    col: Any, *, template_dir: Path | None = None
) -> tuple[Any, bool]:
    """Ensure the `Anki Open Template` note type exists and has the latest HTML/CSS."""
    assets = _load_template_assets(template_dir)
    models = col.models

    model = None
    for name in PREFERRED_MODEL_NAMES:
        found = models.by_name(name)
        if found is not None:
            model = found
            break

    updated = False
    if model is None:
        if assets is None:
            raise FileNotFoundError("Anki Open Template note type missing and built template assets not found.")
        model = models.new(PREFERRED_MODEL_NAMES[0])
        for field_name in NOTE_FIELDS:
            models.add_field(model, models.new_field(field_name))
        tmpl = models.new_template(DEFAULT_TEMPLATE_NAME)
        tmpl["qfmt"] = assets["front"]
        tmpl["afmt"] = assets["back"]
        models.add_template(model, tmpl)
        model["css"] = assets["css"]
        models.add(model)
        return model, True

    if assets is not None:
        tmpls = model.get("tmpls") or []
        if tmpls:
            if tmpls[0].get("qfmt") != assets["front"] or tmpls[0].get("afmt") != assets["back"]:
                tmpls[0]["qfmt"] = assets["front"]
                tmpls[0]["afmt"] = assets["back"]
                updated = True
        if model.get("css") != assets["css"]:
            model["css"] = assets["css"]
            updated = True
        if updated:
            models.save(model)
    return model, updated


def _existing_card_ids_in_deck(col: Any, deck_name: str) -> set[str]:
    existing: set[str] = set()
    escaped_deck = deck_name.replace('"', '\\"')
    try:
        nids = col.find_notes(f'deck:"{escaped_deck}"')
    except Exception:
        nids = []
    for nid in nids:
        try:
            note = col.get_note(nid)
            if "id" in note:
                existing.add(str(note["id"]).strip())
            elif note.fields:
                existing.add(str(note.fields[0]).strip())
        except Exception:
            continue
    return existing


def drain_outbox_into_collection(
    col: Any,
    *,
    outbox_dir: Path | None = None,
    template_dir: Path | None = None,
) -> dict[str, Any]:
    """Sync template + import all pending outbox envelopes directly into Anki's collection."""
    base = Path(outbox_dir or DEFAULT_OUTBOX_DIR).expanduser()
    pending_dir = base / "pending"
    imported_dir = base / "imported"
    pending_files: list[Path] = []
    stray_files: list[str] = []
    if pending_dir.is_dir():
        for entry in sorted(pending_dir.iterdir()):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            if entry.suffix.lower() == ".json":
                pending_files.append(entry)
            else:
                stray_files.append(entry.name)

    warnings: list[str] = []
    if stray_files:
        msg = (
            f"Ignored {len(stray_files)} non-JSON stray file(s) in {pending_dir}: "
            + ", ".join(stray_files)
        )
        LOGGER.warning(msg)
        warnings.append(msg)

    model, template_updated = ensure_template_model(col, template_dir=template_dir)
    if not pending_files:
        return {
            "files": 0,
            "added": 0,
            "skipped": 0,
            "template_updated": template_updated,
            "stray_files": stray_files,
            "warnings": warnings,
        }

    imported_dir.mkdir(parents=True, exist_ok=True)
    total_added = 0
    total_skipped = 0
    processed_files = 0
    deck_cache: dict[str, tuple[int, set[str]]] = {}

    for json_path in pending_files:
        try:
            envelope = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        deck_name = str(envelope.get("deck") or "Dual-Track").strip()
        cards = envelope.get("cards") or []
        if not isinstance(cards, list):
            continue

        if deck_name not in deck_cache:
            deck_id = int(col.decks.id(deck_name))
            deck_cache[deck_name] = (deck_id, _existing_card_ids_in_deck(col, deck_name))
        deck_id, seen_ids = deck_cache[deck_name]

        for card in cards:
            if not isinstance(card, dict):
                continue
            card_id = str(card.get("id") or "").strip()
            if not card_id or card_id in seen_ids:
                total_skipped += 1
                continue

            note = col.new_note(model)
            for idx, field_name in enumerate(NOTE_FIELDS):
                val = html.escape(str(card.get(field_name, "")), quote=False)
                if field_name in note:
                    note[field_name] = val
                elif idx < len(note.fields):
                    note.fields[idx] = val
            tags = [str(t).strip() for t in (card.get("tags") or []) if str(t).strip()]
            note.tags = tags
            col.add_note(note, deck_id)
            seen_ids.add(card_id)
            total_added += 1

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = imported_dir / f"{json_path.stem}.{ts}.json"
        shutil.move(str(json_path), str(dest))
        processed_files += 1

    return {
        "files": processed_files,
        "added": total_added,
        "skipped": total_skipped,
        "template_updated": template_updated,
        "stray_files": stray_files,
        "warnings": warnings,
    }
