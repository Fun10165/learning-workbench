"""Unit tests for the pure-Python Anki Desktop portal core (`anki_addon/portal_core.py`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from anki_addon import outbox_core, portal_core  # noqa: E402


def test_resolve_topic_dir_prevents_traversal(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"
    staging_topic = learn_dir / "_staging" / "威猛先生"
    staging_topic.mkdir(parents=True)
    promoted = learn_dir / "malloc-notes"
    promoted.mkdir(parents=True)
    outside = tmp_path / "secret"
    outside.mkdir()

    assert portal_core.resolve_topic_dir("威猛先生", learn_dir=learn_dir) == staging_topic.resolve()
    assert portal_core.resolve_topic_dir("_staging/威猛先生", learn_dir=learn_dir) == staging_topic.resolve()
    assert portal_core.resolve_topic_dir("malloc", learn_dir=learn_dir) == promoted.resolve()
    assert portal_core.resolve_topic_dir("../secret", learn_dir=learn_dir) is None
    assert portal_core.resolve_topic_dir(str(outside), learn_dir=learn_dir) is None


def test_extract_cheatsheet_prefers_skeleton_and_appends_blocks(tmp_path: Path) -> None:
    topic = tmp_path / "topic"
    topic.mkdir()
    (topic / "v0-draft.md").write_text(
        "# Intro\n\nLong background\n\n## 热启动骨架\n- 关键区分 1\n- 关键区分 2\n\n## 详细展开\nmore text\n",
        encoding="utf-8",
    )
    (topic / "state.md").write_text(
        "## Reality Map\n- blocks: 氯气析出容易漏掉\n",
        encoding="utf-8",
    )
    sheet = portal_core.extract_cheatsheet(topic)
    assert "## 热启动骨架" in sheet
    assert "关键区分 1" in sheet
    assert "详细展开" not in sheet
    assert "- blocks: 氯气析出容易漏掉" in sheet


def test_validate_mn_url() -> None:
    assert portal_core.validate_mn_url("marginnote5app://note/ABC") == "marginnote5app://note/ABC"
    assert portal_core.validate_mn_url("marginnote4app://note/123") == "marginnote4app://note/123"
    assert portal_core.validate_mn_url("https://evil.example") is None
    assert portal_core.validate_mn_url("javascript:alert(1)") is None
    assert portal_core.validate_mn_url("marginnote5app://note/1\nrm -rf /") is None


def test_handle_dtp_commands(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"
    topic = learn_dir / "_staging" / "威猛先生"
    topic.mkdir(parents=True)
    (topic / "v0-draft.md").write_text("## 热启动骨架\n- 含氯+含酸=氯气\n", encoding="utf-8")

    spawned: list[tuple[list[str], Path | None]] = []

    def fake_spawn(cmd: list[str], cwd: Path | None) -> None:
        spawned.append((cmd, cwd))

    # 1. cheatsheet
    res = portal_core.handle_dtp_command(
        'dtp:cheatsheet:{"topic_repo":"威猛先生"}',
        learn_dir=learn_dir,
        spawner=fake_spawn,
    )
    assert res["handled"] is True
    assert "__ankiPortalShowCheatsheet" in res["js"]
    assert "含氯+含酸=氯气" in res["text"]

    # 2. open_mn
    res_mn = portal_core.handle_dtp_command(
        'dtp:open_mn:{"url":"marginnote5app://note/XYZ"}',
        learn_dir=learn_dir,
        spawner=fake_spawn,
    )
    assert res_mn["handled"] is True
    assert spawned[-1][0] == ["open", "marginnote5app://note/XYZ"]

    # 3. confidence_miss
    res_miss = portal_core.handle_dtp_command(
        'dtp:confidence_miss:{"card_id":"WM-01","topic_repo":"威猛先生","question":"混用后果"}',
        learn_dir=learn_dir,
        spawner=fake_spawn,
    )
    log_path = Path(res_miss["log_path"])
    assert log_path.is_file()
    logged = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert logged["card_id"] == "WM-01"

    # 4. capture
    res_cap = portal_core.handle_dtp_command(
        'dtp:capture:{"term":"次氯酸钠"}',
        learn_dir=learn_dir,
        dual_track_dir=ROOT,
        spawner=fake_spawn,
    )
    assert res_cap["handled"] is True
    assert "--silent" in spawned[-1][0]
    assert "次氯酸钠" in spawned[-1][0]

    # 5. launch (leech)
    res_launch = portal_core.handle_dtp_command(
        'dtp:launch:{"mode":"leech","topic_repo":"威猛先生","card_id":"WM-01","lapses":4,"question":"测试"}',
        learn_dir=learn_dir,
        dual_track_dir=ROOT,
        spawner=fake_spawn,
    )
    assert res_launch["handled"] is True
    cmd_joined = " ".join(spawned[-1][0])
    assert "已遗忘 4 次" in cmd_joined
    assert "rigorous-anki-card-authoring" in cmd_joined


class _FakeNote(dict):
    def __init__(self) -> None:
        super().__init__()
        self.fields = [""] * 9
        self.tags: list[str] = []


class _FakeModels:
    def __init__(self) -> None:
        self.by_name_map: dict[str, dict] = {}
        self.saved = 0

    def by_name(self, name: str):
        return self.by_name_map.get(name)

    def new(self, name: str) -> dict:
        return {"name": name, "flds": [], "tmpls": [], "css": ""}

    def new_field(self, name: str) -> dict:
        return {"name": name}

    def add_field(self, model: dict, fld: dict) -> None:
        model["flds"].append(fld)

    def new_template(self, name: str) -> dict:
        return {"name": name, "qfmt": "", "afmt": ""}

    def add_template(self, model: dict, tmpl: dict) -> None:
        model["tmpls"].append(tmpl)

    def add(self, model: dict) -> None:
        self.by_name_map[model["name"]] = model

    def save(self, model: dict) -> None:
        self.saved += 1
        self.by_name_map[model["name"]] = model


class _FakeDecks:
    def __init__(self) -> None:
        self.decks: dict[str, int] = {}

    def id(self, name: str) -> int:
        if name not in self.decks:
            self.decks[name] = len(self.decks) + 1
        return self.decks[name]


class _FakeCol:
    def __init__(self) -> None:
        self.models = _FakeModels()
        self.decks = _FakeDecks()
        self.notes: dict[int, tuple[int, _FakeNote]] = {}

    def new_note(self, _model: dict) -> _FakeNote:
        return _FakeNote()

    def add_note(self, note: _FakeNote, deck_id: int) -> None:
        nid = len(self.notes) + 1
        self.notes[nid] = (deck_id, note)

    def find_notes(self, query: str) -> list[int]:
        # Match deck:"<name>"
        if 'deck:"' in query:
            dname = query.split('deck:"', 1)[1].rsplit('"', 1)[0]
            did = self.decks.decks.get(dname)
            return [nid for nid, (d, _) in self.notes.items() if d == did]
        return list(self.notes.keys())

    def get_note(self, nid: int) -> _FakeNote:
        return self.notes[nid][1]


def test_outbox_auto_imports_and_deduplicates(tmp_path: Path) -> None:
    tdir = tmp_path / "tpl"
    tdir.mkdir()
    (tdir / "front.html").write_text("<div>front</div>", encoding="utf-8")
    (tdir / "back.html").write_text("<div>back</div>", encoding="utf-8")
    (tdir / "styles.css").write_text(".card{}", encoding="utf-8")

    outbox = tmp_path / "outbox"
    pending = outbox / "pending"
    pending.mkdir(parents=True)
    envelope = {
        "deck": "Dual-Track::C形式化验证",
        "slug": "formal-verification-notes",
        "cards": [
            {
                "id": "FV-01",
                "type": "qa",
                "question": "为什么 0x80000000 触发 UB？",
                "options": "",
                "answer": "int32 对 -2^31 取负溢出属于 C 未定义行为",
                "notes": "[必然约束]",
                "extra": '{"topic_repo":"formal-verification-notes"}',
                "audio": "",
                "occlusion_image": "",
                "tags": ["dual-track"],
            }
        ],
    }
    (pending / "fv-1.json").write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")

    col = _FakeCol()
    res1 = outbox_core.drain_outbox_into_collection(col, outbox_dir=outbox, template_dir=tdir)
    assert res1["added"] == 1
    assert res1["skipped"] == 0
    assert res1["template_updated"] is True
    assert not list(pending.glob("*.json"))
    assert len(list((outbox / "imported").glob("*.json"))) == 1

    # Re-queuing the exact same card ID must be cleanly skipped
    (pending / "fv-dup.json").write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
    res2 = outbox_core.drain_outbox_into_collection(col, outbox_dir=outbox, template_dir=tdir)
    assert res2["added"] == 0
    assert res2["skipped"] == 1
    assert res2["template_updated"] is False
    assert res2["stray_files"] == []
    assert res2["warnings"] == []

    # Stray non-JSON files (e.g. .apkg) are reported cleanly without being deleted; dotfiles ignored
    (pending / "stale-deck.apkg").write_bytes(b"PK\x03\x04")
    (pending / ".DS_Store").write_bytes(b"\x00")
    res3 = outbox_core.drain_outbox_into_collection(col, outbox_dir=outbox, template_dir=tdir)
    assert res3["files"] == 0
    assert res3["stray_files"] == ["stale-deck.apkg"]
    assert len(res3["warnings"]) == 1
    assert "stale-deck.apkg" in res3["warnings"][0]
    assert (pending / "stale-deck.apkg").is_file()


def test_source_backlink_read_open_and_security(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"
    dl_dir = tmp_path / "downloads"
    brain_dir = tmp_path / "brain"
    unit_dir = learn_dir / "comp3003-exam" / "units" / "u01-test"
    unit_dir.mkdir(parents=True)
    dl_dir.mkdir(parents=True)
    outside = tmp_path / "secret.md"
    outside.write_text("TOP SECRET", encoding="utf-8")

    lecture = unit_dir / "lecture.md"
    lecture.write_text(
        "# u01 讲稿\n\n## 基带编码\nAMI：比特 0 编 0，比特 1 交替 +1/-1。\n\n## 频带调制\n2ASK 控幅。\n",
        encoding="utf-8",
    )
    pdf_file = dl_dir / "Chapter2-Physical Layer(1).pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n")

    conv_id = "8ced8896-1062-4eff-9016-a8bc772834f8"
    logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "transcript.jsonl").write_text(
        json.dumps({"step_index": 3636, "type": "PLANNER_RESPONSE", "content": "short...", "truncated_fields": ["content"]}) + "\n",
        encoding="utf-8",
    )
    (logs_dir / "transcript_full.jsonl").write_text(
        json.dumps({"step_index": 3636, "type": "PLANNER_RESPONSE", "content": "完整原会话讲稿：2PSK 绝对相位翻转。"}) + "\n",
        encoding="utf-8",
    )

    spawned: list[tuple[list[str], Path | None]] = []

    def fake_spawn(cmd: list[str], cwd: Path | None) -> None:
        spawned.append((cmd, cwd))

    # 1. read_source from local lecture.md section
    res1 = portal_core.handle_dtp_command(
        'dtp:read_source:{"file":"comp3003-exam/units/u01-test/lecture.md","section":"基带编码"}',
        learn_dir=learn_dir,
        downloads_dir=dl_dir,
        agy_brain_dir=brain_dir,
        spawner=fake_spawn,
    )
    assert res1["handled"] is True
    assert "__ankiPortalShowSource" in res1["js"]
    assert "AMI：比特 0 编 0" in res1["text"]
    assert "2ASK 控幅" not in res1["text"]

    # 2. read_source fallback to agy session transcript_full.jsonl when file absent
    res2 = portal_core.handle_dtp_command(
        f'dtp:read_source:{{"session":"agy:{conv_id}#3636"}}',
        learn_dir=learn_dir,
        downloads_dir=dl_dir,
        agy_brain_dir=brain_dir,
        spawner=fake_spawn,
    )
    assert "完整原会话讲稿：2PSK" in res2["text"]

    # 3. traversal guard blocks reading outside learn_dir and falls back to excerpt
    res_block = portal_core.handle_dtp_command(
        'dtp:read_source:{"file":"../secret.md","excerpt":"安全兜底摘录"}',
        learn_dir=learn_dir,
        downloads_dir=dl_dir,
        agy_brain_dir=brain_dir,
        spawner=fake_spawn,
    )
    assert "TOP SECRET" not in res_block["text"]
    assert "安全兜底摘录" in res_block["text"]

    # 4. open_source & open_pdf
    res_open = portal_core.handle_dtp_command(
        'dtp:open_source:{"file":"comp3003-exam/units/u01-test/lecture.md"}',
        learn_dir=learn_dir,
        spawner=fake_spawn,
    )
    assert res_open["handled"] is True
    assert spawned[-1][0] == ["open", str(lecture.resolve())]

    res_pdf = portal_core.handle_dtp_command(
        'dtp:open_pdf:{"pdf":"Chapter2-Physical Layer(1).pdf","page":9}',
        learn_dir=learn_dir,
        downloads_dir=dl_dir,
        spawner=fake_spawn,
    )
    assert res_pdf["handled"] is True
    assert "第 9 页" in res_pdf["toast"]
    assert any("Chapter2-Physical" in arg for arg in spawned[-1][0])

    # 5. open_pdf rejects non-pdf & traversal
    before = len(spawned)
    portal_core.handle_dtp_command(
        'dtp:open_pdf:{"pdf":"../secret.md"}',
        learn_dir=learn_dir,
        downloads_dir=dl_dir,
        spawner=fake_spawn,
    )
    assert len(spawned) == before


def test_desktop_log_attempt_and_append_note(tmp_path: Path) -> None:
    learn_dir = tmp_path / "learn"

    # 1. Silent fill attempt logging -> _anki_outbox/attempt_history.jsonl
    res_att = portal_core.handle_dtp_command(
        'dtp:log_attempt:{"card_id":101,"note_id":202,"code":"F-CH5-25a","kind":"fill",'
        '"deck":"COMP3003","outcome":"wrong","confidence":"high",'
        '"items":[{"user":"报文","expected":"FIN","status":"wrong"}]}',
        learn_dir=learn_dir,
    )
    assert res_att["handled"] is True
    assert "toast" not in res_att
    assert "__ankiPortalShowAttempts" in res_att["js"]
    assert len(res_att["attempts"]) == 1
    log_path = Path(res_att["log_path"])
    assert log_path.name == "attempt_history.jsonl"
    rec = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["code"] == "F-CH5-25a"
    assert rec["outcome"] == "wrong"
    assert rec["items"][0]["user"] == "报文"

    # 1b. read_attempts returns recorded entries & renders callback JS
    res_read = portal_core.handle_dtp_command(
        'dtp:read_attempts:{"code":"F-CH5-25a","card_id":101,"limit":5}',
        learn_dir=learn_dir,
    )
    assert res_read["handled"] is True
    assert "__ankiPortalShowAttempts" in res_read["js"]
    assert len(res_read["attempts"]) == 1
    assert res_read["attempts"][0]["outcome"] == "wrong"
    assert len(portal_core.read_card_attempts("NON-EXISTENT", learn_dir=learn_dir)) == 0

    # 2. format_mistake_note_append escapes HTML & appends cleanly
    updated, plain = portal_core.format_mistake_note_append(
        "原解析", "把 <FIN> 写成了报文", date_str="12-23"
    )
    assert plain == "[错因 12-23] 把 <FIN> 写成了报文"
    assert updated == "原解析<br>[错因 12-23] 把 &lt;FIN&gt; 写成了报文"

    # 3. append_note calls injected note_appender and returns refresh JS
    captured: list[tuple[int, int, str]] = []

    def fake_appender(note_id: int, card_id: int, text: str) -> dict[str, str]:
        captured.append((note_id, card_id, text))
        u, p = portal_core.format_mistake_note_append("原解析", text, date_str="12-23")
        return {"notes": u, "appended": p}

    res_note = portal_core.handle_dtp_command(
        'dtp:append_note:{"note_id":202,"card_id":101,"text":"忘了第3次挥手是FIN"}',
        learn_dir=learn_dir,
        note_appender=fake_appender,
    )
    assert res_note["handled"] is True
    assert captured == [(202, 101, "忘了第3次挥手是FIN")]
    assert "__ankiPortalNoteAppended" in res_note["js"]
    assert "[错因 12-23] 忘了第3次挥手是FIN" in res_note["notes"]


