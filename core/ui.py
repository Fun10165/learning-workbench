"""Truecolor Catppuccin Mocha + Nerd Font + Kitty OSC 66/OSC 8 terminal UI renderer."""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

# Catppuccin Mocha RGB palette
BASE = (30, 30, 46)
MANTLE = (24, 24, 37)
SURFACE0 = (49, 50, 68)
SURFACE1 = (69, 71, 90)
OVERLAY0 = (108, 112, 134)
SUBTEXT0 = (166, 173, 200)
TEXT = (205, 214, 244)
LAVENDER = (180, 190, 254)
BLUE = (137, 180, 250)
SAPPHIRE = (116, 199, 236)
SKY = (137, 220, 235)
MAUVE = (203, 166, 247)
PEACH = (250, 179, 135)
YELLOW = (249, 226, 175)
GREEN = (166, 227, 161)
RED = (243, 139, 168)

# Universal Nerd Font v2/v3 glyphs (verified in CaskaydiaCove Nerd Font Mono)
PL_LEFT = "\ue0b6"   # 
PL_RIGHT = "\ue0b4"  # 
ICON_BOLT = "\uf0e7"     # 
ICON_BULB = "\uf0eb"     # 
ICON_TARGET = "\uf140"   # 
ICON_MAP = "\uf279"      # 
ICON_BOOK = "\uf02d"     # 
ICON_GIT = "\ue725"      # 
ICON_FIRE = "\uf06d"     # 
ICON_CHECK = "\uf058"    # 
ICON_CLOCK = "\uf017"    # 
ICON_COG = "\uf013"      # 
ICON_ERR = "\uf06a"      # 
ICON_IMAGE = "\uf03e"    # 
ACCENT_BAR = "▎"
PROMPT_GLYPH = "❯"

_ANSI_RE = re.compile(r"\033(?:\[[0-9;]*m|\][^\a]*\a)")
_FORK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:\[([1-3])\]|([1-3])[.、)])\s*(.+?)`?\s*$"
)
_FORK_STREAM_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:\[([1-3])\]|([1-3])[.、)])\s*(.*?)`?\s*$"
)
_SUBFORK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:\[([abAB])\]|([abAB])[.、)])\s*(.+?)`?\s*$"
)
_SUBFORK_STREAM_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:\[([abAB])\]|([abAB])[.、)])\s*(.*?)`?\s*$"
)
_LABEL_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*{0,2}(本质|动机|坐标)\*{0,2}\s*[：:]\*{0,2}\s*(.+?)\s*$"
)
_LABEL_STREAM_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*{0,2}(本质|动机|坐标)\*{0,2}\s*[：:]\*{0,2}\s*(.*?)\s*$"
)
_INLINE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
STREAM_CARET = "▍"


def is_tty() -> bool:
    return sys.stdout.isatty()


def is_kitty() -> bool:
    return is_tty() and (
        bool(os.environ.get("KITTY_WINDOW_ID"))
        or "kitty" in os.environ.get("TERM", "").lower()
    )


def fg(rgb: tuple[int, int, int], text: str, *, bold: bool = False) -> str:
    if not is_tty():
        return text
    r, g, b = rgb
    prefix = f"\033[1;38;2;{r};{g};{b}m" if bold else f"\033[38;2;{r};{g};{b}m"
    return f"{prefix}{text}\033[0m"


def fg_bg(
    fg_rgb: tuple[int, int, int],
    bg_rgb: tuple[int, int, int],
    text: str,
    *,
    bold: bool = False,
) -> str:
    if not is_tty():
        return text
    fr, fg_, fb = fg_rgb
    br, bg_, bb = bg_rgb
    bcode = "1;" if bold else ""
    return f"\033[{bcode}38;2;{fr};{fg_};{fb};48;2;{br};{bg_};{bb}m{text}\033[0m"


def pill(
    text: str,
    *,
    fg_rgb: tuple[int, int, int],
    bg_rgb: tuple[int, int, int] = SURFACE0,
    bold: bool = False,
) -> str:
    """Render a Nerd Font Powerline rounded pill badge."""
    if not is_tty():
        return f"[{text}]"
    left = fg(bg_rgb, PL_LEFT)
    mid = fg_bg(fg_rgb, bg_rgb, f" {text} ", bold=bold)
    right = fg(bg_rgb, PL_RIGHT)
    return f"{left}{mid}{right}"


def osc8_link(url: str, label: str) -> str:
    """Clickable terminal hyperlink (supported in Kitty & Ghostty)."""
    if not is_tty() or not url:
        return label
    return f"\033]8;;{url}\a{label}\033]8;;\a"


def osc66_title(text: str, rgb: tuple[int, int, int] = LAVENDER) -> str:
    """Render 2x crisp vector title via Kitty Text Sizing Protocol (OSC 66)."""
    if is_kitty() and display_width(text) <= 26:
        r, g, b = rgb
        return f"\033[1;38;2;{r};{g};{b}m\033]66;s=2;{text}\a\033[0m\n"
    return fg(rgb, text, bold=True)


def set_window_title(title: str) -> None:
    """Update terminal window title via OSC 2."""
    if is_tty():
        safe = title.replace("\a", "").replace("\033", "")
        sys.stdout.write(f"\033]2;{safe}\a")
        sys.stdout.flush()


def render_ask_prompt(
    *, app: str = "", title: str = "", clear_screen: bool = False
) -> str:
    """Render a minimal floating input card when launched directly without a selection."""
    parts: list[str] = []
    if clear_screen and is_tty():
        parts.append("\033[2J\033[H")
    badges = [pill(f"{ICON_BOLT} 随手问", fg_rgb=SAPPHIRE, bg_rgb=SURFACE0, bold=True)]
    if app:
        ctx_label = app
        if title:
            short_t = title if len(title) <= 20 else title[:19] + "…"
            ctx_label = f"{app} · {short_t}"
        badges.append(pill(ctx_label, fg_rgb=SUBTEXT0, bg_rgb=SURFACE0))
    parts.append(" ".join(badges))
    parts.append("")
    parts.append(osc66_title("想问什么概念或问题？", LAVENDER))
    parts.append(fg(SURFACE1, "┄" * target_width()))
    parts.append(fg(SUBTEXT0, "直接输入词条或问题，回车同时启动轻重双线（输入 q 或 Ctrl+C 取消）"))
    parts.append("")
    return "\n".join(parts)


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    return sum(char_width(c) for c in strip_ansi(text))


def visual_rows(line: str, cols: int) -> int:
    """Number of terminal rows occupied by one logical line (without trailing newline)."""
    if cols <= 0:
        return 1
    w = display_width(line)
    if w == 0:
        return 1
    return (w + cols - 1) // cols


def target_width() -> int:
    cols = shutil.get_terminal_size((66, 28)).columns
    # Sweet spot for Chinese typography: ~56 cols (~28 Chinese chars per line)
    return max(40, min(cols - 4, 58))


_NO_LINE_START_PUNCT = set("，。、；：！？）》】」』”’.,;:!?)]}")


def wrap_cjk(
    text: str,
    *,
    max_width: int = 56,
    first_indent: str = "",
    subsequent_indent: str = "",
) -> str:
    """Wrap mixed Chinese/English text accurately by East-Asian display width."""
    clean = _INLINE_BOLD_RE.sub(r"\1", text.strip())
    lines: list[str] = []
    current = first_indent
    cur_w = display_width(first_indent)
    cont_w = display_width(subsequent_indent)

    i = 0
    n = len(clean)
    while i < n:
        ch = clean[i]
        if ch == "\n":
            lines.append(current.rstrip())
            current = subsequent_indent
            cur_w = cont_w
            i += 1
            continue
        if ch.isascii() and not ch.isspace() and ch not in _NO_LINE_START_PUNCT:
            j = i
            while j < n and clean[j].isascii() and not clean[j].isspace():
                j += 1
            token = clean[i:j]
            tok_w = len(token)
            if cur_w > cont_w and cur_w + tok_w > max_width:
                lines.append(current.rstrip())
                current = subsequent_indent + token
                cur_w = cont_w + tok_w
            else:
                current += token
                cur_w += tok_w
            i = j
            continue

        cw = char_width(ch)
        if ch == " " and cur_w == cont_w:
            i += 1
            continue
        if cur_w + cw > max_width and cur_w > cont_w and ch not in _NO_LINE_START_PUNCT:
            lines.append(current.rstrip())
            current = subsequent_indent + ("" if ch == " " else ch)
            cur_w = cont_w + (0 if ch == " " else cw)
        else:
            current += ch
            cur_w += cw
        i += 1

    if current.strip():
        lines.append(current.rstrip())
    return "\n".join(lines)


def style_inline(text: str, base_rgb: tuple[int, int, int] = TEXT) -> str:
    if not is_tty():
        text = _INLINE_BOLD_RE.sub(r"\1", text)
        text = _INLINE_CODE_RE.sub(r"\1", text)
        return text
    r, g, b = base_rgb
    base_code = f"\033[0;38;2;{r};{g};{b}m"

    def repl_bold(m: re.Match[str]) -> str:
        return fg(LAVENDER, m.group(1), bold=True) + base_code

    def repl_code(m: re.Match[str]) -> str:
        return fg_bg(SKY, SURFACE0, f" {m.group(1)} ") + base_code

    styled = _INLINE_BOLD_RE.sub(repl_bold, text)
    styled = _INLINE_CODE_RE.sub(repl_code, styled)
    return f"{base_code}{styled}\033[0m"


def render_header(
    term: str,
    capture_info: dict[str, Any],
    sources: dict[str, Any],
    *,
    clear_screen: bool = False,
    has_image: bool = False,
) -> str:
    parts: list[str] = []
    if clear_screen and is_tty():
        parts.append("\033[2J\033[H")

    # Top compact pill row
    badges = [pill(f"{ICON_BOLT} 轻线", fg_rgb=SAPPHIRE, bg_rgb=SURFACE0, bold=True)]
    if has_image:
        badges.append(pill(f"{ICON_IMAGE} 截图", fg_rgb=SKY, bg_rgb=SURFACE0, bold=True))
    if capture_info.get("is_repeat"):
        dossier_mark = " · 资料✓" if capture_info.get("has_dossier") else ""
        badges.append(
            pill(
                f"{ICON_FIRE} 第{capture_info['hit_count']}次{dossier_mark}",
                fg_rgb=PEACH,
                bg_rgb=SURFACE0,
                bold=True,
            )
        )
    books = sources.get("book_hits") or []
    if books:
        top = books[0]
        loc = f"p.{top['page_no']}" if top.get("has_content_list") else f"sec.{top['page_no']}"
        book_pill = pill(f"{ICON_BOOK} {top['book_id']} {loc}", fg_rgb=GREEN, bg_rgb=SURFACE0)
        src_path = top.get("source_path")
        if src_path:
            book_pill = osc8_link(Path(src_path).as_uri(), book_pill)
        badges.append(book_pill)
    repos = sources.get("learn_repos") or []
    if repos:
        repo_pill = pill(f"{ICON_GIT} {repos[0]['repo']}", fg_rgb=MAUVE, bg_rgb=SURFACE0)
        if repos[0].get("path"):
            repo_pill = osc8_link(Path(repos[0]["path"]).as_uri(), repo_pill)
        badges.append(repo_pill)
    mn_hits = sources.get("mn_hits") or []
    if mn_hits:
        top_mn = mn_hits[0]
        mn_pill = pill(f"{ICON_BOOK} MN·{top_mn['topic_title']}", fg_rgb=YELLOW, bg_rgb=SURFACE0)
        if top_mn.get("deep_link"):
            mn_pill = osc8_link(str(top_mn["deep_link"]), mn_pill)
        badges.append(mn_pill)

    parts.append(" ".join(badges))
    parts.append("")
    parts.append(osc66_title(term, LAVENDER))
    parts.append(fg(SURFACE1, "┄" * target_width()))
    return "\n".join(parts)


def _is_pending_stream_prefix(line: str, *, parse_forks: bool) -> bool:
    """True when an unfinished last line is an incomplete label/fork prefix (hold 1 token)."""
    raw = line.strip()
    if not raw or len(raw) > 8:
        return False
    if set(raw) <= {"*", "-", "`", "[", " "}:
        return True
    cleaned = raw.lstrip("-*` ").rstrip("*")
    if not cleaned:
        return True
    for lbl in ("本质", "动机", "坐标"):
        if lbl.startswith(cleaned):
            return True
    if parse_forks:
        if cleaned in {"1", "2", "3", "[1", "[2", "[3", "[1]", "[2]", "[3]"}:
            return True
    else:
        if cleaned.lower() in {"a", "b", "[a", "[b", "[a]", "[b]"}:
            return True
    return False


def _clean_streaming_text(text: str) -> str:
    """Trim unclosed trailing markdown delimiters so raw `*`/`**`/`\\`` never flash."""
    if text.endswith("*") and not text.endswith("**"):
        text = text[:-1]
    if text.count("**") % 2 == 1:
        idx = text.rfind("**")
        text = text[:idx] + text[idx + 2 :]
    if text.count("`") % 2 == 1:
        idx = text.rfind("`")
        text = text[:idx] + text[idx + 1 :]
    return text


def render_light_card(
    response_text: str,
    *,
    parse_forks: bool = True,
    streaming: bool = False,
) -> str:
    """Render Light Track answer with colored accent bars + optional rounded fork box.

    When `streaming=True`, gracefully handles partial prefixes, empty freshly-opened
    headers/fork rows, unclosed inline markdown, and places a subtle live caret `▍`
    at the active end without breaking box borders or CJK wrapping.
    """
    width = target_width()
    label_meta = {
        "本质": (ICON_BULB, SAPPHIRE),
        "动机": (ICON_TARGET, MAUVE),
        "坐标": (ICON_MAP, GREEN),
    }
    fork_colors = {"1": SAPPHIRE, "2": MAUVE, "3": PEACH}

    raw_lines = response_text.split("\n")
    if streaming and raw_lines and _is_pending_stream_prefix(raw_lines[-1], parse_forks=parse_forks):
        raw_lines = raw_lines[:-1]

    label_re = _LABEL_STREAM_RE if streaming else _LABEL_LINE_RE
    fork_re = _FORK_STREAM_RE if streaming else _FORK_LINE_RE
    subfork_re = _SUBFORK_STREAM_RE if streaming else _SUBFORK_LINE_RE

    body_sections: list[str] = []
    fork_items: list[tuple[str, str]] = []
    subfork_items: list[tuple[str, str]] = []
    last_kind: str | None = None

    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        if parse_forks and ("下一步" in line or "纠偏" in line) and line.endswith(("：", ":")):
            continue
        if not parse_forks and ("浅追" in line or "追问" in line) and line.endswith(("：", ":")):
            continue

        lm = label_re.match(line)
        if lm:
            label, content = lm.group(1), lm.group(2)
            if streaming:
                content = _clean_streaming_text(content)
            icon, color = label_meta[label]
            bar = fg(color, ACCENT_BAR)
            head = f"{bar} {fg(color, f'{icon} {label}', bold=True)}"
            if content:
                wrapped_lines = wrap_cjk(content, max_width=width - 4).splitlines()
                styled = "\n".join(
                    f"{bar} {style_inline(ln, TEXT)}" for ln in wrapped_lines
                )
            else:
                styled = f"{bar} "
            body_sections.append(f"{head}\n{styled}")
            last_kind = "body"
            continue

        if parse_forks:
            fm = fork_re.match(line)
            if fm:
                num = fm.group(1) or fm.group(2)
                item_text = fm.group(3).strip()
                if streaming:
                    item_text = _clean_streaming_text(item_text)
                fork_items.append((num, item_text))
                last_kind = "fork"
                continue
        else:
            sm = subfork_re.match(line)
            if sm:
                key = (sm.group(1) or sm.group(2)).lower()
                item_text = sm.group(3).strip()
                if streaming:
                    item_text = _clean_streaming_text(item_text)
                subfork_items.append((key, item_text))
                last_kind = "subfork"
                continue

        body_line = _clean_streaming_text(line) if streaming else line
        if not body_line:
            continue
        wrapped = wrap_cjk(body_line, max_width=width - 2)
        body_sections.append("\n".join(style_inline(ln, TEXT) for ln in wrapped.splitlines()))
        last_kind = "body"

    caret = fg(LAVENDER, STREAM_CARET) if (streaming and is_tty()) else ""

    if caret and last_kind == "body" and body_sections:
        body_sections[-1] = body_sections[-1] + caret

    blocks: list[str] = []
    if body_sections:
        blocks.append("\n\n".join(body_sections))

    if subfork_items:
        sub_colors = {"a": SKY, "b": LAVENDER}
        sub_lines = [fg(SUBTEXT0, "继续浅追（再深建议敲 e 讲清 / t 迭代进重线）")]
        for item_idx, (key, text) in enumerate(subfork_items):
            is_last_sub = item_idx == len(subfork_items) - 1
            c = sub_colors.get(key, LAVENDER)
            badge = fg_bg(BASE, c, f" {key} ", bold=True)
            wrapped = wrap_cjk(text, max_width=max(20, width - 6)).splitlines() if text else [""]
            for idx, wline in enumerate(wrapped):
                prefix = f"  {badge} " if idx == 0 else "      "
                suffix = caret if (caret and last_kind == "subfork" and is_last_sub and idx == len(wrapped) - 1) else ""
                sub_lines.append(prefix + style_inline(wline, TEXT) + suffix)
        blocks.append("\n".join(sub_lines))

    if fork_items:
        inner_w = max(32, width - 4)
        top_title = " 选择探索分支（输 1/2/3 或直接提问） "
        rem = max(2, inner_w + 1 - display_width(top_title))
        box_lines = [
            fg(SURFACE1, "╭─") + fg(SUBTEXT0, top_title) + fg(SURFACE1, "─" * rem + "╮")
        ]
        for item_idx, (num, text) in enumerate(fork_items):
            is_last_fork = item_idx == len(fork_items) - 1
            c = fork_colors.get(num, LAVENDER)
            num_badge = fg_bg(BASE, c, f" {num} ", bold=True)
            # Leave 2 extra cols headroom for CJK trailing punctuation (避头点)
            wrapped = (
                wrap_cjk(
                    text,
                    max_width=max(20, inner_w - 6),
                    first_indent="",
                    subsequent_indent="",
                ).splitlines()
                if text
                else [""]
            )
            for idx, wline in enumerate(wrapped):
                prefix = f"{num_badge} " if idx == 0 else "    "
                content_str = style_inline(wline, TEXT)
                if (
                    caret
                    and last_kind == "fork"
                    and is_last_fork
                    and idx == len(wrapped) - 1
                    and 4 + display_width(content_str) + 1 <= inner_w
                ):
                    content_str += caret
                pad = max(0, inner_w - (4 + display_width(content_str)))
                box_lines.append(
                    fg(SURFACE1, "│ ") + prefix + content_str + (" " * pad) + fg(SURFACE1, " │")
                )
        box_lines.append(fg(SURFACE1, "╰" + "─" * (inner_w + 2) + "╯"))
        blocks.append("\n".join(box_lines))

    return "\n\n".join(blocks)


def render_heavy_pill(state: str, error: str = "") -> str:
    table: dict[str, tuple[str, tuple[int, int, int], tuple[int, int, int]]] = {
        "not_started": (f"{ICON_CLOCK} 重线未启", OVERLAY0, SURFACE0),
        "waiting_steering": (f"{ICON_CLOCK} 重线待纠偏", SUBTEXT0, SURFACE0),
        "h2_synthesizing": (f"{ICON_COG} 重线备料中", PEACH, SURFACE0),
        "h2_resteering": (f"{ICON_COG} 重线同步中", YELLOW, SURFACE0),
        "ready": (f"{ICON_CHECK} 重线就绪", GREEN, (32, 52, 42)),
        "failed": (f"{ICON_ERR} 重线异常", RED, (58, 32, 40)),
    }
    label, fgc, bgc = table.get(state, (state, SUBTEXT0, SURFACE0))
    return pill(label, fg_rgb=fgc, bg_rgb=bgc, bold=(state == "ready"))


def render_footer(
    state: str,
    *,
    forks: dict[str, str] | None = None,
    explored: set[str] | None = None,
    has_subforks: bool = False,
) -> str:
    def keycap(k: str) -> str:
        return fg_bg(LAVENDER, SURFACE0, f" {k} ", bold=True)

    lines: list[str] = []
    if forks:
        done_set = explored or set()
        width = target_width()
        fork_colors = {"1": SAPPHIRE, "2": MAUVE, "3": PEACH}
        lines.append(fg(SURFACE1, "┄" * width))
        for num in sorted(forks.keys()):
            raw_label = forks[num]
            max_chars = max(18, (width - 8) // 2)
            short = raw_label if len(raw_label) <= max_chars else raw_label[: max_chars - 1] + "…"
            if num in done_set:
                lines.append(
                    f"  {fg(GREEN, ICON_CHECK)} {fg(OVERLAY0, f'{num}  {short}')}"
                )
            else:
                c = fork_colors.get(num, LAVENDER)
                lines.append(
                    f"  {fg_bg(BASE, c, f' {num} ', bold=True)} {fg(TEXT, short)}"
                )

    badge = render_heavy_pill(state)
    hint_items = []
    if has_subforks:
        hint_items.append(f"{keycap('a/b')}{fg(SUBTEXT0, '浅追')}")
    hint_items.extend(
        [
            f"{keycap('1-3')}{fg(SUBTEXT0, '分支')}",
            f"{keycap('e')}{fg(SUBTEXT0, '讲清')}",
            f"{keycap('t')}{fg(SUBTEXT0, '迭代')}",
            f"{keycap('x')}{fg(SUBTEXT0, '自测')}",
            f"{keycap('d')}{fg(SUBTEXT0, '练手')}",
            f"{keycap('v')}{fg(SUBTEXT0, '看资料')}",
            f"{keycap('q')}{fg(SUBTEXT0, '关')}",
        ]
    )
    lines.append(f"\n{badge}")
    lines.append(" ".join(hint_items))
    return "\n" + "\n".join(lines)


def prompt_str() -> str:
    """Return readline-safe prompt (wrap ANSI in \\001..\\002 so CJK/arrow keys never corrupt cursor)."""
    if not is_tty():
        return f"{PROMPT_GLYPH} "
    r, g, b = LAVENDER
    return f"\001\033[1;38;2;{r};{g};{b}m\002{PROMPT_GLYPH}\001\033[0m\002 "


class Spinner:
    """Smooth truecolor Braille spinner while Light Track streams (~2s)."""

    _FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    _COLORS = (LAVENDER, BLUE, SAPPHIRE, SKY, MAUVE)

    def __init__(self, label: str = "思考中") -> None:
        self._label = label
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Spinner:
        if not is_tty():
            return self
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def set_label(self, label: str) -> None:
        self._label = label

    def _run(self) -> None:
        idx = 0
        while not self._stop.is_set():
            frame = self._FRAMES[idx % len(self._FRAMES)]
            color = self._COLORS[(idx // 2) % len(self._COLORS)]
            sys.stdout.write(f"\r\033[2K{fg(color, frame, bold=True)} {fg(SUBTEXT0, self._label)}")
            sys.stdout.flush()
            idx += 1
            time.sleep(0.08)

    def stop(self) -> None:
        if not is_tty() or self._stop.is_set():
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.3)
        sys.stdout.write("\r\033[2K")
        sys.stdout.flush()

    def __exit__(self, *args: Any) -> None:
        self.stop()


class LiveStreamPrinter:
    """Live styled card renderer using LCP line-diff updates and synchronized frames."""

    def __init__(
        self,
        label: str = "速解中…",
        *,
        parse_forks: bool = True,
        leading_blank: bool = True,
        min_interval: float = 0.02,
    ) -> None:
        self._spinner = Spinner(label)
        self._parse_forks = parse_forks
        self._leading_blank = leading_blank
        self._min_interval = min_interval
        self._buf = ""
        self._started = False
        self._finalized = False
        self._cursor_hidden = False
        self._prev_lines: list[str] = []
        self._last_render_at = 0.0

    def __enter__(self) -> LiveStreamPrinter:
        self._spinner.__enter__()
        return self

    def _to_frame_lines(self, rendered: str) -> list[str]:
        if not rendered:
            return []
        lines = rendered.splitlines()
        return ([""] + lines) if self._leading_blank else lines

    def _paint_diff(self, new_lines: list[str]) -> None:
        if new_lines == self._prev_lines:
            return
        size = shutil.get_terminal_size((66, 28))
        cols, term_rows = max(1, size.columns), max(4, size.lines)

        # Longest common prefix stays frozen on screen (scrollback-safe & minimal redraw)
        p = 0
        limit = min(len(self._prev_lines), len(new_lines))
        while p < limit and self._prev_lines[p] == new_lines[p]:
            p += 1

        rows_back = sum(visual_rows(ln, cols) for ln in self._prev_lines[p:])
        while rows_back >= term_rows and p < len(self._prev_lines):
            rows_back -= visual_rows(self._prev_lines[p], cols)
            p += 1

        move_up = f"\033[{rows_back}A" if rows_back > 0 else ""
        tail = "".join(f"{ln}\n" for ln in new_lines[p:])
        # DEC mode 2026 synchronized output: single atomic vsync frame (zero flicker in Kitty)
        sys.stdout.write(f"\033[?2026h{move_up}\r\033[J{tail}\033[?2026l")
        sys.stdout.flush()
        self._prev_lines = new_lines

    def _restore_cursor(self) -> None:
        if self._cursor_hidden:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()
            self._cursor_hidden = False

    def set_status(self, label: str) -> None:
        """Update the live spinner text (e.g., when optional `search_web` fires)."""
        if not self._started:
            self._spinner.set_label(label)

    def write(self, delta: str) -> None:
        if not delta:
            return
        self._buf += delta
        if not is_tty():
            return
        now = time.monotonic()
        if (
            self._started
            and self._min_interval > 0
            and (now - self._last_render_at) < self._min_interval
        ):
            return
        rendered = render_light_card(self._buf, parse_forks=self._parse_forks, streaming=True)
        new_lines = self._to_frame_lines(rendered)
        if not new_lines:
            return
        if not self._started:
            self._spinner.stop()
            sys.stdout.write("\033[?25l")
            self._cursor_hidden = True
            self._started = True
        self._paint_diff(new_lines)
        self._last_render_at = now

    def finish(self, final_text: str | None = None) -> None:
        """Paint the final card (removes live caret, restores terminal cursor)."""
        text = self._buf if final_text is None else final_text
        rendered = render_light_card(text, parse_forks=self._parse_forks, streaming=False)
        self.finish_rendered(rendered)

    def finish_rendered(self, rendered: str) -> None:
        """Finalize output with a pre-rendered card using the same LCP diff."""
        self._spinner.stop()
        self._finalized = True
        if not is_tty():
            prefix = "\n" if self._leading_blank else ""
            sys.stdout.write(f"{prefix}{rendered}\n")
            sys.stdout.flush()
            return
        new_lines = self._to_frame_lines(rendered)
        if new_lines:
            self._paint_diff(new_lines)
        self._restore_cursor()

    @property
    def streamed(self) -> bool:
        return self._started

    def __exit__(self, *args: Any) -> None:
        self._spinner.stop()
        if not self._finalized and self._started and is_tty() and self._buf:
            rendered = render_light_card(self._buf, parse_forks=self._parse_forks, streaming=False)
            new_lines = self._to_frame_lines(rendered)
            if new_lines:
                self._paint_diff(new_lines)
        self._restore_cursor()
