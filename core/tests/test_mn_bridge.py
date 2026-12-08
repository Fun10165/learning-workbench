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
