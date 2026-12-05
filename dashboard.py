#!/usr/bin/env python3
"""
GitHub AutoPush · Analytics — live split-screen terminal dashboard.

A full-screen TUI that refreshes in place. Its layout adapts to the terminal
width:

  • Maximized (wide, cols >= --split-cols)  → analytics dashboard pinned to the
    LEFT half (totals, 14-day sparkline, status breakdown, busiest repos) with a
    live tail of the watcher's logs on the RIGHT half.
  • Half window (narrow, cols < --split-cols) → the dashboard is hidden and only
    the logs are shown, full width.

Read-only — it never touches the repos or the watcher. It reads push_log.csv
for analytics and tails watcher.log (INFO+ lines) for the log pane, so run it in
a spare terminal next to auto_git_push.py.

    python3 dashboard.py                      # ./push_log.csv + ./watcher.log
    python3 dashboard.py --split-cols 140     # require a wider window to split
    python3 dashboard.py --interval 5         # refresh every 5s (default 1.5)
    python3 dashboard.py --log push_log_linux.csv push_log_mac.csv
                                               # merge stats from multiple machines
                                               # (each machine should write to its
                                               # own --log file in auto_git_push.py
                                               # to avoid push_log.csv rebase
                                               # conflicts between machines)

Quit with q or Ctrl-C.
"""
from __future__ import annotations

import argparse
import platform

_MACHINE = {"Darwin": "mac", "Linux": "linux"}.get(
    platform.system(), platform.system().lower())
import csv
import json
import math
import os
import re
import select
import shutil
import signal
import sys
import termios
import tty
import unicodedata
from collections import Counter, OrderedDict, deque
from datetime import datetime, timedelta

import deepdive

# ── palette (256-colour) ──────────────────────────────────────────────────────
# Colourblind-safe + theme-agnostic. Categorical status hues are blue / orange /
# pink-red — distinguishable under red-green colour blindness and readable on
# both light and dark terminals; success/failed/error also carry ✓ ▲ ✖ glyphs and
# text labels as non-colour cues. Legacy names are kept to limit churn:
#   GREEN → blue (success/positive)   AMBER → orange (failed)   RED → pink-red (error)
_R      = "\x1b[0m"
_BOLD   = "\x1b[1m"
_DIM    = "\x1b[2m"
TITLE   = "\x1b[38;5;33m"      # headers / INFO       — blue
GREEN   = "\x1b[38;5;33m"      # success / positive   — blue
AMBER   = "\x1b[38;5;208m"     # failed               — orange
RED     = "\x1b[38;5;197m"     # error                — pink-red
PURPLE  = "\x1b[38;5;141m"     # repo names           — lavender (non-status)
CYAN    = "\x1b[38;5;37m"      # secondary accent     — teal

# Neutrals are theme-tunable (see apply_theme) so borders and muted text keep
# contrast on any background.
BORDER  = "\x1b[38;5;244m"     # box lines
GREY    = "\x1b[38;5;246m"     # timestamps / muted text

# Blue intensity ramp (newest → oldest) for the sparkline, kept mid-range so
# both ends stay visible on light and dark backgrounds.
_RAMP = ["\x1b[38;5;45m", "\x1b[38;5;39m", "\x1b[38;5;38m", "\x1b[38;5;33m",
         "\x1b[38;5;32m", "\x1b[38;5;31m", "\x1b[38;5;66m", "\x1b[38;5;244m"]

_THEMES = {   # background-sensitive neutrals; hues above stay fixed
    "auto":  ("\x1b[38;5;244m", "\x1b[38;5;246m"),
    "dark":  ("\x1b[38;5;246m", "\x1b[38;5;250m"),   # brighter lines/text on black
    "light": ("\x1b[38;5;240m", "\x1b[38;5;238m"),   # darker  lines/text on white
}


# ── PULSE / Studio themes ─────────────────────────────────────────────────────
# Palettes ported from pulse_studio_v6_colored_panels.py. Colour order:
#   background panel ink muted accent blue gold border danger
# followed by the border glyphs (┌ ┐ └ ┘ ─ │) and the bar fill / empty glyphs.
_PULSE = {
    "1": ("Neumorphism", "e8ecef f8fafb 2b3840 566571 925026 598896 bf9556 c9d2d7 ad4545", "╭╮╰╯─│", "●", "·"),
    "2": ("Neo-Brutalism", "f2efe6 fff9d5 201d1c 635b57 ad2457 315ab5 bc8a13 2e2927 d32530", "┏┓┗┛━┃", "■", "□"),
    "3": ("Skeuomorphic Hardware", "242523 d5cfbe 292a29 514a42 894117 537866 8f783c 877966 9b3129", "╔╗╚╝═║", "▣", "▫"),
    "4": ("Retro OS", "165e69 e0e3df 252f34 5a6366 2b579d 177d87 9d653b 7d8583 b13134", "┌┐└┘─│", "▉", "▁"),
    "5": ("Bauhaus", "f1ede4 fffbf0 2d2822 5f564b a32c23 3157ad b18e24 b4a9a0 bd4337", "┌┐└┘─│", "■", "·"),
    "6": ("CRT Terminal", "020b05 07170b bedfc4 83ad8c 72e89b 45a96b 9cc6a6 2a593c e7ab6e", "┌┐└┘─│", "█", "░"),
    "7": ("Risograph", "f1e7d8 fff5e6 302838 5f5360 a32453 425ca3 b47f1d aea1a1 b53947", "┌┐└┘─│", "▓", "░"),
    "8": ("Neon", "07040f 110a22 f4f1ff a99fd6 00e5ff ff2ec4 ffb300 4a2f8a ff3d5a", "╭╮╰╯─│", "█", "·"),
}
# One panel tint per purpose, in _ROLES order.
_ROLES = ("performance", "trend", "histogram", "allocation", "insights", "tasks", "help", "commands")
_SURFACES = {
    "1": "fbfcfd edf4f6 edf0f4 f6f3ed f0f3f7 f5f2ee f5f8fa e9f1f4",
    "2": "fff0a9 e6edff dcefcf ffe0ed e6dcff fff2d0 f4eae2 ffe0b8",
    "3": "e5dfd0 d5d9d2 ded3bf cdd1c7 e4d9cb d5c8b4 dedbce ebe0c8",
    "4": "e9ebe7 d8e3ea e7e7d9 d7e6de e9ddcd d8dfec e6e5e0 f0ead5",
    "5": "f7e3d2 e3e9f5 f8ebbd f1ddd8 ece7dc f3ebd9 f6f0e5 e1e6f0",
    "6": "0d2115 07190e 102619 092113 0b1d12 12291a 092015 163320",
    "7": "fbe7d6 e5e8f5 faebbe f4dceb e6ece4 f5e4da f3e8dc eadced",
    "8": "1a0b2e 07202b 0b2416 2b0a26 2a1d05 0c1433 160f2c 220a2a",
}
THEME_CHOICES = tuple(_PULSE) + tuple(_THEMES)   # 1–8, plus the classic palettes
DEFAULT_THEME = "6"

_TRUECOLOR = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
_CLASSIC = {k: globals()[k] for k in ("TITLE", "GREEN", "AMBER", "RED", "PURPLE", "CYAN")}
_CLASSIC_RAMP = list(_RAMP)

_theme_key  = "auto"
_colored    = True
_screen     = ""                    # base fg+bg for the whole screen ("" = terminal's own)
_panel      = ""                    # base fg+bg for panels when colours are flat
_surfaces: dict = {}
_log_remap: dict = {}               # classic log colour index -> themed escape
_BOX        = "┌┐└┘─│"
_FILL, _EMPTY = "▇", "·"


def _sgr(hexcode: str, bg: bool = False) -> str:
    r, g, b = (int(hexcode[i:i + 2], 16) for i in (0, 2, 4))
    lead = 48 if bg else 38
    if _TRUECOLOR:
        return f"\x1b[{lead};2;{r};{g};{b}m"
    # nearest xterm-256 entry (colour cube or grey ramp)
    levels = (0, 95, 135, 175, 215, 255)
    cube = [min(range(6), key=lambda i: abs(levels[i] - v)) for v in (r, g, b)]
    grey = min(range(24), key=lambda i: abs(8 + 10 * i - (r + g + b) / 3))
    def dist(c):
        return sum((x - y) ** 2 for x, y in zip(c, (r, g, b)))
    if dist([levels[i] for i in cube]) <= dist([8 + 10 * grey] * 3):
        n = 16 + 36 * cube[0] + 6 * cube[1] + cube[2]
    else:
        n = 232 + grey
    return f"\x1b[{lead};5;{n}m"


def apply_theme(name: str):
    """Select a PULSE theme ('1'–'8') or a classic palette ('auto'/'dark'/'light')."""
    global _theme_key, _screen, _panel, _surfaces, _log_remap, _BOX, _FILL, _EMPTY
    global TITLE, GREEN, AMBER, RED, PURPLE, CYAN, BORDER, GREY
    _theme_key = name if name in THEME_CHOICES else DEFAULT_THEME
    if _theme_key not in _PULSE:
        globals().update(_CLASSIC)
        BORDER, GREY = _THEMES[_theme_key]
        _RAMP[:] = _CLASSIC_RAMP
        _screen = _panel = ""
        _surfaces, _log_remap = {}, {}
        _BOX, _FILL, _EMPTY = "┌┐└┘─│", "▇", "·"
        return
    _, colours, _BOX, _FILL, _EMPTY = _PULSE[_theme_key]
    bg, panel, ink, muted, accent, blue, gold, border, danger = colours.split()
    TITLE = GREEN = _sgr(accent)
    PURPLE = CYAN = _sgr(blue)
    AMBER, RED = _sgr(gold), _sgr(danger)
    BORDER, GREY = _sgr(border), _sgr(muted)
    _RAMP[:] = [_sgr(accent)] * 3 + [_sgr(blue)] * 3 + [_sgr(muted)] * 2
    # Skeuomorphic and Retro OS put light panels on a dark desktop, so text drawn
    # straight on the desktop needs the panel colour as its ink.
    dark_desk = _theme_key in ("3", "4")
    _screen = _sgr(bg, True) + _sgr(panel if dark_desk else ink)
    _panel = _sgr(panel, True) + _sgr(ink)
    _surfaces = {r: _sgr(c, True) + _sgr(ink)
                 for r, c in zip(_ROLES, _SURFACES[_theme_key].split())}
    _log_remap = {n: _sgr(c) for c, nums in (
        (accent, (33, 39, 45)), (blue, (32, 31, 37, 38, 141)), (gold, (208,)),
        (danger, (197,)), (muted, (66, 244, 246))) for n in nums}


def toggle_panels():
    """Switch between per-purpose panel tints and one uniform panel colour."""
    global _colored
    _colored = not _colored


def theme_key_action(tok: str) -> bool:
    """Handle a 'theme:N' or 'panels' key token; False if it is something else."""
    if tok == "panels":
        toggle_panels()
    elif tok.startswith("theme:"):
        apply_theme(tok.split(":", 1)[1])
        _save_theme()
    else:
        return False
    return True


_SETTINGS = os.path.expanduser("~/.config/autopush-dashboard.json")


def saved_theme() -> str:
    """The theme last picked with a key or command, else the default."""
    try:
        with open(_SETTINGS) as f:
            name = json.load(f).get("theme")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_THEME
    return name if name in THEME_CHOICES else DEFAULT_THEME


def _save_theme():
    try:
        os.makedirs(os.path.dirname(_SETTINGS), exist_ok=True)
        with open(_SETTINGS, "w") as f:
            json.dump({"theme": _theme_key}, f)
    except OSError:
        pass


def handle_keys(data: bytes, view, repos_view, focus: str, page: int):
    """Route raw key input. Returns (home pane focus, whether q asked to quit)."""
    for tok in deepdive.tokens(data):
        typing = bool(deepdive.UI.mode)
        if deepdive.handle(tok):
            continue
        if tok in ("q", "Q") and not typing:
            return focus, True
        raw = {"up": b"\x1b[A", "down": b"\x1b[B", "pageup": b"\x1b[5~",
               "pagedown": b"\x1b[6~", "top": b"\x1b[H", "bottom": b"\x1b[F",
               "tab": b"\t"}.get(tok, tok.encode() if len(tok) == 1 else b"")
        for key in decode_keys(raw):
            if theme_key_action(key):
                continue
            if key == "focus":
                focus = "repos" if focus == "logs" else "logs"
            elif focus == "repos":
                apply_scroll_list(repos_view, key, page=page)
            else:
                apply_scroll(view, key, page=page)
    return focus, False


def theme_label() -> str:
    if _theme_key not in _PULSE:
        return "Classic"
    return f"{_PULSE[_theme_key][0]} · {'color' if _colored else 'flat'}"


def _paint(line: str, base: str) -> str:
    """Lay `base` colours under a line, restoring them after every reset."""
    return f"{base}{line.replace(_R, _R + base)}{_R}" if base else line


def _surface(role: str) -> str:
    return _surfaces.get(role, _panel) if _colored else _panel


def _recolour(line: str) -> str:
    """Map the fixed colours of pre-formatted log lines onto the active theme."""
    if not _log_remap:
        return line
    return re.sub(r"\x1b\[38;5;(\d+)m",
                  lambda m: _log_remap.get(int(m.group(1)), m.group(0)), line)


_SPARK  = "▁▂▃▄▅▆▇█"
_TS_FMT = "%Y-%m-%d %H:%M:%S"

# ── styled-line primitives ────────────────────────────────────────────────────
# A line is a list of (text, ansi) segments. Width is measured on the *text*
# only, so colour codes never corrupt padding/alignment.
Seg = tuple  # (str, str)


def seg(text: str, ansi: str = "") -> Seg:
    return (text, ansi)


def _cw(ch: str) -> int:
    """Terminal column width of one char (2 for wide/fullwidth glyphs, else 1)."""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def disp_len(text: str) -> int:
    return sum(_cw(c) for c in text)


def vis_len(line: list[Seg]) -> int:
    return sum(disp_len(t) for t, _ in line)


def pad(line: list[Seg], width: int, align: str = "left") -> list[Seg]:
    gap = width - vis_len(line)
    if gap <= 0:
        return _truncate(line, width)
    if align == "right":
        return [seg(" " * gap)] + line
    if align == "center":
        l = gap // 2
        return [seg(" " * l)] + line + [seg(" " * (gap - l))]
    return line + [seg(" " * gap)]


def _truncate(line: list[Seg], width: int) -> list[Seg]:
    if vis_len(line) <= width:
        return line
    out, used = [], 0
    for text, ansi in line:
        chunk = ""
        for ch in text:
            w = _cw(ch)
            if used + w > width - 1:            # leave a column for the ellipsis
                out.append((chunk, ansi))
                out.append(("…", ""))
                return out
            chunk += ch
            used += w
        out.append((chunk, ansi))
    return out


def render(line: list[Seg]) -> str:
    return "".join(f"{ansi}{text}{_R}" if ansi else text for text, ansi in line)


def box(title: str, rows: list[list[Seg]], width: int, accent: str | None = None,
        role: str = "performance") -> list[str]:
    """Wrap styled rows in a titled border of the given total width."""
    inner = width - 2
    accent = accent or TITLE
    tl, tr, bl, br, h, v = _BOX
    head = [seg(tl + h, BORDER), seg(f" {title} ", accent + _BOLD),
            seg(h * max(0, inner - len(title) - 3) + tr, BORDER)]
    out = [render(_truncate(head, width))]
    for r in rows:
        body = pad(r, inner)
        out.append(render([seg(v, BORDER)] + body + [seg(v, BORDER)]))
    out.append(render([seg(bl + h * inner + br, BORDER)]))
    return [_paint(line, _surface(role)) for line in out]


# ── log scrolling ──────────────────────────────────────────────────────────────
class LogView:
    """Scroll state for the live-log pane, shared between renders.

    `scroll` counts wrapped lines above the bottom (0 = following the newest).
    log_box() clamps it to the current geometry and, while scrolled, keeps the
    viewport anchored to the same content as new lines stream in.
    """
    def __init__(self):
        self.scroll     = 0
        self.max_scroll = 0
        self.prev_total = 0

    @property
    def following(self) -> bool:
        return self.scroll <= 0


def decode_keys(data: bytes) -> list[str]:
    """Translate raw terminal bytes into scroll tokens."""
    toks, i = [], 0
    while i < len(data):
        if data[i:i + 4] in (b"\x1b[5~", b"\x1b[6~"):
            toks.append("pageup" if data[i + 2:i + 3] == b"5" else "pagedown"); i += 4
        elif data[i:i + 3] == b"\x1b[A": toks.append("up");     i += 3
        elif data[i:i + 3] == b"\x1b[B": toks.append("down");   i += 3
        elif data[i:i + 3] in (b"\x1b[H", b"\x1b[1~"): toks.append("top");    i += 3
        elif data[i:i + 3] in (b"\x1b[F", b"\x1b[4~"): toks.append("bottom"); i += 3
        else:
            c = chr(data[i]) if data[i] < 128 else ""
            toks.append({"k": "up", "j": "down", "g": "top", "G": "bottom",
                         "b": "pageup", " ": "pagedown", "f": "pagedown",
                         "\t": "focus", "c": "panels", "C": "panels",
                     **{n: f"theme:{n}" for n in "12345678"}}.get(c, ""))
            i += 1
    return [t for t in toks if t]


def apply_scroll(view: LogView, tok: str, page: int):
    """Scroll a bottom-anchored pane (logs): up = older; 0 = following newest."""
    step = {"up": 1, "down": -1, "pageup": page, "pagedown": -page,
            "top": 10 ** 9, "bottom": -(10 ** 9)}.get(tok, 0)
    view.scroll = max(0, view.scroll + step)


def apply_scroll_list(view: LogView, tok: str, page: int):
    """Scroll a top-anchored pane (a list): up = toward the top; 0 = top."""
    step = {"up": -1, "down": 1, "pageup": -page, "pagedown": page,
            "top": -(10 ** 9), "bottom": 10 ** 9}.get(tok, 0)
    view.scroll = max(0, view.scroll + step)


# ── data ──────────────────────────────────────────────────────────────────────
class Stats:
    """One parsed snapshot of push_log.csv."""

    def __init__(self, rows: list[dict]):
        self.rows    = rows
        self.total   = len(rows)
        self.status  = Counter((r.get("status") or "").strip() for r in rows)
        self.success = self.status.get("success", 0)
        self.rate    = (self.success / self.total * 100) if self.total else 0.0

        # success pushes per repo → busiest repos
        repo = Counter()
        for r in rows:
            if (r.get("status") or "").strip() == "success":
                repo[(r.get("repo_name") or "?").strip()] += 1
        self.repos_active = len(repo)
        self.top_repos    = repo.most_common(6)

        # success pushes per day for the last 14 days
        today = datetime.now().date()
        days  = OrderedDict(
            ((today - timedelta(days=i)), 0) for i in range(13, -1, -1)
        )
        for r in rows:
            if (r.get("status") or "").strip() != "success":
                continue
            dt = _row_dt(r)
            d  = dt.date() if dt else None
            if d in days:
                days[d] += 1
        self.per_day = days
        self.busiest = max(days.items(), key=lambda kv: kv[1]) if days else (today, 0)
        self.today   = days.get(today, 0)
        # last 7 calendar days (mirrors the watcher's "📊 Commits pushed in past
        # 7 days" headline metric)
        self.last_7_days = list(days.items())[-7:]
        self.last7       = sum(n for _, n in self.last_7_days)

        # rolling 24h: successful pushes per repo + when each last pushed, so the
        # panel can list the most-recently-active repos with their commit counts.
        now    = datetime.now()
        cutoff = now - timedelta(hours=24)
        rec: dict = {}                          # repo -> [count, latest_dt]
        for r in rows:
            if (r.get("status") or "").strip() != "success":
                continue
            dt = _row_dt(r)
            if dt is None or dt < cutoff or dt > now:
                continue
            name = (r.get("repo_name") or "?").strip()
            e = rec.get(name)
            if e is None:
                rec[name] = [1, dt]
            else:
                e[0] += 1
                e[1] = max(e[1], dt)
        self.last24_total = sum(v[0] for v in rec.values())
        self.last24_repos = sorted(((n, c, dt) for n, (c, dt) in rec.items()),
                                   key=lambda t: t[2], reverse=True)   # latest first


def _parse_dt(ts: str | None):
    try:
        return datetime.strptime((ts or "").strip(), _TS_FMT)
    except (ValueError, AttributeError):
        return None


_MISSING = object()

def _row_dt(r: dict):
    """The row's parsed timestamp. Uses the ``_dt`` cached by load() when present
    (fast path); falls back to parsing for hand-built rows that lack it."""
    dt = r.get("_dt", _MISSING)
    return _parse_dt(r.get("timestamp")) if dt is _MISSING else dt


def _ago(td: timedelta) -> str:
    """Compact 'time since' label: 5s / 42m / 3h."""
    s = int(td.total_seconds())
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def load(path: str) -> list[dict]:
    """Parse push_log.csv. Each row carries a cached ``_dt`` (its parsed
    timestamp, or None) so Stats can be rebuilt on every render — keeping the
    time-windowed metrics (Today / Last 24h / per-day) live — without paying the
    per-row strptime cost each time."""
    with open(path, newline="") as f:
        rows = [
            {k.strip(): (v.strip() if v else "") for k, v in row.items()}
            for row in csv.DictReader(f)
        ]
    for r in rows:
        r["_dt"] = _parse_dt(r.get("timestamp"))
    return rows


class MultiLog:
    """Tracks a set of push_log.csv paths (e.g. one per machine) and reloads
    only the files that changed on disk, so stats can be merged across
    machines that each write their own log file (avoids the rebase conflicts
    that come from multiple machines committing to a single shared file)."""

    def __init__(self, paths: list[str]):
        self.paths     = paths
        self._mtimes: dict[str, float] = {}
        self._rows:   dict[str, list[dict]] = {}

    def poll(self) -> tuple[list[dict] | None, str | None]:
        """Re-reads any changed/newly-appearing file. Returns (merged_rows,
        error) — merged_rows is None only if no path has ever loaded."""
        err = None
        for p in self.paths:
            try:
                mtime = os.path.getmtime(p)
            except OSError as e:
                if p not in self._rows:
                    err = f"cannot read {p}: {e}"
                continue
            if self._mtimes.get(p) != mtime:
                try:
                    self._rows[p] = load(p)
                    self._mtimes[p] = mtime
                except (OSError, csv.Error) as e:
                    err = f"cannot read {p}: {e}"
        if not self._rows:
            return None, err
        merged = [r for p in self.paths for r in self._rows.get(p, [])]
        return merged, err


def load_repos(path: str) -> list[dict]:
    """The watched-repos config (local_path, repo_url, repo_name); [] if unreadable."""
    try:
        with open(path, newline="") as f:
            rows = [{k.strip(): (v.strip() if v else "") for k, v in row.items()}
                    for row in csv.DictReader(f)]
        return [r for r in rows if r.get("repo_name")
                and not r.get("local_path", "").startswith("#")]
    except (OSError, csv.Error):
        return []


# ── panel builders ─────────────────────────────────────────────────────────────
def summary_panel(s: Stats, width: int) -> list[str]:
    rate_col = GREEN if s.rate >= 95 else AMBER if s.rate >= 80 else RED
    cells = [
        (f"{s.total:,}",              "Total",   TITLE),
        (f"{s.rate:.0f}%",            "Success", rate_col),
        (f"{s.status.get('error',0)}", "Errors", RED),
        (f"{s.last7}",                "7 days",  CYAN),
        (f"{s.repos_active}",         "Repos",   PURPLE),
        (f"{s.today}",                "Today",   GREEN),
    ]
    inner = width - 2
    cw    = inner // len(cells)
    big, lab = [], []
    for value, label, col in cells:
        big += pad([seg(value, col + _BOLD)], cw, "center")
        lab += pad([seg(label, GREY)], cw, "center")
    return box("Performance", [big, lab], width, TITLE, "performance")


def pie_panel(s: Stats, width: int) -> list[str]:
    """A round status pie (success / failed / error) with a counts + % legend."""
    data  = [("success", s.status.get("success", 0), GREEN),
             ("failed",  s.status.get("failed", 0),  AMBER),
             ("error",   s.status.get("error", 0),   RED)]
    data  = [d for d in data if d[1] > 0]
    total = sum(c for _, c, _ in data)
    if total == 0:
        return box("Status mix", [[seg(" no pushes logged yet", GREY)]], width, RED, "allocation")

    # cumulative angle boundaries, as fractions of a full turn
    bounds, acc = [], 0
    for _, cnt, col in data:
        start = acc / total; acc += cnt
        bounds.append((start, acc / total, col))

    rows_n, cols_n = 7, 15                       # cols ≈ 2·rows keeps it circular
    grid = []
    for iy in range(rows_n):
        y = (iy - (rows_n - 1) / 2) / ((rows_n - 1) / 2)
        line = []
        for ix in range(cols_n):
            x = (ix - (cols_n - 1) / 2) / ((cols_n - 1) / 2)
            if x * x + y * y <= 1.0:
                frac = (math.atan2(y, x) / (2 * math.pi)) % 1.0
                col  = next((c for a, b, c in bounds if a <= frac < b), data[-1][2])
                line.append(seg("█", col))
            else:
                line.append(seg(" "))
        grid.append(line)

    legend = []
    for label, cnt, col in data:
        legend.append([seg("● ", col), seg(f"{label:<7} ", col),
                       seg(f"{cnt:>6} ", _BOLD), seg(f"{cnt / total * 100:4.1f}%", GREY)])
    legend.append([seg("  total ", GREY), seg(f"{total:>6}", _BOLD)])

    rows = []
    for i, g in enumerate(grid):
        row = list(g) + [seg("  ")]
        if i < len(legend):
            row += legend[i]
        rows.append(row)
    return box("Status mix", rows, width, RED, "allocation")


def week_panel(s: Stats, width: int) -> list[str]:
    """Per-day successful pushes over the last 7 calendar days, plus the total."""
    inner = width - 2
    days  = s.last_7_days
    peak  = max((n for _, n in days), default=0) or 1
    today = datetime.now().date()
    bar_w = max(4, inner - 15)
    rows = []
    for d, n in days:
        fil = round(n / peak * bar_w) if n else 0
        if d == today:
            col, style = GREEN, _BOLD          # today stands out
        elif n == 0:
            col, style = GREY, ""
        else:
            col, style = TITLE, ""
        rows.append([
            seg(f" {d.strftime('%a %d')} ", col + style),
            seg(_FILL * fil, col),
            seg(_EMPTY * (bar_w - fil), BORDER),
            seg(f" {n:>4} ", col + _BOLD),
        ])
    return box(f"Last 7 days · {s.last7} pushes", rows, width, GREEN, "histogram")


def recent24_panel(s: Stats, width: int) -> list[str]:
    """Repos active in the last 24h — most-recent first — with commit counts."""
    repos = s.last24_repos[:6]
    title = f"Last 24h · {s.last24_total} commits"
    if not repos:
        return box(title, [[seg(" no pushes in the last 24 hours", GREY)]], width, CYAN, "tasks")
    now    = datetime.now()
    namew  = min(20, max(len(n) for n, _, _ in repos))
    peak   = max(c for _, c, _ in repos) or 1
    inner  = width - 2
    bar_w  = max(3, inner - namew - 16)
    rows = []
    for name, cnt, dt in repos:
        fil = max(1, round(cnt / peak * bar_w))
        rows.append([
            seg(f" {name[:namew]:<{namew}} ", PURPLE),
            seg(_FILL * fil, GREEN),
            seg(f" {cnt:>3}", GREEN + _BOLD),
            seg(f"  {_ago(now - dt):>3} ago ", GREY),
        ])
    return box(title, rows, width, CYAN, "tasks")


def sparkline_panel(s: Stats, width: int) -> list[str]:
    peak = max(s.per_day.values()) or 1
    spark, labels = [], []
    for i, (d, n) in enumerate(s.per_day.items()):
        col = _RAMP[min(7, (len(s.per_day) - 1 - i))]
        ch  = _SPARK[min(7, round(n / peak * 7))] if n else "·"
        spark.append(seg(ch, col + _BOLD))
        spark.append(seg(" "))
    spark.append(seg(f"  peak {peak}", GREY))
    labels = [seg(f"{next(iter(s.per_day)).strftime('%b %d')}"
                  f" → {list(s.per_day)[-1].strftime('%b %d')}"
                  f"   busiest {s.busiest[0].strftime('%b %d')} ({s.busiest[1]})", GREY)]
    return box("Pushes · last 14 days", [spark, labels], width, GREEN, "trend")


def top_repos_panel(s: Stats, width: int) -> list[str]:
    inner = width - 2
    peak  = s.top_repos[0][1] if s.top_repos else 1
    name_w = min(18, max((len(n) for n, _ in s.top_repos), default=6))
    bar_w  = max(4, inner - name_w - 9)
    rows = []
    for name, n in s.top_repos:
        fil = max(1, round(n / peak * bar_w))
        rows.append([
            seg(f" {name[:name_w]:<{name_w}} ", PURPLE),
            seg(_FILL * fil, GREEN),
            seg(f" {n:>4}", GREEN + _BOLD),
        ])
    if not rows:
        rows = [[seg(" no successful pushes yet", GREY)]]
    return box("Busiest repos", rows, width, PURPLE, "insights")


# ANSI-aware width helpers for the split-column joiner
def _plain_len(s: str) -> int:
    out, i = 0, 0
    while i < len(s):
        if s[i] == "\x1b":
            j = s.find("m", i)
            i = j + 1 if j != -1 else i + 1
        else:
            out += _cw(s[i])
            i += 1
    return out


def _ljust_ansi(s: str, width: int) -> str:
    return " " * max(0, width - _plain_len(s))


# ── watcher log tail (right-hand pane) ─────────────────────────────────────────
# The log pane renders fully-coloured lines (date · level · [repo] · message),
# identical to the watcher's console. The live watcher feeds pre-coloured lines
# straight from its ColourFormatter; the standalone tail rebuilds the same look
# from the plain watcher.log via _format_tail() below.
_LOG_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[(\w+)\s*\]\s?(.*)$")

_LEVELS = {  # level → (colour, glyph); DEBUG is dropped, mirroring the console
    "INFO":     (TITLE,       "▶"),
    "WARNING":  (AMBER,       "⚠"),
    "ERROR":    (RED,         "✖"),
    "CRITICAL": (RED + _BOLD, "●"),
}
_REPO_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)")
_MSG_KW = {  # leading keyword → body colour (colourblind-safe, mirrors the watcher)
    "✓":    "\x1b[38;5;33m",  "Push": "\x1b[38;5;39m",  "Comm": "\x1b[38;5;38m",
    "Stag": "\x1b[38;5;246m", "Pull": "\x1b[38;5;37m",  "Noth": "\x1b[38;5;244m",
    "CREA": "\x1b[38;5;33m",  "MODI": "\x1b[38;5;39m",  "DELE": "\x1b[38;5;197m",
    "MOVE": "\x1b[38;5;208m",
}


def _format_tail(ts: str, level: str, msg: str) -> str:
    """Rebuild a coloured console-style line from a plain watcher.log entry."""
    col, glyph = _LEVELS.get(level, (GREY, "●"))
    tag = f"{col}{_BOLD}{glyph} {level:<8}{_R}"
    m = _REPO_RE.match(msg)
    if m:
        repo, body = m.group(1), m.group(2)
        repo_part = f"{PURPLE}{_BOLD}[{repo}]{_R}  "
    else:
        repo_part, body = "", msg
    body_col = next((c for kw, c in _MSG_KW.items() if body.startswith(kw)), "")
    body_part = f"{body_col}{body}{_R}" if body_col else body
    return f"{GREY}{ts}{_R}  {tag}  {repo_part}{body_part}"


def tail_log(path: str, limit: int = 400) -> list[str]:
    """Most recent INFO+ entries as ready-to-print coloured lines, oldest first."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > 262_144:                     # only decode the tail of big logs
                f.seek(-262_144, os.SEEK_END)
                f.readline()                        # drop the partial first line
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = deque(maxlen=limit)
    for line in data.splitlines():
        m = _LOG_RE.match(line)
        if m and m.group(2) in _LEVELS:
            out.append(_format_tail(m.group(1), m.group(2), m.group(3)))
    return list(out)


def _fit_raw(s: str, width: int) -> str:
    """Truncate/pad a raw ANSI string to exactly `width` display columns."""
    out, used, i, cut = [], 0, 0, False
    while i < len(s):
        if s[i] == "\x1b":                          # copy colour codes verbatim (0 width)
            j = s.find("m", i)
            k = j + 1 if j != -1 else i + 1
            out.append(s[i:k]); i = k; continue
        w = _cw(s[i])
        if used + w > width:
            cut = True
            break
        out.append(s[i]); used += w; i += 1
    res = "".join(out)
    if cut and used < width:                        # ellipsis when there's room
        res += f"{_R}…"; used += 1
    res += _R
    if used < width:
        res += " " * (width - used)
    return res


def _wrap_raw(s: str, width: int, indent: int = 2) -> list[str]:
    """Wrap a raw ANSI string into lines of exactly `width` display columns,
    carrying the active colour across the wrap and indenting continuations."""
    if width <= 0:
        return [""]
    indent = indent if indent < width else 0
    lines, cur, used, active, i = [], [], 0, "", 0

    def flush():
        nonlocal cur, used
        lines.append("".join(cur) + _R + " " * (width - used if used < width else 0))
        cur, used = [], 0

    while i < len(s):
        if s[i] == "\x1b":                              # colour code — zero width
            j = s.find("m", i)
            k = j + 1 if j != -1 else i + 1
            code = s[i:k]
            cur.append(code)
            active = "" if code == _R else active + code
            i = k
            continue
        w = _cw(s[i])
        if used + w > width:                            # wrap: continue the colour, indented
            flush()
            if indent:
                cur.append(" " * indent); used += indent
            if active:
                cur.append(active)
        cur.append(s[i]); used += w; i += 1
    flush()
    return lines


def _scrollbar(total: int, slots: int, first: int) -> list[bool]:
    """Which of the `slots` visible rows carry the scrollbar thumb (first = top index)."""
    if total <= slots:
        return [False] * slots
    thumb = max(1, round(slots * slots / total))
    top   = round((first / (total - slots)) * (slots - thumb))
    return [top <= r < top + thumb for r in range(slots)]


def _framed(title: str, rows: list[str], width: int, bar: list[bool],
            accent: str, focused: bool, role: str = "commands") -> list[str]:
    """Render `rows` (already exactly inner-wide raw strings) inside a titled box
    with a scrollbar; the left border + title brighten when the pane is focused."""
    inner  = width - 2
    tcol   = accent + _BOLD if focused else accent
    lb     = accent if focused else BORDER            # focus tint on the left border
    tl, tr, bl, br, h, v = _BOX
    head   = _truncate([seg(tl + h, lb), seg(f" {title} ", tcol),
                        seg(h * max(0, inner - len(title) - 3) + tr, BORDER)], width)
    out = [render(head)]
    for r, line in enumerate(rows):
        right = f"{accent}█{_R}" if bar[r] else f"{BORDER}{v}{_R}"
        out.append(f"{lb}{v}{_R}{_fit_raw(line, inner)}{right}")
    out.append(render([seg(bl + h * inner + br, BORDER)]))
    return [_paint(line, _surface(role)) for line in out]


def log_box(entries: list[str], width: int, height: int, note: str | None = None,
            view: "LogView | None" = None, focused: bool = False) -> list[str]:
    """A 'Live log' box exactly `height` lines tall; long lines wrap, newest at bottom.

    When a `view` is given the pane is scrollable: `view.scroll` lines are hidden
    below the viewport, a scrollbar is drawn on the right border, and while
    scrolled the viewport stays anchored to the same lines as new logs stream in.
    """
    inner = width - 2
    slots = max(1, height - 2)
    src = [_recolour(e) for e in entries] if entries else \
        [f"{GREY}{note or ' waiting for watcher.log …'}{_R}"]
    visual: list[str] = []
    for line in src:                                    # wrap each entry, keep order
        visual.extend(_wrap_raw(line, inner))
    total = len(visual)

    scroll, max_scroll = 0, max(0, total - slots)
    if view is not None:
        # keep the viewport on the same content as new lines arrive while scrolled
        if view.scroll > 0 and total > view.prev_total:
            view.scroll += total - view.prev_total
        view.prev_total = total
        view.max_scroll = max_scroll
        view.scroll = max(0, min(view.scroll, max_scroll))
        scroll = view.scroll

    end   = total - scroll
    start = max(0, end - slots)
    shown = ([""] * slots + visual[start:end])[-slots:]  # pad top; newest sits at bottom

    title  = "Live log" if scroll == 0 else f"Live log · ↑{scroll}/{max_scroll} SCROLLED"
    accent = CYAN if scroll == 0 else AMBER
    return _framed(title, shown, width, _scrollbar(total, slots, start), accent, focused)


def watched_repos_lines(repos: list[dict], stats: "Stats | None") -> list[str]:
    """One coloured row per watched repo: activity dot · name · 24h count · path."""
    active = {n: c for n, c, _ in stats.last24_repos} if stats else {}
    out = []
    for r in repos:
        name = r.get("repo_name", "?")
        path = "/".join(r.get("local_path", "").rstrip("/").split("/")[-2:])
        cnt  = active.get(name)
        dot  = f"{GREEN}●{_R}" if cnt else f"{BORDER}●{_R}"     # blue = pushed in last 24h
        tag  = f" {GREEN}{cnt}↑{_R}" if cnt else ""
        out.append(f" {dot} {PURPLE}{name}{_R}{tag}  {GREY}{path}{_R}")
    return out


def list_box(title: str, lines: list[str], width: int, height: int,
             view: "LogView | None" = None, focused: bool = False,
             accent: str | None = None) -> list[str]:
    """A top-anchored scrollable list box (one row per item, no wrapping)."""
    inner = width - 2
    slots = max(1, height - 2)
    total = len(lines)
    scroll = 0
    if view is not None:
        view.max_scroll = max(0, total - slots)
        view.scroll = max(0, min(view.scroll, view.max_scroll))
        scroll = view.scroll
    window = (lines[scroll:scroll + slots] + [""] * slots)[:slots]
    shown  = f"{title} · {min(scroll + slots, total)}/{total}" if total > slots else \
             f"{title} · {total}"
    return _framed(shown, window, width, _scrollbar(total, slots, scroll),
                   accent or CYAN, focused, "help")


def dashboard_column(s: Stats, width: int) -> list[str]:
    """Stacked analytics panels for the left half of a split view."""
    out: list[str] = []
    out += summary_panel(s, width);   out.append("")
    out += recent24_panel(s, width);  out.append("")
    out += pie_panel(s, width);       out.append("")
    out += week_panel(s, width);      out.append("")
    out += sparkline_panel(s, width); out.append("")
    out += top_repos_panel(s, width)
    return out


def _join_split(left: list[str], right: list[str], leftw: int, height: int) -> list[str]:
    """Place `left` column (padded to leftw) beside `right`, over `height` rows."""
    out = []
    for i in range(height):
        l = left[i] if i < len(left) else ""
        r = right[i] if i < len(right) else ""
        out.append(f"{l}{_ljust_ansi(l, leftw)} {r}")
    return out


# ── screen / render loop ────────────────────────────────────────────────────────
ALT_ON, ALT_OFF   = "\x1b[?1049h", "\x1b[?1049l"
CUR_OFF, CUR_ON   = "\x1b[?25l", "\x1b[?25h"
HOME, CLEAR       = "\x1b[H", "\x1b[2J"


def frame(stats: Stats | None, logs: list[str], err: str | None,
          push_paths: list[str], log_path: str, cols: int, rows: int,
          split_cols: int, view: "LogView | None" = None,
          repos: list[dict] | None = None, repos_view: "LogView | None" = None,
          focus: str = "logs") -> str:
    """Compose one full-screen frame.

    Wide terminal ("maximized")  → dashboard + a scrollable watched-repos list on
    the left half, live logs on the right. Narrow ("half window") → logs only.
    Tab moves focus between the logs pane and the repos list.
    """
    if deepdive.UI.view != "home":
        return deepdive.render(stats, [_recolour(l) for l in logs], err, log_path,
                               cols, rows, repos)

    height = max(3, rows)
    body_h = height - 2                      # title line + footer line
    lines: list[str] = []

    # ── title bar ─────────────────────────────────────────────────────────────
    now = datetime.now().strftime("%a %d %b · %H:%M:%S")
    # on a dark desktop (themes 3/4) muted text and accents would vanish
    desk = _theme_key in ("3", "4")
    head_col, dim_col = ("", "") if desk else (TITLE, GREY)
    title = pad([seg("  GitHub AutoPush", head_col + _BOLD),
                 seg(f"  /  Analytics     {theme_label()}", dim_col)],
                max(0, cols - len(now) - 2)) + [seg(now + "  ", dim_col)]
    lines.append(render(_truncate(title, cols)))

    split = (stats is not None and stats.total > 0
             and cols >= split_cols and body_h >= 14)
    has_repos = bool(repos)

    if err:
        lines += [render([seg("  ⚠ " + err, AMBER + _BOLD)])] + [""] * (body_h - 1)
        mode = "error"
    elif split:
        leftw   = min(56, max(44, cols // 2))
        rightw  = cols - leftw - 1
        if has_repos:
            # bottom of the left column becomes a scrollable "Watched repos" list
            repos_h    = min(len(repos) + 2, max(6, body_h // 3), body_h - 8)
            analytics  = dashboard_column(stats, leftw)[:body_h - repos_h]
            analytics += [""] * (body_h - repos_h - len(analytics))
            left       = analytics + list_box(
                f"Watched repos · {len(repos)}", watched_repos_lines(repos, stats),
                leftw, repos_h, repos_view, focused=(focus == "repos"))
        else:
            left = dashboard_column(stats, leftw)[:body_h]
        right   = log_box(logs, rightw, body_h, view=view, focused=(focus == "logs"))
        lines  += _join_split(left, right, leftw, body_h)
        mode = "split"
    else:
        # logs-only (half window) — full-width log pane
        lines += log_box(logs, cols, body_h, view=view, focused=True,
                         note="  waiting for watcher.log … (run auto_git_push.py)")
        mode = "logs"

    # ── footer ────────────────────────────────────────────────────────────────
    focus_view = repos_view if (focus == "repos" and has_repos) else view
    scrolled   = focus_view is not None and focus_view.scroll > 0
    if mode == "split" and has_repos:
        tabhint = "Tab: " + ("[repos]" if focus == "repos" else "[logs]")
        hint = f"↑↓ scroll · {tabhint} · G {'top' if focus=='repos' else 'live'} · q quit"
    elif scrolled:
        hint = "↑↓/PgUp/PgDn scroll · G live · q quit"
    elif mode == "logs" and stats is not None and stats.total:
        hint = f"logs only · widen to ≥{split_cols} cols for the dashboard"
    elif mode == "split":
        hint = f"↑↓ scroll logs · {os.path.basename(log_path)}"
    else:
        hint = " + ".join(os.path.basename(p) for p in push_paths)
    live = [seg("↕ scrolled", AMBER)] if scrolled else [seg("● live", GREEN)]
    if desk and not scrolled:
        live = [seg("● live")]
    footer = ([seg("  q", _BOLD), seg(" quit   ", dim_col)] + live
              + [seg("  V deep dive · 1–8 theme · C color", dim_col), seg(f"  {hint}", dim_col)])
    lines.append(render(pad(_truncate(footer, cols), cols)))

    lines = lines[:height]
    while len(lines) < height:
        lines.append("")
    # pad each line so stale characters from prior frames are wiped
    body = "\r\n".join(f"{_screen}{l.replace(_R, _R + _screen)}\x1b[K" for l in lines)
    return HOME + body + "\x1b[J" + _R


deepdive.attach(sys.modules[__name__])


def run(paths: list[str], log_path: str, interval: float, split_cols: int,
        config_path: str = "repos_config.csv") -> int:
    if not any(os.path.exists(p) for p in paths):
        print(f"push log not found: {', '.join(paths)}", file=sys.stderr)
        return 1
    multilog = MultiLog(paths)

    stdin_tty = sys.stdin.isatty()
    old_term = None
    if stdin_tty:
        try:
            old_term = termios.tcgetattr(sys.stdin)
            tty.setcbreak(sys.stdin.fileno())
        except (termios.error, ValueError):
            old_term = None

    out = sys.stdout
    out.write(ALT_ON + CUR_OFF + CLEAR)
    out.flush()

    repos_mtime = -1.0
    log_rows: list[dict] | None = None       # cached parse (note: `rows` below is the terminal height)
    stats: Stats | None = None
    logs: list[str] = []
    err: str | None = None
    repos: list[dict] = load_repos(config_path)
    view, repos_view = LogView(), LogView()
    focus = "logs"

    def cleanup(*_):
        out.write(CUR_ON + ALT_OFF)
        out.flush()
        if old_term is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_term)

    signal.signal(signal.SIGTERM, lambda *_: (cleanup(), sys.exit(0)))

    try:
        while True:
            merged, poll_err = multilog.poll()   # re-parses only files that changed
            if merged is not None:
                log_rows = merged
            err = poll_err
            # rebuild Stats every tick (≈2ms with cached timestamps) so the
            # time-windowed metrics — Today / Last 24h / per-day — stay live
            # instead of freezing until the next commit lands.
            if log_rows is not None:
                stats = Stats(log_rows)
            try:                                    # hot-reload the watched-repos list
                rm = os.path.getmtime(config_path)
                if rm != repos_mtime:
                    repos, repos_mtime = load_repos(config_path), rm
            except OSError:
                pass

            logs = tail_log(log_path)
            cols, rows = shutil.get_terminal_size((80, 24))
            out.write(frame(stats, logs, err, paths, log_path, cols, rows, split_cols,
                            view, repos, repos_view, focus))
            out.flush()

            # wait `interval`, but wake early if a key is pressed
            if stdin_tty:
                r, _, _ = select.select([sys.stdin], [], [], interval)
                if r:
                    data = os.read(sys.stdin.fileno(), 64)
                    focus, quit_asked = handle_keys(data, view, repos_view, focus,
                                                    max(1, rows - 4))
                    if quit_asked or b"\x03" in data:                # q / Ctrl-C
                        break
            else:
                import time
                time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Live split-screen analytics dashboard + log tail")
    ap.add_argument("--log", nargs="+",
                    default=["push_log_mac.csv", "push_log_linux.csv"],
                    help="path(s) to push_log.csv — pass multiple to merge stats "
                         "across machines, e.g. --log push_log_linux.csv push_log_mac.csv "
                         "(default: the per-machine logs; push_log.csv is the "
                         "frozen pre-split archive)")
    ap.add_argument("--watcher-log", default=f"watcher_{_MACHINE}.log",
                    help="path to the watcher's log file "
                         f"(default: ./watcher_{_MACHINE}.log)")
    ap.add_argument("--interval", type=float, default=1.5, help="refresh seconds (default: 1.5)")
    ap.add_argument("--split-cols", type=int, default=120,
                    help="min terminal width to show the dashboard beside the logs; "
                         "narrower than this shows logs only (default: 120)")
    ap.add_argument("--theme", choices=THEME_CHOICES, default=None,
                    help="1–8 PULSE theme, or classic auto/dark/light "
                         "(default: the last one picked, else 6, CRT)")
    ap.add_argument("--config", default="repos_config.csv",
                    help="watched-repos config for the repo list (default: ./repos_config.csv)")
    args = ap.parse_args()
    apply_theme(args.theme or saved_theme())
    return run(args.log, args.watcher_log, max(0.2, args.interval), args.split_cols,
               args.config)


if __name__ == "__main__":
    sys.exit(main())
