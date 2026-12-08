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

