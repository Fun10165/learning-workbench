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


MIXED_TIER_DRAFT = [
    {
        "id": "DUAL-P0-01",
        "type": "qa",
        "question": "[对偶空间] 无限维空间 V 与二次对偶 V** 一定自然同构吗？",
        "options": [],
        "answer": "不一定，自然嵌入只是单射，未必满射（需自反性）。",
        "notes": "[必然约束] 有限维才有 dim V = dim V**。",
        "extra": {
            "priority": "p0",
            "role": "pain_point",
            "variants": ["[对偶空间] 为什么无限维时 V 到 V** 未必满射？"],
        },
    },
    {
        "id": "DUAL-P1-01",
        "type": "mindmap",
        "question": "[对偶空间] 串起线性泛函、对偶基与转置算子的核心关系",
        "options": "",
        "answer": "",
        "notes": "[必然约束] 转置把映射方向反转，对偶基按 Kronecker delta 唯一确定。",
        "extra": {
            "priority": "p1",
            "role": "consolidation",
            "mindmap": [
                {
                    "text": "对偶空间 V*",
                    "children": [
                        {"text": "元素：{{c1::线性泛函}} V→F"},
                        {"text": "对偶基条件：{{c2::e^i(e_j)=δ_ij}}"},
                        {"text": "线性映射转置方向：{{c3::W*→V*}}"},
                    ],
                }
            ],
        },
    },
    {
        "id": "DUAL-P1-02",
        "type": "fill",
        "question": "[TCP 拥塞] 慢启动每 RTT 翻倍到 {{c1::ssthresh}}，随后进 {{c2::拥塞避免}} 线性增长，收到 {{c3::3个重复ACK}} 触发快速重传。",
        "options": "",
        "answer": "ssthresh||拥塞避免||3个重复ACK",
        "notes": "[维度取舍] 用保守线性探测平衡带宽利用率与丢包抖动。",
        "extra": {"tier": "fuzzy"},
    },
]


def test_p0_p1_mindmap_and_chained_fill_validation_and_lint() -> None:
    cards = anki_bridge.parse_and_validate_cards(
        MIXED_TIER_DRAFT,
        slug="对偶空间",
        topic_repo="_staging/对偶空间",
    )
    assert len(cards) == 3
    assert anki_bridge.card_priority(cards[0]) == "p0"
    assert anki_bridge.card_priority(cards[1]) == "p1"
    assert anki_bridge.card_priority(cards[2]) == "p1"

    assert "priority::p0" in cards[0]["tags"]
    assert "tier::block" in cards[0]["tags"]
    assert "priority::p1" in cards[1]["tags"]
    assert "tier::fuzzy" in cards[1]["tags"]
    assert "linked" in cards[1]["tags"]
    assert "linked" in cards[2]["tags"]
    assert cards[1]["answer"] == ""
    assert anki_bridge.lint_card_conciseness(cards) == []

    preview = anki_bridge.format_cards_preview(cards)
    assert "[P0·主牌组]" in preview
    assert "[P1·巩固·串联]" in preview
    assert "导图:" in preview

    # Mindmap without any cloze must fail active-recall conciseness lint
    passive_map = anki_bridge.parse_and_validate_cards(
        [
            {
                "id": "MM-BAD",
                "type": "mindmap",
                "question": "[测试] 仅展示结构不挖空",
                "answer": "",
                "extra": {
                    "priority": "p1",
                    "mindmap": [{"text": "根", "children": [{"text": "纯文本分支"}]}],
                },
            }
        ],
        slug="test",
        topic_repo="test",
    )
    errs = anki_bridge.lint_card_conciseness(passive_map)
    assert any("挖空" in e for e in errs)


def test_split_cards_by_deck_routes_p0_and_p1_cleanly(tmp_path: Path, monkeypatch: Any) -> None:
    cards = anki_bridge.parse_and_validate_cards(
        MIXED_TIER_DRAFT,
        slug="对偶空间",
        topic_repo="_staging/对偶空间",
    )

    groups_default = anki_bridge.split_cards_by_deck(cards, "Dual-Track::对偶空间", explicit_deck=False)
    assert [(p, d, len(sub)) for p, d, sub in groups_default] == [
        ("p0", "Dual-Track::对偶空间", 1),
        ("p1", "Dual-Track::巩固::对偶空间", 2),
    ]

    groups_custom = anki_bridge.split_cards_by_deck(cards, "Math::Linear", explicit_deck=True)
    assert [(p, d, len(sub)) for p, d, sub in groups_custom] == [
        ("p0", "Math::Linear", 1),
        ("p1", "Math::Linear::巩固", 2),
    ]

    # Outbox writes two distinct non-colliding JSON files in the same second
    out_res = anki_bridge.enqueue_cards_by_priority_to_outbox(
        cards,
        base_deck_name="Dual-Track::对偶空间",
        slug="对偶空间",
        outbox_dir=tmp_path / "outbox",
    )
    assert out_res["count"] == 3
    assert len(out_res["outputs"]) == 2
    assert len(set(out_res["outputs"])) == 2
    decks_in_files = {json.loads(Path(p).read_text(encoding="utf-8"))["deck"] for p in out_res["outputs"]}
    assert decks_in_files == {"Dual-Track::对偶空间", "Dual-Track::巩固::对偶空间"}

    # Anki-Connect pushes both decks while syncing the template only once
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_invoke(action: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
        calls.append((action, params or {}))
        if action == "modelNames":
            return ["Anki Open Template Test Model"]
        if action == "modelTemplates":
            return {"Late Template": {"Front": "", "Back": ""}}
        if action == "addNotes":
            return list(range(1, len((params or {}).get("notes", [])) + 1))
        return None

    monkeypatch.setattr(anki_bridge, "anki_connect_invoke", fake_invoke)
    push_res = anki_bridge.push_cards_by_priority_via_anki_connect(
        cards,
        base_deck_name="Dual-Track::对偶空间",
        sync_template=True,
        template_dir=_make_template_dir(tmp_path),
    )
    assert push_res["added"] == 3
    assert [d["deck"] for d in push_res["decks"]] == ["Dual-Track::对偶空间", "Dual-Track::巩固::对偶空间"]
    assert sum(1 for a, _ in calls if a == "updateModelTemplates") == 1
    assert sum(1 for a, _ in calls if a == "createDeck") == 2

    # Multi-deck .apkg export places cards into both decks in a single package
    apkg_path = tmp_path / "dual.apkg"
    apkg_res = anki_bridge.export_cards_apkg(
        cards,
        deck_name="Dual-Track::对偶空间",
        output_path=apkg_path,
        template_dir=_make_template_dir(tmp_path),
        split_by_priority=True,
    )
    assert apkg_path.is_file()
    assert [d["deck"] for d in apkg_res["decks"]] == ["Dual-Track::对偶空间", "Dual-Track::巩固::对偶空间"]
    with zipfile.ZipFile(apkg_path) as zf:
        zf.extract("collection.anki2", tmp_path)
    con = sqlite3.connect(tmp_path / "collection.anki2")
    try:
        decks_json = json.loads(con.execute("SELECT decks FROM col").fetchone()[0])
        deck_names = {d["name"] for d in decks_json.values()}
    finally:
        con.close()
    assert "Dual-Track::对偶空间" in deck_names
    assert "Dual-Track::巩固::对偶空间" in deck_names


def test_load_topic_context_and_prompt_include_calibrated_terms(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"
    topic_dir = learn_dir / "computer-networks-notes"
    topic_dir.mkdir(parents=True)
    (topic_dir / "state.md").write_text(
        "## Reality Map\n"
        "- blocks: 码元周期与比特时间混淆\n"
        "- fuzzy: 差分曼彻斯特极性无关\n"
        "- terms: 改变时钟->位同步; 连续k个平->游程长度; 翻转->电平跳变\n",
        encoding="utf-8",
    )
    (topic_dir / "practice-log.md").write_text(
        "## 2026-12-13 | tcache-safe-linking | 轨道 B | 提示消耗：L1 | 独立完成：是\n"
        "- **错过的关键线索**：unaligned tcache chunk detected 指向跨页 pos >> 12\n",
        encoding="utf-8",
    )
    ctx = anki_bridge.load_topic_context(topic_dir, slug="computer-networks", learn_dir=learn_dir)
    assert "游程长度" in ctx["terms"]
    assert "unaligned tcache chunk" in ctx["practice_log"]

    prompt = anki_bridge.build_agentic_card_prompt(
        ctx,
        topic_dir=topic_dir,
        draft_path=topic_dir / "cards-draft.json",
        validate_cmd="python3 dual_track.py validate-cards cards-draft.json",
    )
    assert "游程长度" in prompt
    assert "自然说法 ↔ 领域标准术语" in prompt
    assert "practice-log.md" in prompt




