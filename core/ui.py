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
ACCENT_BAR = "▎"
PROMPT_GLYPH = "❯"

_ANSI_RE = re.compile(r"\033(?:\[[0-9;]*m|\][^\a]*\a)")
_FORK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:\[([1-3])\]|([1-3])[.、)])\s*(.+?)`?\s*$"
)
_SUBFORK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:\[([abAB])\]|([abAB])[.、)])\s*(.+?)`?\s*$"
)
_LABEL_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*{0,2}(本质|动机|坐标)\*{0,2}\s*[：:]\s*(.+?)\s*$"
)
_INLINE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")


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
) -> str:
    parts: list[str] = []
    if clear_screen and is_tty():
        parts.append("\033[2J\033[H")

    # Top compact pill row
    badges = [pill(f"{ICON_BOLT} 轻线", fg_rgb=SAPPHIRE, bg_rgb=SURFACE0, bold=True)]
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

    parts.append(" ".join(badges))
    parts.append("")
    parts.append(osc66_title(term, LAVENDER))
    parts.append(fg(SURFACE1, "┄" * target_width()))
    return "\n".join(parts)


def render_light_card(response_text: str, *, parse_forks: bool = True) -> str:
    """Render Light Track answer with colored accent bars + optional rounded fork box."""
    width = target_width()
    label_meta = {
        "本质": (ICON_BULB, SAPPHIRE),
        "动机": (ICON_TARGET, MAUVE),
        "坐标": (ICON_MAP, GREEN),
    }
    fork_colors = {"1": SAPPHIRE, "2": MAUVE, "3": PEACH}

    body_sections: list[str] = []
    fork_items: list[tuple[str, str]] = []
    subfork_items: list[tuple[str, str]] = []

    for raw_line in response_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if parse_forks and ("下一步" in line or "纠偏" in line) and line.endswith(("：", ":")):
            continue
        if not parse_forks and ("浅追" in line or "追问" in line) and line.endswith(("：", ":")):
            continue

        lm = _LABEL_LINE_RE.match(line)
        if lm:
            label, content = lm.group(1), lm.group(2)
            icon, color = label_meta[label]
            bar = fg(color, ACCENT_BAR)
            head = f"{bar} {fg(color, f'{icon} {label}', bold=True)}"
            raw_lines = wrap_cjk(content, max_width=width - 4).splitlines()
            styled = "\n".join(
                f"{bar} {style_inline(ln, TEXT)}" for ln in raw_lines
            )
            body_sections.append(f"{head}\n{styled}")
            continue

        if parse_forks:
            fm = _FORK_LINE_RE.match(line)
            if fm:
                num = fm.group(1) or fm.group(2)
                fork_items.append((num, fm.group(3).strip()))
                continue
        else:
            sm = _SUBFORK_LINE_RE.match(line)
            if sm:
                key = (sm.group(1) or sm.group(2)).lower()
                subfork_items.append((key, sm.group(3).strip()))
                continue

        wrapped = wrap_cjk(line, max_width=width - 2)
        body_sections.append("\n".join(style_inline(ln, TEXT) for ln in wrapped.splitlines()))

    blocks: list[str] = []
    if body_sections:
        blocks.append("\n\n".join(body_sections))

    if subfork_items:
        sub_colors = {"a": SKY, "b": LAVENDER}
        sub_lines = [fg(SUBTEXT0, "继续浅追（再深建议敲 e 讲清 / t 实操进重线）")]
        for key, text in subfork_items:
            c = sub_colors.get(key, LAVENDER)
            badge = fg_bg(BASE, c, f" {key} ", bold=True)
            wrapped = wrap_cjk(text, max_width=max(20, width - 6)).splitlines()
            for idx, wline in enumerate(wrapped):
                prefix = f"  {badge} " if idx == 0 else "      "
                sub_lines.append(prefix + style_inline(wline, TEXT))
        blocks.append("\n".join(sub_lines))

    if fork_items:
        inner_w = max(32, width - 4)
        top_title = " 选择探索分支（输 1/2/3 或直接提问） "
        rem = max(2, inner_w + 1 - display_width(top_title))
        box_lines = [
            fg(SURFACE1, "╭─") + fg(SUBTEXT0, top_title) + fg(SURFACE1, "─" * rem + "╮")
        ]
        for num, text in fork_items:
            c = fork_colors.get(num, LAVENDER)
            num_badge = fg_bg(BASE, c, f" {num} ", bold=True)
            # Leave 2 extra cols headroom for CJK trailing punctuation (避头点)
            wrapped = wrap_cjk(
                text,
                max_width=max(20, inner_w - 6),
                first_indent="",
                subsequent_indent="",
            ).splitlines()
            for idx, wline in enumerate(wrapped):
                prefix = f"{num_badge} " if idx == 0 else "    "
                content_str = style_inline(wline, TEXT)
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
            f"{keycap('t')}{fg(SUBTEXT0, '实操')}",
            f"{keycap('x')}{fg(SUBTEXT0, '自测')}",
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
    """Stream tokens live on first delta, then atomically replace with the styled card."""

    def __init__(self, label: str = "速解中…", *, leading_blank: bool = True) -> None:
        self._spinner = Spinner(label)
        self._leading_blank = leading_blank
        self._started = False
        self._finalized = False
        self._lines_emitted = 0
        self._col = 0
        self._pending_star = False

    def __enter__(self) -> LiveStreamPrinter:
        self._spinner.__enter__()
        return self

    def write(self, delta: str) -> None:
        if not delta or not is_tty():
            return
        term_cols = shutil.get_terminal_size((66, 28)).columns
        max_col = max(20, min(term_cols - 2, target_width()))
        if not self._started:
            self._spinner.stop()
            self._started = True
            if self._leading_blank:
                sys.stdout.write("\n")
                self._lines_emitted = 1
        # Strip stray markdown `**` across chunk boundaries without buffering lines
        text = ("*" + delta) if self._pending_star else delta
        self._pending_star = text.endswith("*") and not text.endswith("**")
        if self._pending_star:
            text = text[:-1]
        text = text.replace("**", "")
        if not text:
            return
        r, g, b = SUBTEXT0
        out_parts: list[str] = []
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                out_parts.append("\n")
                self._lines_emitted += 1
                self._col = 0
                continue
            if self._col == 0:
                out_parts.append("  ")
                self._col = 2
            cw = char_width(ch)
            if self._col + cw > max_col and self._col > 2:
                out_parts.append("\n  ")
                self._lines_emitted += 1
                self._col = 2
            out_parts.append(ch)
            self._col += cw
        if out_parts:
            sys.stdout.write(f"\033[38;2;{r};{g};{b}m{''.join(out_parts)}\033[0m")
            sys.stdout.flush()

    def finish_rendered(self, rendered: str) -> None:
        """Replace the raw live stream preview in-place with the fully styled card."""
        self._spinner.stop()
        self._finalized = True
        prefix = "\n" if self._leading_blank else ""
        if not is_tty() or not self._started:
            sys.stdout.write(f"{prefix}{rendered}\n")
            sys.stdout.flush()
            return
        term_rows = shutil.get_terminal_size((66, 28)).lines
        if self._lines_emitted < max(4, term_rows - 1):
            move_up = f"\033[{self._lines_emitted}A" if self._lines_emitted > 0 else ""
            sys.stdout.write(f"{move_up}\r\033[J{prefix}{rendered}\n")
            sys.stdout.flush()
        else:
            trail = "\n" if self._col > 0 else ""
            sys.stdout.write(f"{trail}\n{rendered}\n")
            sys.stdout.flush()

    @property
    def streamed(self) -> bool:
        return self._started

    def __exit__(self, *args: Any) -> None:
        self._spinner.stop()
        if self._started and not self._finalized:
            if self._pending_star:
                sys.stdout.write("*")
                self._pending_star = False
            if self._col > 0:
                sys.stdout.write("\n")
            sys.stdout.flush()
