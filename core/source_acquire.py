"""Three-tier Source Discovery & Whole-Book Ingestion Cascade (L0 / L1 / L2).

- L0: Instant local FTS5 search across indexed books (`~/books_md/library.db`)
- L1: Local unparsed book discovery (MarginNote 5 `MNDocs` + `~/Downloads`), with whole-book MinerU ingest
- L2: Authoritative open-access primary source discovery (legal free PDFs/HTML/specs) + MinerU `parse-url` ingest
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import agy_runner
import staging

DEFAULT_MNDOCS_DIR = (
    Path.home()
    / "Library"
    / "Mobile Documents"
    / "iCloud~QReader~MarginStudy~easy"
    / "Documents"
    / "MNDocs"
)
DEFAULT_DOWNLOADS_DIR = Path.home() / "Downloads"
DEFAULT_BOOKS_RAW_DIR = Path.home() / "books_md" / "raw"
DEFAULT_BOOKS_PDF_DIR = Path.home() / "books_md" / "pdfs"

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_+#.-]{2,}")
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+")


def slugify_book_id(text: str) -> str:
    cleaned = _SLUG_RE.sub("-", text.strip()).strip("-_").lower()
    if len(cleaned) > 48:
        cleaned = cleaned[:48].rstrip("-_")
    return cleaned or "book"


def _query_tokens(topic: str) -> list[str]:
    tokens = [t.casefold() for t in _TOKEN_RE.findall(topic)]
    # Keep shorter meaningful domain tokens like "c" if explicitly standalone
    for word in topic.split():
        w = word.strip().casefold()
        if w in {"c", "r", "go", "pl", "os", "ai", "ml"} and w not in tokens:
            tokens.append(w)
    return tokens or [topic.strip().casefold()]


def _indexed_source_names(library_db: Path | None = None) -> set[str]:
    db_path = Path(
        library_db or os.environ.get("MINERU_BOOK_LIBRARY") or staging.DEFAULT_LIBRARY_DB
    ).expanduser()
    if db_path.is_dir():
        db_path = db_path / "library.db"
    if not db_path.is_file():
        return set()
    import sqlite3

    names: set[str] = set()
    try:
        with sqlite3.connect(str(db_path)) as conn:
            for row in conn.execute("SELECT book_id, title, source_path, source_pdf FROM books"):
                for item in row:
                    if item:
                        names.add(Path(str(item)).stem.casefold())
                        names.add(str(item).casefold())
    except Exception:
        pass
    return names


def scan_local_unparsed_books(
    topic: str,
    *,
    search_dirs: list[Path] | None = None,
    library_db: Path | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """L1: Fast scan of local unparsed PDFs (MNDocs + Downloads) matching topic tokens."""
    dirs = search_dirs if search_dirs is not None else [DEFAULT_MNDOCS_DIR, DEFAULT_DOWNLOADS_DIR]
    tokens = _query_tokens(topic)
    already_indexed = _indexed_source_names(library_db)

    matches: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for directory in dirs:
        d = Path(directory).expanduser()
        if not d.is_dir():
            continue
        try:
            pdfs = list(d.glob("*.pdf"))
        except OSError:
            continue
        for pdf in pdfs:
            stem_low = pdf.stem.casefold()
            # Skip opaque hex-hash filenames in MNDocs
            if re.fullmatch(r"[0-9a-f]{24,}", stem_low):
                continue
            if stem_low in already_indexed:
                continue
            score = 0
            for tok in tokens:
                if len(tok) == 1:
                    if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", stem_low):
                        score += 1
                elif tok in stem_low:
                    score += 2
            if score > 0:
                resolved = str(pdf.resolve())
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                try:
                    size_mb = round(pdf.stat().st_size / (1024 * 1024), 1)
                except OSError:
                    size_mb = 0.0
                matches.append(
                    {
                        "title": pdf.stem,
                        "path": resolved,
                        "source_dir": d.name,
                        "size_mb": size_mb,
                        "score": score,
                        "suggested_book_id": slugify_book_id(pdf.stem),
                    }
                )
    matches.sort(key=lambda m: (-m["score"], m["size_mb"]))
    return matches[:limit]


def verify_source_url(url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """Check whether a candidate open-access URL is reachable and detect PDF vs HTML."""
    headers = {"User-Agent": "Mozilla/5.0 (DualTrackLearn/0.1)"}
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, headers={**headers, **({"Range": "bytes=0-1024"} if method == "GET" else {})}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                final_url = resp.geturl()
                is_pdf = "pdf" in ctype or final_url.lower().endswith(".pdf")
                return {
                    "ok": resp.status < 400,
                    "status": resp.status,
                    "final_url": final_url,
                    "content_type": ctype,
                    "format": "pdf" if is_pdf else "html",
                }
        except urllib.error.HTTPError as exc:
            if method == "HEAD" and exc.code in {403, 405}:
                continue
            return {"ok": False, "status": exc.code, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": 0, "error": str(exc)}
    return {"ok": False, "status": 0, "error": "unreachable"}


def build_l2_discovery_prompt(topic: str, *, limit: int = 3) -> str:
    return (
        f"请为主题「{topic}」检索最多 {limit} 份**权威、官方免费合法公开**的一手教材、标准草案、经典论文或高校公开讲义。\n\n"
        "硬性要求：\n"
        "1. **只选官方/高校/标准组织/作者主页的合法公开链接**（如 .edu、inria.fr、hal.science、open-std.org、frama-c.com、oracle.com、arxiv.org、官方开源书站等），严禁任何盗版站、Z-Lib 或低质搬运博客。\n"
        "2. 优先直接可下载的 **PDF 直链**（或结构清晰的官方单页 HTML 文档）。\n"
        "3. 如果该领域最经典的书属于付费版权书（无免费公开 PDF），请放入 `paid_recommendations` 字段只标书名与作者，绝不给盗版链接。\n"
        "4. 只输出严格 JSON 对象：\n"
        "```json\n"
        "{\n"
        '  "open_sources": [\n'
        "    {\n"
        '      "book_id": "compcert-memory-model",\n'
        '      "title": "The CompCert Memory Model (Version 2)",\n'
        '      "url": "https://...",\n'
        '      "format": "pdf",\n'
        '      "why": "一句话说明它补齐了哪块一手知识"\n'
        "    }\n"
        "  ],\n"
        '  "paid_recommendations": [\n'
        '    {"title": "书名", "author": "作者", "why": "核心章节与价值"}\n'
        "  ]\n"
        "}\n"
        "```"
    )


def parse_l2_discovery_response(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    candidates = [text]
    for m in _JSON_BLOCK_RE.finditer(text):
        candidates.insert(0, m.group(1).strip())
    first, last = text.find("{"), text.rfind("}")
    if first != -1 and last > first:
        candidates.append(text[first : last + 1])

    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            open_sources = []
            for item in data.get("open_sources") or []:
                if not isinstance(item, dict) or not item.get("url"):
                    continue
                url = str(item["url"]).strip()
                if not url.startswith(("http://", "https://")):
                    continue
                title = str(item.get("title") or url).strip()
                book_id = slugify_book_id(str(item.get("book_id") or title))
                fmt = "pdf" if str(item.get("format") or "").lower() == "pdf" or url.lower().endswith(".pdf") else "html"
                open_sources.append(
                    {
                        "book_id": book_id,
                        "title": title,
                        "url": url,
                        "format": fmt,
                        "why": str(item.get("why") or "").strip(),
                    }
                )
            paid = [p for p in (data.get("paid_recommendations") or []) if isinstance(p, dict)]
            return {"open_sources": open_sources, "paid_recommendations": paid}
    raise ValueError("无法解析公开一手资料检索结果。")


def discover_open_sources(
    topic: str,
    *,
    model: str = agy_runner.DEFAULT_HEAVY_MODEL,
    limit: int = 3,
    verify_urls: bool = True,
) -> dict[str, Any]:
    """L2: Discover authoritative legal open-access primary sources via `agy`."""
    res = agy_runner.run_agy_headless(
        build_l2_discovery_prompt(topic, limit=limit),
        model=model,
        timeout_seconds=150,
    )
    parsed = parse_l2_discovery_response(str(res.get("response") or ""))
    if verify_urls:
        verified = []
        for item in parsed["open_sources"]:
            check = verify_source_url(item["url"])
            item["verified"] = check.get("ok", False)
            if check.get("ok"):
                item["url"] = check.get("final_url", item["url"])
                item["format"] = check.get("format", item["format"])
            else:
                item["verify_error"] = check.get("error") or f"HTTP {check.get('status')}"
            verified.append(item)
        parsed["open_sources"] = verified
    return parsed


def _mineru_python(mineru_dir: Path | None = None) -> tuple[Path, list[str]]:
    mdir = Path(mineru_dir or os.environ.get("MINERU_REPO_DIR") or staging.DEFAULT_MINERU_DIR).expanduser().resolve()
    venv_py = mdir / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return mdir, [str(venv_py), str(mdir / "mineru_batch.py")]
    return mdir, ["uv", "run", "--project", str(mdir), "python", str(mdir / "mineru_batch.py")]


def ingest_local_pdf_whole(
    pdf_path: Path,
    *,
    book_id: str | None = None,
    title: str | None = None,
    mineru_dir: Path | None = None,
    library_db: Path | None = None,
) -> dict[str, Any]:
    """Whole-book MinerU parse + FTS5 index (no partial slicing — MinerU bottleneck is transfer)."""
    pdf = Path(pdf_path).expanduser().resolve()
    if not pdf.is_file():
        raise FileNotFoundError(f"PDF 不存在：{pdf}")
    mdir, base_cmd = _mineru_python(mineru_dir)
    bid = slugify_book_id(book_id or pdf.stem)
    book_title = title or pdf.stem
    DEFAULT_BOOKS_RAW_DIR.mkdir(parents=True, exist_ok=True)

    parse_cmd = [*base_cmd, "parse", str(pdf), str(DEFAULT_BOOKS_RAW_DIR)]
    subprocess.run(parse_cmd, cwd=str(mdir), check=True)

    book_dir = DEFAULT_BOOKS_RAW_DIR / pdf.stem
    if not book_dir.is_dir():
        book_dir = DEFAULT_BOOKS_RAW_DIR / bid
    index_cmd = [*base_cmd, "index", str(book_dir), "--book-id", bid, "--title", book_title]
    if library_db:
        index_cmd.extend(["--library", str(library_db)])
    subprocess.run(index_cmd, cwd=str(mdir), check=True)
    return {"book_id": bid, "title": book_title, "source": str(pdf), "output_dir": str(book_dir)}


def download_pdf_locally(url: str, dest_path: Path, *, timeout: float = 60.0) -> Path:
    """Download a remote PDF locally and verify `%PDF-` magic bytes before MinerU upload."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (DualTrackLearn/0.1)"})
    part = dest_path.with_suffix(".pdf.part")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        head = resp.read(8)
        if not head.startswith(b"%PDF-"):
            raise ValueError(f"URL 未返回有效 PDF（响应头 {resp.headers.get('Content-Type')}）：{url}")
        with part.open("wb") as fh:
            fh.write(head)
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
    part.replace(dest_path)
    return dest_path


def ingest_remote_source(
    url: str,
    *,
    book_id: str,
    title: str,
    fmt: str = "pdf",
    mineru_dir: Path | None = None,
    library_db: Path | None = None,
) -> dict[str, Any]:
    """Ingest an authoritative remote PDF (download locally -> whole-book MinerU upload) or HTML URL."""
    bid = slugify_book_id(book_id)
    if fmt == "pdf":
        local_pdf = download_pdf_locally(url, DEFAULT_BOOKS_PDF_DIR / f"{bid}.pdf")
        res = ingest_local_pdf_whole(
            local_pdf,
            book_id=bid,
            title=title,
            mineru_dir=mineru_dir,
            library_db=library_db,
        )
        res["url"] = url
        res["model"] = "vlm"
        return res

    mdir, base_cmd = _mineru_python(mineru_dir)
    out_dir = DEFAULT_BOOKS_RAW_DIR / bid
    out_dir.mkdir(parents=True, exist_ok=True)
    parse_cmd = [
        *base_cmd,
        "parse-url",
        url,
        str(out_dir),
        "--model",
        "MinerU-HTML",
        "--title",
        title,
    ]
    subprocess.run(parse_cmd, cwd=str(mdir), check=True)

    index_cmd = [*base_cmd, "index", str(out_dir), "--book-id", bid, "--title", title]
    if library_db:
        index_cmd.extend(["--library", str(library_db)])
    subprocess.run(index_cmd, cwd=str(mdir), check=True)
    return {
        "book_id": bid,
        "title": title,
        "url": url,
        "model": "MinerU-HTML",
        "output_dir": str(out_dir),
    }


def cascade_discover(
    topic: str,
    *,
    include_web: bool = True,
    library_db: Path | None = None,
    search_dirs: list[Path] | None = None,
    model: str = agy_runner.DEFAULT_HEAVY_MODEL,
) -> dict[str, Any]:
    """Run L0 -> L1 -> L2 source discovery cascade for a topic."""
    l0_hits = staging._search_local_book_library(topic, library_db=library_db, limit=5)
    l1_unparsed = scan_local_unparsed_books(topic, search_dirs=search_dirs, library_db=library_db)
    l2_result: dict[str, Any] = {"open_sources": [], "paid_recommendations": []}
    if include_web:
        l2_result = discover_open_sources(topic, model=model, limit=3, verify_urls=True)
    return {
        "topic": topic,
        "l0_indexed": l0_hits,
        "l1_local_unparsed": l1_unparsed,
        "l2_open_sources": l2_result["open_sources"],
        "l2_paid_recommendations": l2_result["paid_recommendations"],
    }
