"""Unit tests for pain-driven Anki card bridge (`anki_bridge.py`)."""

from __future__ import annotations

import json
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import anki_bridge  # noqa: E402


SAMPLE_DRAFT = [
    {
        "id": "WM-01",
        "type": "choice",
        "question": "洁厕液（含盐酸）与管道疏通啫喱（含次氯酸钠）混用，最急性的危险是什么？",
        "options": [
            "酸碱中和放热导致管道轻微变形",
            "瞬间析出有毒氯气（Cl2）引发呼吸道灼伤",
            "表面活性剂失活导致去污能力下降",
        ],
        "answer": "2",
        "notes": "[必然约束] NaClO + 2HCl -> Cl2↑ + NaCl + H2O，急性毒性远高于单纯放热。",
        "extra": {
            "role": "pain_point",
            "subskill": "混用急性风险判断",
            "variants": [
                "刚倒完含氯疏通啫喱后顺手冲进含酸洁厕液，第一时间要防哪种反应？",
            ],
        },
        "tags": ["家居安全", "化学边界"],
    },
    {
        "id": "WM-02",
        "type": "qa",
        "question": "家里的铝制油烟机滤网为什么不适合直接喷强碱重油污净久泡？",
        "options": [],
        "answer": "铝是两性金属，会与强碱反应发黑腐蚀（含 <Al> 钝化膜被破坏）。",
        "notes": "[必然约束] 两性金属氧化物与强碱均会发生溶解反应。",
        "extra": {
            "role": "pain_point",
            "variants": ["重油污净喷到铝合金表面发黑起斑，背后是什么材质边界？"],
        },
    },
]


def test_parse_and_validate_cards_normalizes_9_fields() -> None:
    raw = "```json\n" + json.dumps(SAMPLE_DRAFT, ensure_ascii=False) + "\n```"
    cards = anki_bridge.parse_and_validate_cards(
        raw,
        slug="威猛先生",
        topic_repo="_staging/威猛先生",
        mn_link="marginnote5app://note/999",
    )
    assert len(cards) == 2
    first = cards[0]
    for field in anki_bridge.NOTE_FIELDS:
        assert field in first
    assert "||" in first["options"]
    extra = json.loads(first["extra"])
    assert extra["topic_repo"] == "_staging/威猛先生"
    assert extra["mn_link"] == "marginnote5app://note/999"
    assert len(extra["variants"]) == 1
    assert "dual-track" in first["tags"]
    assert "topic::威猛先生" in first["tags"]


def _make_template_dir(tmp_path: Path) -> Path:
    tpl = tmp_path / "anki-open-template"
    tpl.mkdir(parents=True, exist_ok=True)
    (tpl / "front.html").write_text("<div>{{question}}</div>", encoding="utf-8")
    (tpl / "back.html").write_text("<div>{{answer}}</div>", encoding="utf-8")
    (tpl / "styles.css").write_text(".card { color: #222; }", encoding="utf-8")
    return tpl


def test_export_cards_apkg_produces_valid_9_field_package(tmp_path: Path) -> None:
    cards = anki_bridge.parse_and_validate_cards(
        SAMPLE_DRAFT, slug="威猛先生", topic_repo="_staging/威猛先生"
    )
    apkg_path = tmp_path / "weimeng.apkg"
    res = anki_bridge.export_cards_apkg(
        cards,
        deck_name="Dual-Track::威猛先生",
        output_path=apkg_path,
        template_dir=_make_template_dir(tmp_path),
    )
    assert apkg_path.is_file()
    assert res["count"] == 2

    with zipfile.ZipFile(apkg_path) as zf:
        zf.extract("collection.anki2", tmp_path)
    con = sqlite3.connect(tmp_path / "collection.anki2")
    try:
        rows = con.execute("SELECT flds FROM notes").fetchall()
    finally:
        con.close()
    assert len(rows) == 2
    for (packed,) in rows:
        fields = packed.split("\x1f")
        assert len(fields) == 9
    # Verify `<Al>` in QA answer was HTML-escaped
    qa_fields = [r[0].split("\x1f") for r in rows if r[0].startswith("WM-02\x1f")][0]
    assert "&lt;Al&gt;" in qa_fields[4]


def test_push_cards_via_anki_connect_mocked(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_invoke(action: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
        calls.append((action, params or {}))
        if action == "modelNames":
            return ["Basic", "Anki Open Template Test Model"]
        if action == "modelTemplates":
            return {"Late Template": {"Front": "", "Back": ""}}
        if action == "addNotes":
            return [1001, 1002]
        return None

    monkeypatch.setattr(anki_bridge, "anki_connect_invoke", fake_invoke)
    cards = anki_bridge.parse_and_validate_cards(
        SAMPLE_DRAFT, slug="威猛先生", topic_repo="_staging/威猛先生"
    )
    res = anki_bridge.push_cards_via_anki_connect(
        cards,
        deck_name="Dual-Track::威猛先生",
        sync_template=True,
        template_dir=_make_template_dir(tmp_path),
    )
    assert res["backend"] == "anki-connect"
    assert res["added"] == 2
    assert res["skipped"] == 0
    actions = [a for a, _ in calls]
    assert "createDeck" in actions
    assert "updateModelTemplates" in actions
    assert "updateModelStyling" in actions
    assert "addNotes" in actions


def test_enqueue_cards_to_outbox_writes_pending_envelope(tmp_path: Path) -> None:
    cards = anki_bridge.parse_and_validate_cards(
        SAMPLE_DRAFT, slug="威猛先生", topic_repo="_staging/威猛先生"
    )
    res = anki_bridge.enqueue_cards_to_outbox(
        cards,
        deck_name="Dual-Track::威猛先生",
        slug="威猛先生",
        outbox_dir=tmp_path / "outbox",
    )
    out = Path(res["output"])
    assert out.is_file()
    assert out.parent.name == "pending"
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["deck"] == "Dual-Track::威猛先生"
    assert len(data["cards"]) == 2


def test_lint_card_conciseness_catches_bloated_prompts_and_options() -> None:
    bloated = anki_bridge.parse_and_validate_cards(
        [
            {
                "id": "BAD-01",
                "type": "choice",
                "question": "这是一个长达八十个字的小作文题干，里面硬塞了一堆背景叙述和括号里的概念定义（比如解释什么叫毒值以及为什么会提前执行），完全违背了最小信息原则和精简措辞规则？",
                "options": ["很短的选项", "这是一个长达三十五个字以上的超长句子选项，逼着用户在复习时做阅读理解而不是主动检索"],
                "answer": "1",
                "notes": "解析",
            }
        ],
        slug="test",
        topic_repo="test",
    )
    errs = anki_bridge.lint_card_conciseness(bloated)
    assert len(errs) == 2

    crisp = anki_bridge.parse_and_validate_cards(
        [
            {
                "id": "GOOD-01",
                "type": "qa",
                "question": "[C99 restrict] 调用方违约传入重叠区间，编译器会报错吗？",
                "options": [],
                "answer": "不报错也不插运行时检查，直接触发 UB。",
                "notes": "[维度取舍] 零开销静态契约换 SIMD 优化空间。",
                "extra": {"variants": ["[C99 restrict] 违约传重叠指针会怎样？"]},
            }
        ],
        slug="test",
        topic_repo="test",
    )
    assert anki_bridge.lint_card_conciseness(crisp) == []


