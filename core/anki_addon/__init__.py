"""Dual-Track Learning Portal — ultra-thin Anki Desktop add-on.

Responsibilities (strictly scoped, never touches FSRS scheduling):
1. Inject read-only card memory metadata (`stability`, `lapses`, `reps`) into
   the reviewer webview as `window.__ankiPortalState` + `window.__ankiPortalEnabled`.
2. Route `dtp:*` JS messages from `anki-open-template` to `portal_core.py`
   (20-line cheatsheet, MarginNote deep link, Kitty+agy launch, silent capture,
   and high-confidence miss logging).
"""

from __future__ import annotations

import json
from typing import Any

from . import outbox_core, portal_core

try:
    from aqt import gui_hooks, mw
    from aqt.reviewer import Reviewer
    from aqt.utils import tooltip
except ImportError:  # Outside Anki Desktop (e.g. unit tests)
    gui_hooks = None  # type: ignore[assignment]
    mw = None  # type: ignore[assignment]
    Reviewer = None  # type: ignore[assignment,misc]
    tooltip = None  # type: ignore[assignment]


def _read_card_portal_state(card: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "cardId": int(getattr(card, "id", 0) or 0),
        "noteId": int(getattr(card, "nid", 0) or 0),
        "lapses": int(getattr(card, "lapses", 0) or 0),
        "reps": int(getattr(card, "reps", 0) or 0),
    }
    mem = getattr(card, "memory_state", None)
    stability = getattr(mem, "stability", None) if mem is not None else None
    if isinstance(stability, (int, float)):
        state["stability"] = round(float(stability), 2)
    else:
        ivl = getattr(card, "ivl", 0)
        if isinstance(ivl, (int, float)) and ivl > 0:
            state["stability"] = float(ivl)
    return state


def _on_card_will_show(text: str, card: Any, kind: str) -> str:
    if not kind.startswith("review"):
        return text
    portal_state = _read_card_portal_state(card)
    payload = json.dumps(portal_state, ensure_ascii=False)
    preamble = (
        "<script>"
        "window.__ankiPortalEnabled = true;"
        f"window.__ankiPortalState = {payload};"
        "</script>"
    )
    return preamble + text


def _append_mistake_note_to_col(note_id: int, card_id: int, text: str) -> dict[str, Any]:
    if mw is None or getattr(mw, "col", None) is None:
        raise RuntimeError("Anki collection 尚未打开")
    col = mw.col
    note = None
    if note_id > 0:
        try:
            note = col.get_note(note_id)
        except Exception:
            note = None
    if note is None and card_id > 0:
        try:
            note = col.get_card(card_id).note()
        except Exception:
            note = None
    if note is None and getattr(mw, "reviewer", None) is not None:
        cur_card = getattr(mw.reviewer, "card", None)
        if cur_card is not None:
            note = cur_card.note()
    if note is None:
        raise RuntimeError("未找到当前卡片对应的笔记")
    field_key = "notes"
    if field_key not in note:
        for k in note.keys():
            if str(k).lower() == "notes":
                field_key = k
                break
        else:
            raise RuntimeError("该模板不含 notes 字段")
    updated_html, appended_plain = portal_core.format_mistake_note_append(
        str(note[field_key] or ""), text
    )
    note[field_key] = updated_html
    col.update_note(note)
    return {"notes": updated_html, "appended": appended_plain}


def _on_js_message(handled: tuple[bool, Any], message: str, context: Any) -> tuple[bool, Any]:
    if handled[0] or not isinstance(message, str) or not message.startswith("dtp:"):
        return handled
    result = portal_core.handle_dtp_command(
        message, note_appender=_append_mistake_note_to_col
    )
    if not result.get("handled"):
        return handled
    js = result.get("js")
    if js and getattr(context, "web", None) is not None:
        context.web.eval(js)
    toast = result.get("toast")
    if toast and tooltip is not None:
        tooltip(str(toast), period=2400)
    return (True, None)


def _on_profile_did_open() -> None:
    if mw is None or getattr(mw, "col", None) is None:
        return
    try:
        res = outbox_core.drain_outbox_into_collection(mw.col)
    except Exception:
        return
    if tooltip is None:
        return
    if res.get("added", 0) > 0:
        tooltip(f"✓ 已自动导入 {res['added']} 张双线痛点卡", period=3200)
    elif res.get("template_updated"):
        tooltip("✓ 已自动同步最新 Anki Open Template", period=2200)


if gui_hooks is not None:
    gui_hooks.profile_did_open.append(_on_profile_did_open)
    gui_hooks.card_will_show.append(_on_card_will_show)
    gui_hooks.webview_did_receive_js_message.append(_on_js_message)
