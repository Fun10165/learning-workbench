"""Offline unit tests for read-only MarginNote Agent Bridge client (`mn_bridge.py`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dual_track  # noqa: E402
import mn_bridge  # noqa: E402


FAKE_PNG = b"\x89PNG\r\n\x1a\nfake-pencil-image"


def _make_fake_transport(routes: dict[tuple[str, str], tuple[str, bytes]]) -> Any:
    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        _timeout: float,
    ) -> tuple[int, str, bytes]:
        assert "Origin" not in headers
        path = url.split("/bridge/v1", 1)[1]
        if path == "/status":
            authed = headers.get("Authorization") == "Bearer test-secret-token"
            payload = {
                "app": "MarginNote 4",
                "appVersion": "5.0.3",
                "bridgeApiVersion": "0.93",
                "guideVersion": "0.93",
                "instanceNonce": "nonce-123",
                "authorized": authed,
                "routeCount": 157,
            }
            return 200, "application/json", json.dumps(payload).encode("utf-8")
        assert headers.get("Authorization") == "Bearer test-secret-token"
        key = (method, path)
        if key not in routes:
            raise AssertionError(f"Unexpected route: {key} (body={body!r})")
        ctype, raw = routes[key]
        return 200, ctype, raw

    return _transport


def test_mn_client_check_connection_and_no_token_leak() -> None:
    client = mn_bridge.MNClient(
        base_url="http://127.0.0.1:42340/bridge/v1",
        token="test-secret-token",
        transport=_make_fake_transport({}),
    )
    assert "test-secret-token" not in repr(client)
    st = client.check_connection()
    assert st["ok"] is True
    assert st["authorized"] is True
    assert st["bridge_api_version"] == "0.93"
    assert "test-secret-token" not in json.dumps(st)


def test_mn_client_inspect_study_set_and_pull_card_to_staging(tmp_path: Path) -> None:
    routes: dict[tuple[str, str], tuple[str, bytes]] = {
        ("GET", "/library/study-sets"): (
            "application/json",
            json.dumps(
                {
                    "studySets": [
                        {"topicid": "SS-ANA", "title": "分析", "noteCount": 1350},
                        {"topicid": "SS-ALG", "title": "代数", "noteCount": 395},
                    ]
                }
            ).encode("utf-8"),
        ),
        ("GET", "/study-sets/SS-ANA/documents"): (
            "application/json",
            json.dumps(
                {
                    "documents": [
                        {"bookmd5": "md5zorich1", "title": "卓里奇 Vol.1", "sourceState": "normal"}
                    ]
                }
            ).encode("utf-8"),
        ),
        ("GET", "/study-sets/SS-ANA/note-palette"): (
            "application/json",
            json.dumps(
                {
                    "colors": [
                        {"colorIndex": 7, "colorNumber": 8, "baseColor": {"hex": "#FF0000"}},
                        {"colorIndex": 8, "colorNumber": 9, "baseColor": {"hex": "#FF8000"}},
                    ]
                }
            ).encode("utf-8"),
        ),
        ("GET", "/study-sets/SS-ANA/tree?fields=metadata,hashtags,texts&textLimit=160&limit=5000"): (
            "application/json",
            json.dumps(
                {
                    "nodes": [
                        {"noteid": "NOTE-RED-1", "metadata": {"colorIndex": 7}, "hashtags": []},
                        {"noteid": "NOTE-ORG-1", "metadata": {"colorIndex": 8}, "hashtags": ["#gap"]},
                    ]
                }
            ).encode("utf-8"),
        ),
        ("POST", "/notes/batch-get"): (
            "application/json",
            json.dumps(
                {
                    "items": [
                        {
                            "noteid": "NOTE-RED-1",
                            "title": "积分中值定理手写证明",
                            "metadata": {"colorIndex": 7},
                            "sourceAnchor": {"page": 315},
                            "texts": [],
                            "parts": [
                                {"kind": "blank", "contentId": "root-blank"},
                                {
                                    "kind": "blank_image",
                                    "contentId": "root-blank-image",
                                    "contentPath": "/notes/NOTE-RED-1/content/root-blank-image",
                                    "mimeType": "image/png",
                                },
                            ],
                        }
                    ]
                }
            ).encode("utf-8"),
        ),
        ("GET", "/notes/NOTE-RED-1/content/root-blank-image"): ("image/png", FAKE_PNG),
    }

    client = mn_bridge.MNClient(
        base_url="http://127.0.0.1:42340/bridge/v1",
        token="test-secret-token",
        transport=_make_fake_transport(routes),
    )

    info = client.inspect_study_set("分析", sample_limit=2)
    assert info["topicid"] == "SS-ANA"
    assert info["tree_node_count"] == 2
    assert info["colors"][0]["count"] == 1

    learn_dir = tmp_path / "learn"
    pulled = client.pull_to_staging(note_id="NOTE-RED-1", learn_dir=learn_dir)
    sdir = Path(pulled["staging_dir"])
    assert (sdir / "capture.png").read_bytes() == FAKE_PNG
    assert (sdir / "mn-source.json").is_file()
    mn_meta = json.loads((sdir / "mn-source.json").read_text(encoding="utf-8"))
    assert mn_meta["page"] == 315
    assert mn_meta["deep_link"] == "marginnote4app://note/NOTE-RED-1"

    _, enter_prompt = dual_track._build_heavy_enter_prompt("积分中值定理手写证明", sdir, mode="understand")
    assert "capture.png" in enter_prompt
    assert "mn-source.json" in enter_prompt


def test_parse_since_and_recent_incremental_scan_with_doc_ink(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    now = datetime(2026, 12, 8, 8, 0, 0, tzinfo=timezone.utc)
    assert mn_bridge.parse_since_cutoff("7d", now=now).day == 1
    assert mn_bridge.parse_since_cutoff("24h", now=now).day == 7
    assert mn_bridge.parse_since_cutoff("2026-12-05", now=now).day == 5

    # Simulate 1 recent set (`分析`) and 1 ancient 2024 set (`旧课`)
    state = {"has_new_card": False, "has_new_ink": False}

    def _dynamic_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        _timeout: float,
    ) -> tuple[int, str, bytes]:
        path = url.split("/bridge/v1", 1)[1]
        if path == "/library/study-sets":
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "studySets": [
                            {
                                "topicid": "SS-ANA",
                                "title": "分析",
                                "noteCount": 2,
                                "lastModifiedAt": "2026-12-08T07:00:00Z",
                            },
                            {
                                "topicid": "SS-OLD",
                                "title": "旧课",
                                "noteCount": 100,
                                "lastModifiedAt": "2024-11-01T00:00:00Z",
                            },
                        ]
                    }
                ).encode("utf-8"),
            )
        if path.startswith("/study-sets/SS-ANA/tree"):
            nodes = [{"noteid": "OLD-1", "metadata": {"colorIndex": 8}}]
            if state["has_new_card"]:
                nodes.append({"noteid": "NEW-RED-1", "metadata": {"colorIndex": 7}})
            return 200, "application/json", json.dumps({"nodes": nodes}).encode("utf-8")
        if path.startswith("/study-sets/SS-OLD/tree"):
            return (
                200,
                "application/json",
                json.dumps({"nodes": [{"noteid": "ANCIENT-1"}]}).encode("utf-8"),
            )
        if path == "/notes/batch-get":
            req_ids = json.loads((body or b"{}").decode("utf-8")).get("noteIds") or []
            items = [
                {
                    "noteid": nid,
                    "title": "新标红卡" if nid == "NEW-RED-1" else "旧卡",
                    "metadata": {"colorIndex": 7 if nid == "NEW-RED-1" else 8},
                    "sourceAnchor": {"page": 42},
                    "parts": [{"kind": "blank_image", "text": "手写推导"}],
                }
                for nid in req_ids
            ]
            return 200, "application/json", json.dumps({"items": items}).encode("utf-8")
        if path == "/context":
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "documents": [
                            {"bookmd5": "a" * 32, "title": "卓里奇 Vol.1", "focused": True, "page": 38}
                        ]
                    }
                ).encode("utf-8"),
            )
        if path == f"/documents/{'a' * 32}/excerpts?pagination=1&fields=metadata&limit=500":
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "items": [
                            {"page": 38, "metadata": {"colorIndex": -1}},
                        ]
                    }
                ).encode("utf-8"),
            )
        if path == f"/documents/{'a' * 32}/pages/38/parts":
            hw = ["page-ink-0"] if state["has_new_ink"] else []
            return (
                200,
                "application/json",
                json.dumps({"documentHandwritingContentIds": hw, "blanks": []}).encode("utf-8"),
            )
        raise AssertionError(f"Unexpected path: {method} {path}")

    wm = tmp_path / "mn-watermark.json"
    client = mn_bridge.MNClient(
        base_url="http://127.0.0.1:42340/bridge/v1",
        token="test-secret-token",
        transport=_dynamic_transport,
    )

    # 1. Freeze historical baseline
    base_res = client.init_baseline(watermark_path=wm)
    assert base_res["seen_note_count"] == 2

    # 2. Immediately scanning shows 0 new cards and 0 new handwriting
    r0 = client.scan_recent(since="7d", watermark_path=wm, now=now)
    assert [s["title"] for s in r0["active_study_sets"]] == ["分析"]
    assert r0["new_cards_total"] == 0
    assert r0["doc_ink"][0]["handwriting_pages"] == []

    # 3. User writes 1 new red card + 1 PDF margin handwriting on p.38
    state["has_new_card"] = True
    state["has_new_ink"] = True
    r1 = client.scan_recent(since="7d", watermark_path=wm, mark_seen=True, now=now)
    assert r1["new_cards_total"] == 1
    assert r1["new_cards"][0]["noteid"] == "NEW-RED-1"
    assert len(r1["doc_ink"][0]["handwriting_pages"]) == 1
    assert r1["doc_ink"][0]["handwriting_pages"][0]["page"] == 38

    # 4. After mark_seen=True, next scan is clean again!
    r2 = client.scan_recent(since="7d", watermark_path=wm, now=now)
    assert r2["new_cards_total"] == 0
    assert r2["doc_ink"][0]["handwriting_pages"] == []


def test_h1_passive_marginnote_wakeup_and_ui_pill(tmp_path: Path) -> None:
    import http.server
    import threading
    import prompts
    import staging
    import ui

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            assert self.headers.get("Authorization") == "Bearer local-tok"
            body = json.dumps(
                {
                    "notes": [
                        {
                            "noteid": "D6D9B227-EE78",
                            "topicTitle": "代数",
                            "title": "",
                            "snippet": "<b>对偶空间</b> V* 的基底由线性泛函构成",
                        }
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}/bridge/v1"
        hits = staging._search_marginnote_notes("对偶空间", mn_base=base, mn_token="local-tok")
        assert len(hits) == 1
        assert hits[0]["topic_title"] == "代数"
        assert "<b>" not in hits[0]["snippet"]
        assert hits[0]["deep_link"] == "marginnote4app://note/D6D9B227-EE78"

        p = prompts.build_light_initial_prompt(
            "对偶空间",
            {"app": "Chrome", "title": "线性代数"},
            {"is_repeat": False},
            {"book_hits": [], "learn_repos": [], "session_hits": [], "mn_hits": hits},
            "profile",
        )
        assert "【MarginNote 旧笔记命中】" in p
        assert "《代数》" in p

        header = ui.render_header(
            "对偶空间",
            {"is_repeat": False},
            {"book_hits": [], "learn_repos": [], "mn_hits": hits},
        )
        assert "MN·代数" in header
    finally:
        srv.shutdown()
        srv.server_close()

    # Fail-silent when Bridge is unreachable
    assert (
        staging._search_marginnote_notes(
            "对偶空间", mn_base="http://127.0.0.1:1/bridge/v1", mn_token="x", timeout=0.05
        )
        == []
    )
