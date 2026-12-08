#!/usr/bin/env python3
"""Read-only MarginNote Agent Bridge client for Learning Workbench.

Follows `mn-bridge/SKILL.md` rules strictly:
- Uses existing `~/.config/mn-bridge/base` and `~/.config/mn-bridge/token` (never rotates/prints tokens).
- Never sends `Origin` header and never follows redirects with credentials.
- Verifies unauthenticated `/status` first, then authenticated `/status` (`authorized: true`).
- Pulls study set summaries, color/tag distributions, PDF page Pencil ink, inserted blank sheets,
  and formula excerpt PNGs into `~/learn/_staging/<slug>/` for Light/Heavy Track digestion.
"""

from __future__ import annotations

import collections
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import staging

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "mn-bridge"
DEFAULT_BASE_URL = "http://127.0.0.1:42340/bridge/v1"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Bearer tokens are never forwarded elsewhere."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(
            req.full_url, code, f"Refused redirect to {newurl}", headers, fp
        )


_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def load_bridge_config(config_dir: Path | None = None) -> tuple[str, str]:
    """Load `(base_url, token)` from `~/.config/mn-bridge/` or env vars."""
    cdir = (config_dir or DEFAULT_CONFIG_DIR).expanduser()
    env_base = os.environ.get("MN_BRIDGE_BASE", "").strip()
    if env_base:
        base = env_base.rstrip("/")
    elif (cdir / "base").is_file():
        base = (cdir / "base").read_text(encoding="utf-8").strip().rstrip("/")
    else:
        base = DEFAULT_BASE_URL

    token = os.environ.get("MN_BRIDGE_TOKEN", "").strip()
    if not token and (cdir / "token").is_file():
        token = (cdir / "token").read_text(encoding="utf-8").strip()
    return base, token


def _default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.status, str(resp.headers.get("Content-Type", "")), resp.read()


class MNClient:
    """Thin read-only client for MarginNote Agent Bridge HTTP API."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        config_dir: Path | None = None,
        timeout: float = 15.0,
        transport: Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, str, bytes]]
        | None = None,
    ) -> None:
        cfg_base, cfg_token = load_bridge_config(config_dir)
        self.base_url = (base_url or cfg_base).rstrip("/")
        self._token = cfg_token if token is None else token
        self.timeout = timeout
        self._transport = transport or _default_transport

    def __repr__(self) -> str:
        return f"MNClient(base_url={self.base_url!r}, has_token={bool(self._token)})"

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, str, bytes]:
        if not path.startswith("/"):
            path = "/" + path
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {}
        if auth:
            if not self._token:
                raise RuntimeError("MarginNote Bridge token not found in ~/.config/mn-bridge/token")
            headers["Authorization"] = f"Bearer {self._token}"
        body: bytes | None = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        return self._transport(method, url, headers, body, self.timeout)

    def get_json(self, path: str, *, auth: bool = True) -> dict[str, Any]:
        _status, _ctype, raw = self._request_raw("GET", path, auth=auth)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Expected JSON object from {path}")
        return data

    def post_json(self, path: str, body: dict[str, Any], *, auth: bool = True) -> dict[str, Any]:
        _status, _ctype, raw = self._request_raw("POST", path, auth=auth, json_body=body)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Expected JSON object from {path}")
        return data

    def get_bytes(self, path: str) -> tuple[str, bytes]:
        _status, ctype, raw = self._request_raw("GET", path, auth=True)
        return ctype, raw

    # ── Connection & Discovery ────────────────────────────────────────────────

    def check_connection(self) -> dict[str, Any]:
        """Verify unauthenticated then authenticated `/status` per mn-bridge SKILL."""
        unauth = self.get_json("/status", auth=False)
        if not unauth.get("bridgeApiVersion") or not unauth.get("instanceNonce"):
            raise RuntimeError("Target endpoint is not a valid MarginNote Bridge instance")
        auth_st = self.get_json("/status", auth=True)
        if auth_st.get("instanceNonce") != unauth.get("instanceNonce"):
            raise RuntimeError("Bridge instanceNonce changed between status checks")
        return {
            "ok": bool(auth_st.get("authorized")),
            "authorized": bool(auth_st.get("authorized")),
            "base_url": self.base_url,
            "app": auth_st.get("app"),
            "app_version": auth_st.get("appVersion"),
            "bridge_api_version": auth_st.get("bridgeApiVersion"),
            "guide_version": auth_st.get("guideVersion"),
            "route_count": auth_st.get("routeCount"),
            "instance_nonce": auth_st.get("instanceNonce"),
        }

    def get_context(self) -> dict[str, Any]:
        return self.get_json("/context")

    def list_study_sets(self, query: str = "") -> list[dict[str, Any]]:
        path = "/library/study-sets"
        if query.strip():
            path += f"?query={urllib.parse.quote(query.strip())}"
        res = self.get_json(path)
        items = res.get("studySets") or res.get("items") or []
        return [it for it in items if isinstance(it, dict)]

    def resolve_study_set(self, name_or_id: str) -> dict[str, Any]:
        """Resolve a study set by exact topicid, exact title, or unique substring match."""
        key = name_or_id.strip()
        all_sets = self.list_study_sets()
        for s in all_sets:
            if s.get("topicid") == key or s.get("id") == key:
                return s
        exact = [s for s in all_sets if str(s.get("title") or "").strip() == key]
        if len(exact) == 1:
            return exact[0]
        partial = [s for s in all_sets if key.casefold() in str(s.get("title") or "").casefold()]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            names = ", ".join(str(s.get("title")) for s in partial[:6])
            raise ValueError(f"Multiple study sets matched {key!r}: {names}")
        raise ValueError(f"Study set not found: {key!r}")

    def search_documents(self, query: str) -> list[dict[str, Any]]:
        res = self.get_json(f"/search?q={urllib.parse.quote(query.strip())}&scope=documents")
        docs = res.get("documents") or res.get("items") or res.get("results") or []
        return [d for d in docs if isinstance(d, dict)]

    def resolve_document(self, query_or_md5: str) -> dict[str, Any]:
        key = query_or_md5.strip()
        if re.fullmatch(r"[0-9a-fA-F]{32,64}", key):
            return {"bookmd5": key, "title": key}
        docs = self.search_documents(key)
        if not docs:
            raise ValueError(f"Document not found for query: {key!r}")
        # Prefer primary book PDFs over auto-generated BLANK helper docs
        non_blank = [d for d in docs if "-BLANK-" not in str(d.get("title") or "")]
        return non_blank[0] if non_blank else docs[0]

    def get_note_palette(self, topicid: str) -> dict[int, dict[str, Any]]:
        res = self.get_json(f"/study-sets/{topicid}/note-palette")
        items = res.get("colors") or res.get("palette") or res.get("items") or []
        palette: dict[int, dict[str, Any]] = {}
        for c in items:
            if not isinstance(c, dict) or c.get("colorIndex") is None:
                continue
            ci = int(c["colorIndex"])
            base_c = c.get("baseColor")
            hex_val = base_c.get("hex") if isinstance(base_c, dict) else str(base_c or "")
            palette[ci] = {
                "color_index": ci,
                "color_number": c.get("colorNumber"),
                "hex": hex_val,
            }
        return palette

    def batch_get_notes(self, note_ids: list[str], *, ink: bool = False) -> list[dict[str, Any]]:
        if not note_ids:
            return []
        chunk_size = 50 if ink else 200
        out: list[dict[str, Any]] = []
        for i in range(0, len(note_ids), chunk_size):
            body: dict[str, Any] = {"noteIds": note_ids[i : i + chunk_size]}
            if ink:
                body["ink"] = True
            res = self.post_json("/notes/batch-get", body)
            items = res.get("items") or res.get("notes") or res.get("results") or []
            out.extend(it for it in items if isinstance(it, dict))
        return out

    # ── Study Set & Page Inspection ───────────────────────────────────────────

    def inspect_study_set(
        self,
        name_or_id: str,
        *,
        color_index: int | None = None,
        sample_limit: int = 8,
    ) -> dict[str, Any]:
        ss = self.resolve_study_set(name_or_id)
        topicid = str(ss.get("topicid") or ss.get("id"))
        docs_res = self.get_json(f"/study-sets/{topicid}/documents")
        docs = [d for d in (docs_res.get("documents") or docs_res.get("items") or []) if isinstance(d, dict)]
        palette = self.get_note_palette(topicid)

        query_params = ["fields=metadata,hashtags,texts", "textLimit=160", "limit=5000"]
        if color_index is not None:
            query_params.append(f"colorIndex={color_index}")
        tree = self.get_json(f"/study-sets/{topicid}/tree?{'&'.join(query_params)}")
        nodes = [n for n in (tree.get("nodes") or []) if isinstance(n, dict)]

        color_counts: collections.Counter[int | None] = collections.Counter()
        tag_counts: collections.Counter[str] = collections.Counter()
        for n in nodes:
            ci = (n.get("metadata") or {}).get("colorIndex")
            color_counts[ci] += 1
            for t in n.get("hashtags") or []:
                tag_counts[str(t)] += 1

        sample_ids = [str(n["noteid"]) for n in nodes[:sample_limit] if n.get("noteid")]
        sample_details = self.batch_get_notes(sample_ids, ink=False)
        samples: list[dict[str, Any]] = []
        for nd in sample_details:
            parts = nd.get("parts") or []
            part_kinds = dict(collections.Counter(str(p.get("kind") or "unknown") for p in parts))
            preview = ""
            for p in parts:
                cand = str(p.get("ocrText") or p.get("text") or "").strip()
                if cand:
                    preview = re.sub(r"\s+", " ", cand)[:120]
                    break
            samples.append(
                {
                    "noteid": nd.get("noteid"),
                    "title": nd.get("title") or "",
                    "page": (nd.get("sourceAnchor") or {}).get("page"),
                    "color_index": (nd.get("metadata") or {}).get("colorIndex"),
                    "part_kinds": part_kinds,
                    "preview": preview,
                }
            )

        color_summary = []
        for ci, cnt in color_counts.most_common():
            pinfo = palette.get(ci, {}) if ci is not None else {}
            color_summary.append(
                {
                    "color_index": ci,
                    "color_number": pinfo.get("color_number"),
                    "hex": pinfo.get("hex", ""),
                    "count": cnt,
                }
            )

        return {
            "topicid": topicid,
            "title": ss.get("title"),
            "note_count": ss.get("noteCount"),
            "tree_node_count": len(nodes),
            "document_count": len(docs),
            "documents": [
                {"bookmd5": d.get("bookmd5"), "title": d.get("title"), "state": d.get("sourceState")}
                for d in docs[:15]
            ],
            "colors": color_summary,
            "top_hashtags": tag_counts.most_common(12),
            "samples": samples,
        }

    def inspect_page(
        self,
        book_query_or_md5: str,
        page: int,
        *,
        save_images_dir: Path | None = None,
    ) -> dict[str, Any]:
        doc = self.resolve_document(book_query_or_md5)
        md5 = str(doc["bookmd5"])
        parts_res = self.get_json(f"/documents/{md5}/pages/{page}/parts")
        ex_res = self.get_json(f"/documents/{md5}/excerpts?pagination=1&fields=metadata,texts&limit=500")
        page_excerpts = [
            it
            for it in (ex_res.get("items") or [])
            if isinstance(it, dict) and it.get("page") == page
        ]

        saved_images: list[str] = []
        if save_images_dir is not None:
            save_images_dir.mkdir(parents=True, exist_ok=True)
            for idx, p in enumerate(parts_res.get("parts") or []):
                cpath = p.get("contentPath")
                if not cpath or not str(p.get("mimeType") or "").startswith("image/"):
                    continue
                kind = str(p.get("kind") or "img")
                cid = str(p.get("contentId") or f"p{idx}")
                _ctype, raw = self.get_bytes(str(cpath))
                out = save_images_dir / f"p{page}_{kind}_{cid}.png"
                out.write_bytes(raw)
                saved_images.append(str(out))

        return {
            "bookmd5": md5,
            "title": doc.get("title"),
            "page": page,
            "has_page_handwriting": bool(parts_res.get("documentHandwritingContentIds")),
            "handwriting_ids": parts_res.get("documentHandwritingContentIds") or [],
            "blank_count": len(parts_res.get("blanks") or []),
            "part_count": len(parts_res.get("parts") or []),
            "parts": [
                {
                    "kind": p.get("kind"),
                    "content_id": p.get("contentId"),
                    "content_path": p.get("contentPath"),
                    "mime_type": p.get("mimeType"),
                }
                for p in (parts_res.get("parts") or [])
            ],
            "excerpt_count": len(page_excerpts),
            "excerpts": [
                {
                    "noteid": it.get("noteid"),
                    "card_note_id": it.get("cardNoteId"),
                    "topic_title": it.get("topicTitle"),
                    "color_index": (it.get("metadata") or {}).get("colorIndex"),
                    "preview": re.sub(r"\s+", " ", str(it.get("text") or ""))[:120],
                }
                for it in page_excerpts[:20]
            ],
            "saved_images": saved_images,
        }

    # ── Pull Card or Current Context into ~/learn/_staging/ ──────────────────

    def _download_note_images(
        self,
        note: dict[str, Any],
        dest_dir: Path,
        *,
        max_images: int = 4,
    ) -> list[Path]:
        """Download visual parts of a MarginNote card into `dest_dir` (primary -> `capture.png`)."""
        parts = [p for p in (note.get("parts") or []) if isinstance(p, dict)]
        # Prefer rendered composite images (`blank_image`, `excerpt_image`, `image`) over raw `ink`
        # stroke overlays unless no composite exists.
        preferred = [
            p
            for p in parts
            if p.get("kind") in {"blank_image", "excerpt_image", "image"}
            and p.get("contentPath")
            and str(p.get("mimeType") or "").startswith("image/")
        ]
        if not preferred:
            preferred = [
                p
                for p in parts
                if p.get("kind") == "ink"
                and p.get("contentPath")
                and str(p.get("mimeType") or "").startswith("image/")
            ]

        saved: list[Path] = []
        for idx, p in enumerate(preferred[:max_images]):
            _ctype, raw = self.get_bytes(str(p["contentPath"]))
            out = dest_dir / ("capture.png" if idx == 0 else f"mn-part-{idx}.png")
            out.write_bytes(raw)
            saved.append(out)
        return saved

    def pull_to_staging(
        self,
        *,
        note_id: str | None = None,
        book_query_or_md5: str | None = None,
        page: int | None = None,
        learn_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Pull a MarginNote card or book page (with Pencil ink/excerpt PNGs) into `_staging/`."""
        ctx = self.get_context() if (not note_id and not book_query_or_md5) else {}
        selected_note_id = note_id
        if not selected_note_id and not book_query_or_md5:
            sel = ctx.get("selectedNotes") or []
            if sel and isinstance(sel[0], dict) and sel[0].get("noteid"):
                selected_note_id = str(sel[0]["noteid"])

        if selected_note_id:
            items = self.batch_get_notes([selected_note_id], ink=True)
            if not items:
                raise ValueError(f"MarginNote card not found: {selected_note_id}")
            note = items[0]
            sa = note.get("sourceAnchor") or {}
            page_no = sa.get("page")
            title = str(note.get("title") or "").strip()
            snippet = ""
            for p in note.get("parts") or []:
                cand = str(p.get("ocrText") or p.get("text") or "").strip()
                if cand:
                    snippet = re.sub(r"\s+", " ", cand)[:48]
                    break
            short_id = selected_note_id[:8]
            label = title or (f"MN p.{page_no} {snippet}" if page_no and snippet else f"MN卡片 {short_id}")
            cap = staging.record_capture(
                label[:60],
                app="MarginNote",
                title=f"p.{page_no}" if page_no else short_id,
                url=f"marginnote4app://note/{selected_note_id}",
                learn_dir=learn_dir,
            )
            sdir = Path(cap["staging_dir"])
            saved_imgs = self._download_note_images(note, sdir)
            mn_meta = {
                "kind": "note",
                "noteid": selected_note_id,
                "deep_link": f"marginnote4app://note/{selected_note_id}",
                "title": title,
                "page": page_no,
                "color_index": (note.get("metadata") or {}).get("colorIndex"),
                "hashtags": note.get("hashtags") or [],
                "texts": note.get("texts") or [],
                "part_kinds": [p.get("kind") for p in (note.get("parts") or [])],
                "saved_images": [str(p) for p in saved_imgs],
                "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            (sdir / "mn-source.json").write_text(
                json.dumps(mn_meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return {
                "slug": cap["slug"],
                "term": cap["term"],
                "staging_dir": str(sdir),
                "mn_source": mn_meta,
                "primary_image": str(saved_imgs[0]) if saved_imgs else None,
            }

        # Page pull mode (explicit book+page, or currently focused document+page in MarginNote)
        target_md5: str
        target_title: str
        target_page: int
        if book_query_or_md5 and page is not None:
            doc = self.resolve_document(book_query_or_md5)
            target_md5 = str(doc["bookmd5"])
            target_title = str(doc.get("title") or target_md5[:10])
            target_page = int(page)
        else:
            docs = ctx.get("documents") or []
            focused = next((d for d in docs if isinstance(d, dict) and d.get("focused")), None)
            if not focused or not focused.get("bookmd5") or not focused.get("page"):
                raise ValueError(
                    "No MarginNote card selected and no focused document page found; "
                    "pass `--note <id>` or `--book <query> --page <N>`."
                )
            target_md5 = str(focused.get("pageBookmd5") or focused["bookmd5"])
            target_title = str(focused.get("title") or target_md5[:10])
            target_page = int(focused["page"])

        short_book = re.sub(r"\s+", " ", target_title).strip()[:32]
        cap = staging.record_capture(
            f"MN {short_book} p.{target_page}",
            app="MarginNote",
            title=f"{target_title} (p.{target_page})",
            learn_dir=learn_dir,
        )
        sdir = Path(cap["staging_dir"])
        page_info = self.inspect_page(target_md5, target_page, save_images_dir=sdir)
        saved_paths = [Path(p) for p in page_info["saved_images"]]
        primary_img: Path | None = None
        if saved_paths:
            # Prefer blank_image over raw ink stroke overlay for capture.png
            best = next((p for p in saved_paths if "_blank_image_" in p.name), saved_paths[0])
            primary_img = sdir / "capture.png"
            primary_img.write_bytes(best.read_bytes())

        mn_meta = {
            "kind": "page",
            "bookmd5": target_md5,
            "book_title": target_title,
            "page": target_page,
            "has_page_handwriting": page_info["has_page_handwriting"],
            "blank_count": page_info["blank_count"],
            "excerpt_count": page_info["excerpt_count"],
            "excerpts": page_info["excerpts"],
            "saved_images": page_info["saved_images"],
            "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        (sdir / "mn-source.json").write_text(
            json.dumps(mn_meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return {
            "slug": cap["slug"],
            "term": cap["term"],
            "staging_dir": str(sdir),
            "mn_source": mn_meta,
            "primary_image": str(primary_img) if primary_img else None,
        }
