"""Staging workspace, SQLite hit-frequency index, Phase H1 local retrieval, and steering bus."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_LEARN_DIR = Path.home() / "learn"
DEFAULT_MINERU_DIR = Path.home() / "Developer" / "mineru_ocrmypdf"
DEFAULT_LIBRARY_DB = Path.home() / "books_md" / "library.db"

_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+")
_HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$")

DEFAULT_LEARNER_PROFILE = """# Learner Profile (Editable)

- **表达纪律**：说正常大白话、平等交流；严禁说教口吻（禁止「切忌」「别…」「严禁」「直接拍板」）、严禁空洞口号与松散比喻；必须具体可操作、有真实案例。
- **严禁先用后定义（记号与前置零跳步）**：哪怕我数学/逻辑或背景基础好，也**绝不跳过任何领域专用记号、缩写或前置概念的显式定义**（基础好只代表推导步子可以大，不代表认识没交代来历的符号）。每个新符号、常数和概念首次出现必须按严格依赖顺序写清来历与含义；落盘的 Markdown 笔记宁可自洽完整、不怕长度，让我自己 0.5 秒跳过已会部分，绝不因省略定义造成假性「看不懂」。
- **反例驱动的共同建构 & 零表达摩擦**：进入深度概念迭代（`v0 → vN`）时，优先先抛旧模型的破裂场景/挑战（附轻量提示），让我先自己构造反例或提直觉修法，再对照正式理论落盘完整版；我可用大白话、伪代码或简写表达思路，由 Agent 代转为严谨形式化记号再核对，绝不把敲 LaTeX 当成思考门槛。
- **严格反谄媚（Anti-Sycophancy）**：对我提出的直觉方案必须冷峻诚实对齐——对的部分精确说出对应什么机制或替代路线，差的部分直接点破缺哪一步或隐含什么额外依赖，绝不硬夸。
- **跨学科通用**：涉猎数学、物理、化学、计算机/AI、经济学、法学、历史/政治、哲学、音乐等多个领域。按问题所属领域自身的一手语境作答，**绝不把非计算机问题硬扯到写代码**；仅当问题确实涉及 CS/工程时，可直接用 C / Python / Git / Linux / 体系结构 / AI Infra 作参照系。
- **工作抽象层意识**：每次先锁定当前想停留的抽象层（按该领域自然分层：如实务判断层 / 解题应用层 / 上层语言或调包层 / 底层机制与理论溯源层），显式标出「本层抽象 / 已屏蔽黑盒 / 穿透泄漏点」，严禁无故跨层倾倒无关底层细节。
- **追问 Eternal 本质（三阶标定）**：每条机制明确区分是 **`[必然约束]`**（问题本质逼出、换体系绕不开）、**`[维度取舍]`**（在哪些互斥维度对抗中选了中间某个点，两端替代方案各是什么），还是 **`[具体实现/特定语境]`**（仅特定库/OS/法域/历史时期的规定，不当永恒原理去背）。
- **克制用力与真实任务驱动**：遵循反古德哈特停止条件，优先用匹配当前领域与工作层的真实微任务检验，只在真实卡点（`blocks`）处深挖或制卡，绝不默认满负荷刷题轰炸。
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify_term(term: str) -> str:
    cleaned = _SLUG_RE.sub("-", term.strip()).strip("-_").lower()
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rstrip("-_")
    return cleaned or "concept"


def get_paths(learn_dir: Path | None = None) -> dict[str, Path]:
    base = Path(
        learn_dir or os.environ.get("DUAL_TRACK_LEARN_DIR") or DEFAULT_LEARN_DIR
    ).expanduser().resolve()
    staging_root = base / "_staging"
    return {
        "learn_dir": base,
        "staging_root": staging_root,
        "index_db": staging_root / "index.db",
        "profile": base / "learner-profile.md",
    }


def ensure_learner_profile(learn_dir: Path | None = None) -> str:
    paths = get_paths(learn_dir)
    paths["learn_dir"].mkdir(parents=True, exist_ok=True)
    profile = paths["profile"]
    if not profile.is_file():
        profile.write_text(DEFAULT_LEARNER_PROFILE, encoding="utf-8")
    return profile.read_text(encoding="utf-8").strip()


def _connect_index(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS captures (
            slug TEXT PRIMARY KEY,
            term TEXT NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 1,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'staging',
            related_repo TEXT,
            light_conv_id TEXT,
            heavy_conv_id TEXT,
            staging_dir TEXT NOT NULL,
            last_context_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    return conn


def record_capture(
    term: str,
    *,
    app: str = "",
    title: str = "",
    url: str = "",
    learn_dir: Path | None = None,
) -> dict[str, Any]:
    """Register a captured term in `_staging/index.db`, incrementing hit_count on repeat."""
    clean_term = " ".join(term.strip().split())
    if not clean_term:
        raise ValueError("Captured term must not be empty")

    paths = get_paths(learn_dir)
    slug = slugify_term(clean_term)
    staging_dir = paths["staging_root"] / slug
    staging_dir.mkdir(parents=True, exist_ok=True)

    now = _now_iso()
    context = {"app": app, "title": title, "url": url, "captured_at": now}

    with _connect_index(paths["index_db"]) as conn:
        existing = conn.execute(
            "SELECT * FROM captures WHERE slug = ?", (slug,)
        ).fetchone()
        if existing is None:
            hit_count = 1
            first_seen = now
            light_conv_id = None
            heavy_conv_id = None
            status = "staging"
            related_repo = None
            conn.execute(
                """
                INSERT INTO captures (
                    slug, term, hit_count, first_seen, last_seen,
                    status, staging_dir, last_context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    clean_term,
                    hit_count,
                    first_seen,
                    now,
                    status,
                    str(staging_dir),
                    json.dumps(context, ensure_ascii=False),
                ),
            )
        else:
            hit_count = int(existing["hit_count"]) + 1
            first_seen = str(existing["first_seen"])
            light_conv_id = existing["light_conv_id"]
            heavy_conv_id = existing["heavy_conv_id"]
            status = str(existing["status"])
            related_repo = existing["related_repo"]
            conn.execute(
                """
                UPDATE captures
                SET hit_count = ?, last_seen = ?, last_context_json = ?
                WHERE slug = ?
                """,
                (hit_count, now, json.dumps(context, ensure_ascii=False), slug),
            )
        conn.commit()

    meta = {
        "slug": slug,
        "term": clean_term,
        "hit_count": hit_count,
        "first_seen": first_seen,
        "last_seen": now,
        "status": status,
        "related_repo": related_repo,
        "light_conv_id": light_conv_id,
        "heavy_conv_id": heavy_conv_id,
        "context": context,
    }
    (staging_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    previous_steering = read_steering(staging_dir)
    dossier_path = staging_dir / "dossier.md"
    legacy_v0_path = staging_dir / "v0-draft.md"
    has_dossier = (
        (dossier_path.is_file() and dossier_path.stat().st_size > 0)
        or (legacy_v0_path.is_file() and legacy_v0_path.stat().st_size > 0)
    )
    return {
        **meta,
        "staging_dir": str(staging_dir),
        "is_repeat": hit_count > 1,
        "previous_steering": previous_steering,
        "has_dossier": has_dossier,
    }


def update_capture_fields(
    slug: str,
    *,
    learn_dir: Path | None = None,
    **fields: Any,
) -> None:
    allowed = {"status", "related_repo", "light_conv_id", "heavy_conv_id"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    paths = get_paths(learn_dir)
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    with _connect_index(paths["index_db"]) as conn:
        conn.execute(
            f"UPDATE captures SET {set_clause} WHERE slug = ?",
            [*updates.values(), slug],
        )
        conn.commit()

    meta_path = paths["staging_root"] / slug / "meta.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            meta = {"slug": slug}
        meta.update(updates)
        meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def list_staging(
    *, learn_dir: Path | None = None, limit: int = 30
) -> list[dict[str, Any]]:
    paths = get_paths(learn_dir)
    if not paths["index_db"].is_file():
        return []
    with _connect_index(paths["index_db"]) as conn:
        rows = conn.execute(
            """
            SELECT * FROM captures
            ORDER BY hit_count DESC, last_seen DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        sdir = Path(row["staging_dir"])
        heavy_status = read_heavy_status(sdir)
        items.append(
            {
                "slug": row["slug"],
                "term": row["term"],
                "hit_count": row["hit_count"],
                "first_seen": row["first_seen"],
                "last_seen": row["last_seen"],
                "status": row["status"],
                "related_repo": row["related_repo"],
                "heavy_state": heavy_status.get("state", "unknown"),
                "has_dossier": (sdir / "dossier.md").is_file() or (sdir / "v0-draft.md").is_file(),
                "staging_dir": str(sdir),
            }
        )
    return items


# ── Steering Bus (append-only JSONL) ─────────────────────────────────────────


def append_steering(
    staging_dir: Path | str,
    text: str,
    *,
    kind: str = "feedback",
) -> int:
    sdir = Path(staging_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    path = sdir / "steering.jsonl"
    entry = {"ts": _now_iso(), "kind": kind, "text": text.strip()}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return len(read_steering(sdir))


def read_steering(staging_dir: Path | str) -> list[dict[str, Any]]:
    path = Path(staging_dir) / "steering.jsonl"
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def write_heavy_status(
    staging_dir: Path | str, state: str, **extra: Any
) -> dict[str, Any]:
    sdir = Path(staging_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    payload = {"state": state, "updated_at": _now_iso(), **extra}
    status_path = sdir / "heavy-status.json"
    part = status_path.with_suffix(".json.part")
    part.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    part.replace(status_path)
    return payload


def read_heavy_status(staging_dir: Path | str) -> dict[str, Any]:
    path = Path(staging_dir) / "heavy-status.json"
    if not path.is_file():
        return {"state": "not_started"}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"state": "unknown"}


def append_light_log(staging_dir: Path | str, role: str, text: str) -> None:
    path = Path(staging_dir) / "light-log.md"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"### {role} ({_now_iso()})\n\n{text.strip()}\n\n")


# ── Phase H1 Deterministic Local Retrieval (<150ms) ──────────────────────────


def _search_local_book_library(
    term: str, *, library_db: Path | None = None, limit: int = 5
) -> list[dict[str, Any]]:
    db_path = Path(
        library_db or os.environ.get("MINERU_BOOK_LIBRARY") or DEFAULT_LIBRARY_DB
    ).expanduser()
    if db_path.is_dir():
        db_path = db_path / "library.db"
    if not db_path.is_file():
        return []
    mineru_dir = Path(
        os.environ.get("MINERU_REPO_DIR") or DEFAULT_MINERU_DIR
    ).expanduser()
    if mineru_dir.is_dir() and str(mineru_dir) not in sys.path:
        sys.path.insert(0, str(mineru_dir))
    try:
        import book_index  # type: ignore[import-not-found]

        hits = book_index.search_books(term, library=db_path, limit=limit)
        if not hits and " " in term.strip():
            hits = book_index.search_books(
                term, library=db_path, limit=limit, match_any=True
            )
        return hits
    except Exception:
        return []


def _scan_learn_repos(
    term: str, *, learn_dir: Path | None = None
) -> list[dict[str, Any]]:
    paths = get_paths(learn_dir)
    base = paths["learn_dir"]
    if not base.is_dir():
        return []

    tokens = [
        t.casefold()
        for t in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_+#.-]{2,}", term)
    ]
    if not tokens:
        tokens = [term.strip().casefold()]

    matches: list[dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        readme = child / "README.md"
        if not readme.is_file():
            continue
        try:
            text = readme.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        lower_name = child.name.casefold()
        lower_text = text.casefold()
        score = 0
        matched_lines: list[str] = []
        headings: list[str] = []
        for line in text.splitlines():
            hm = _HEADING_RE.match(line)
            if hm:
                headings.append(hm.group(1))
            if any(tok in line.casefold() for tok in tokens):
                score += 1
                if len(matched_lines) < 3:
                    matched_lines.append(line.strip()[:160])
        if any(tok in lower_name for tok in tokens):
            score += 5
        if score > 0:
            matches.append(
                {
                    "repo": child.name,
                    "path": str(child),
                    "score": score,
                    "headings": headings[:6],
                    "matched_lines": matched_lines,
                }
            )
    matches.sort(key=lambda m: -m["score"])
    return matches[:5]


DEFAULT_AGY_SUMMARIES_DB = (
    Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
)
DEFAULT_MN_CONFIG_DIR = Path.home() / ".config" / "mn-bridge"
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _search_marginnote_notes(
    term: str,
    *,
    mn_base: str | None = None,
    mn_token: str | None = None,
    timeout: float = 0.18,
    limit: int = 2,
) -> list[dict[str, str]]:
    """Fast (<180ms hard cap), fail-silent MarginNote `/search?scope=notes` old-note wakeup."""
    clean = term.strip()
    if len(clean) < 2:
        return []
    if mn_base is None and mn_token is None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return []
        token_path = DEFAULT_MN_CONFIG_DIR / "token"
        if not token_path.is_file():
            return []
        try:
            token = token_path.read_text(encoding="utf-8").strip()
            base_path = DEFAULT_MN_CONFIG_DIR / "base"
            base = (
                base_path.read_text(encoding="utf-8").strip().rstrip("/")
                if base_path.is_file()
                else "http://127.0.0.1:42340/bridge/v1"
            )
        except OSError:
            return []
    else:
        base = (mn_base or "http://127.0.0.1:42340/bridge/v1").rstrip("/")
        token = mn_token or ""
    if not token:
        return []

    import urllib.error
    import urllib.parse
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
            raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)

    url = f"{base}/search?q={urllib.parse.quote(clean)}&scope=notes"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    notes = payload.get("notes") if isinstance(payload, dict) else None
    if not isinstance(notes, list):
        return []
    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in notes:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("noteid") or "")
        if not nid or nid in seen:
            continue
        raw_snip = str(item.get("snippet") or item.get("title") or "")
        clean_snip = re.sub(r"\s+", " ", _HTML_TAG_RE.sub("", raw_snip)).strip()
        if not clean_snip:
            continue
        seen.add(nid)
        hits.append(
            {
                "noteid": nid,
                "topic_title": str(item.get("topicTitle") or "MarginNote").strip()[:40],
                "title": str(item.get("title") or "").strip()[:80],
                "snippet": clean_snip[:160],
                "deep_link": f"marginnote4app://note/{nid}",
            }
        )
        if len(hits) >= limit:
            break
    return hits


def _search_local_sessions(
    term: str, *, summaries_db: Path | None = None, limit: int = 2
) -> list[dict[str, str]]:
    """Fast (<15ms) read-only FTS5 lookup over local `agy` conversation summaries."""
    clean = term.strip()
    if len(clean) < 2:
        return []
    if summaries_db is None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return []
        env_db = os.environ.get("AGY_CONVERSATION_SUMMARIES_DB")
        db_path = Path(env_db).expanduser() if env_db else DEFAULT_AGY_SUMMARIES_DB
    else:
        db_path = Path(summaries_db).expanduser()
    if not db_path.is_file():
        return []

    fts_query = '"' + clean.replace('"', '""') + '"'
    results: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.2)
        try:
            rows = conn.execute(
                """
                SELECT f.conversation_id, s.title,
                       snippet(conversations_fts, 14, '', '', '…', 20) AS snip
                FROM conversations_fts f
                JOIN conversation_summaries s ON s.conversation_id = f.conversation_id
                WHERE conversations_fts MATCH ?
                  AND COALESCE(s.title, '') != ''
                  AND COALESCE(s.agent_name, '') != 'light-track'
                ORDER BY bm25(conversations_fts)
                LIMIT ?
                """,
                (fts_query, limit * 3),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    for conv_id, title, snip in rows:
        cid = str(conv_id or "")
        if not cid or cid in seen_ids:
            continue
        clean_snip = re.sub(r"\s+", " ", str(snip or "")).strip()
        if not clean_snip:
            continue
        seen_ids.add(cid)
        results.append(
            {
                "conversation_id": cid,
                "title": str(title).strip()[:60],
                "snippet": clean_snip[:160],
            }
        )
        if len(results) >= limit:
            break
    return results


def run_h1_local_retrieval(
    term: str,
    staging_dir: Path | str,
    *,
    learn_dir: Path | None = None,
    library_db: Path | None = None,
    summaries_db: Path | None = None,
    mn_base: str | None = None,
    mn_token: str | None = None,
) -> dict[str, Any]:
    """Deterministic local retrieval across `~/books_md/library.db`, `~/learn/`, local sessions, and MarginNote."""
    sdir = Path(staging_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    book_hits = _search_local_book_library(term, library_db=library_db, limit=5)
    repo_hits = _scan_learn_repos(term, learn_dir=learn_dir)
    session_hits = _search_local_sessions(term, summaries_db=summaries_db, limit=2)
    mn_hits = _search_marginnote_notes(term, mn_base=mn_base, mn_token=mn_token, limit=2)
    unparsed_books: list[dict[str, Any]] = []
    try:
        import source_acquire

        unparsed_books = source_acquire.scan_local_unparsed_books(
            term, library_db=library_db, limit=3
        )
    except Exception:
        unparsed_books = []
    sources = {
        "term": term,
        "retrieved_at": _now_iso(),
        "book_hits": book_hits,
        "unparsed_local_books": unparsed_books,
        "learn_repos": repo_hits,
        "session_hits": session_hits,
        "mn_hits": mn_hits,
    }
    (sdir / "sources.json").write_text(
        json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if repo_hits:
        slug = sdir.name
        update_capture_fields(slug, learn_dir=learn_dir, related_repo=repo_hits[0]["repo"])
    return sources


# ── Promote Staging Draft → ~/learn/<slug>-notes/ Git Repo ──────────────────


def promote_to_learn_repo(
    slug: str,
    *,
    learn_dir: Path | None = None,
    repo_name: str | None = None,
) -> Path:
    """Promote `_staging/<slug>` (and its source dossier) into a git-versioned `~/learn/<repo>`."""
    paths = get_paths(learn_dir)
    sdir = paths["staging_root"] / slug
    if not sdir.is_dir():
        raise FileNotFoundError(f"Staging directory not found: {sdir}")
    dossier_path = sdir / "dossier.md"
    legacy_v0 = sdir / "v0-draft.md"
    meta_path = sdir / "meta.json"
    meta = (
        json.loads(meta_path.read_text(encoding="utf-8"))
        if meta_path.is_file()
        else {"term": slug}
    )
    term = meta.get("term") or slug
    target_name = repo_name or f"{slug}-notes"
    repo_dir = paths["learn_dir"] / target_name
    repo_dir.mkdir(parents=True, exist_ok=True)

    if dossier_path.is_file():
        (repo_dir / "sources-dossier.md").write_text(
            dossier_path.read_text(encoding="utf-8"), encoding="utf-8"
        )

    readme_path = repo_dir / "README.md"
    if not readme_path.is_file():
        if not dossier_path.is_file() and legacy_v0.is_file():
            readme_path.write_text(legacy_v0.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            readme_path.write_text(
                f"# {term} · v0\n\n（一手参考资料见 `sources-dossier.md`；待在交互重线澄清目标后共建 v0。）\n",
                encoding="utf-8",
            )

    state_path = repo_dir / "state.md"
    if not state_path.is_file():
        state_path.write_text(
            f"# {term} · Learning State\n\n"
            f"- Promoted from: `{sdir}`\n"
            f"- Heavy Conversation ID: `{meta.get('heavy_conv_id') or ''}`\n\n"
            "## Working Layer & Target\n"
            "- layer: (待在重线首轮锁定) | target: L1\n\n"
            "## Reality Map (useful / blocks / fuzzy / open)\n"
            "- useful: (待填写)\n"
            "- blocks: (硬卡点，对应 P0 原子卡)\n"
            "- fuzzy: (半生不熟需串联巩固的点，对应 P1 导图/链式卡)\n"
            "- drill_down_hooks: (已屏蔽但未来可能需下钻的入口)\n\n"
            "## Next Cycle\n"
            "- Action: 在重线澄清目标层与边界后进入首轮讲解或微任务\n"
            "- Revisit: (待定)\n",
            encoding="utf-8",
        )

    if not (repo_dir / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        subprocess.run(["git", "add", "README.md", "state.md"], cwd=repo_dir, check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", f"v0: promote {term} from dual-track staging"],
            cwd=repo_dir,
            check=True,
        )

    update_capture_fields(slug, learn_dir=learn_dir, status="promoted", related_repo=target_name)
    return repo_dir
