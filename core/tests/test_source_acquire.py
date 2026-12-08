"""Unit tests for L0/L1/L2 source acquisition (`source_acquire.py`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import source_acquire  # noqa: E402


def test_scan_local_unparsed_books_matches_titles_and_skips_hashes(tmp_path: Path) -> None:
    mndocs = tmp_path / "MNDocs"
    mndocs.mkdir()
    (mndocs / "C语言程序设计现代方法(第2版).pdf").write_bytes(b"%PDF-1.4 sample")
    (mndocs / "017a3375ffef58e5618e3cf3796c8889.pdf").write_bytes(b"%PDF-1.4 hash")
    (mndocs / "线性代数.pdf").write_bytes(b"%PDF-1.4 other")

    hits = source_acquire.scan_local_unparsed_books(
        "C 语言 现代方法", search_dirs=[mndocs], library_db=tmp_path / "empty.db"
    )
    assert len(hits) == 1
    assert "现代方法" in hits[0]["title"]
    assert hits[0]["suggested_book_id"]


def test_parse_l2_discovery_response_extracts_open_and_paid() -> None:
    raw = (
        "Here are authoritative open-access primary sources:\n```json\n"
        + json.dumps(
            {
                "open_sources": [
                    {
                        "book_id": "compcert-memory-model",
                        "title": "The CompCert Memory Model v2",
                        "url": "https://inria.hal.science/hal-00703441v1/document",
                        "format": "pdf",
                        "why": "CompCert 块-偏移内存模型一手论文",
                    }
                ],
                "paid_recommendations": [
                    {"title": "Types and Programming Languages", "author": "Benjamin C. Pierce", "why": "类型系统圣经"}
                ],
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    parsed = source_acquire.parse_l2_discovery_response(raw)
    assert len(parsed["open_sources"]) == 1
    assert parsed["open_sources"][0]["book_id"] == "compcert-memory-model"
    assert len(parsed["paid_recommendations"]) == 1
