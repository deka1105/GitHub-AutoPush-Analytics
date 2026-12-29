#!/usr/bin/env python3
"""
Auto Git Pusher  v4
-------------------
• Watches every local directory listed in a CSV config file
• Auto-detects CSV changes and starts monitoring new directories on-the-fly
• Commits + pushes changed files to the linked GitHub repo
• Logs every push event to push_log.csv for analytics
• Detailed rotating file logging to watcher.log
• Auto-resolves rebase conflicts on append-only files (push_log.csv etc.)
• Live panel pinned to the terminal's top-right showing pushes per day (7 days)

CSV config format  (repos_config.csv):
    local_path, repo_url, repo_name

Push log format  (push_log.csv)  — written automatically:
    timestamp, repo_name, repo_url, file_changed, event_type, status, message

Usage:
    python auto_git_push.py --csv repos_config.csv
    python auto_git_push.py --csv repos_config.csv --log push_log.csv --logfile watcher.log
"""

import os
import sys
import csv
import time
import argparse
import logging
import logging.handlers
import threading
import subprocess
import shutil
import select
import signal
try:
    import termios
    import tty
except ImportError:                 # non-POSIX — scrolling keys simply unavailable
    termios = tty = None
from collections import deque
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from datetime import datetime, timedelta
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# Optional: the split-screen renderer (dashboard.py, same directory). When
# present and the console is a TTY, the watcher paints a live analytics
# dashboard beside the logs. If it can't be imported we silently fall back to
# the classic scrolling logs + small top-right stats panel.
try:
    import dashboard as _dash
except Exception:       # pragma: no cover — any import failure ⇒ classic UI
    _dash = None


# ══════════════════════════════════════════════════════════════════════════════
# Logging setup — console + rotating file
# ══════════════════════════════════════════════════════════════════════════════

LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"   # console and file both show full date+time
LOG_FILE_FORMAT = "%(asctime)s [%(levelname)-8s] %(message)s"
LOG_FILE_DATE   = "%Y-%m-%d %H:%M:%S"

# ── ANSI colour palette ───────────────────────────────────────────────────────
_R = "[0m"          # reset
_BOLD = "[1m"
_DIM  = "[2m"

_LEVEL_COLOURS = {
    "DEBUG"   : "[38;5;244m",   # mid grey
    "INFO"    : "[38;5;33m",    # blue
    "WARNING" : "[38;5;208m",   # orange (failed)
    "ERROR"   : "[38;5;197m",   # pink-red (error)
    "CRITICAL": "[48;5;197m[97m",  # pink-red bg, white text
}

_REPO_COLOUR = "[38;5;141m"   # soft purple for [RepoName]
_TIME_COLOUR = "[38;5;246m"   # mid grey for timestamp
_MSG_COLOURS = {
    "✓"   : "[38;5;33m",    # blue — success
    "Push": "[38;5;39m",    # blue
    "Comm": "[38;5;38m",    # blue — committing
    "Stag": "[38;5;246m",   # grey — staging
    "Pull": "[38;5;37m",    # teal — pulling
    "Noth": "[38;5;244m",   # grey — nothing to commit
    "CREA": "[38;5;33m",    # blue — file created
    "MODI": "[38;5;39m",    # blue — file modified
    "DELE": "[38;5;197m",   # pink-red — file deleted
    "MOVE": "[38;5;208m",   # orange — file moved
}

import re as _re
import platform
# Each machine writes its own log files. Two machines appending to one tracked
# file conflict on every concurrent write, which is what produced the
# unresolved conflict markers in push_log.csv.
_MACHINE = {"Darwin": "mac", "Linux": "linux"}.get(platform.system(),
                                                   platform.system().lower())
DEFAULT_PUSH_LOG    = f"push_log_{_MACHINE}.csv"
DEFAULT_WATCHER_LOG = f"watcher_{_MACHINE}.log"

# Shared log filenames retired by the per-machine split. Kept for history only.
RETIRED_PUSH_LOGS = {"push_log.csv"}
_REPO_PAT = _re.compile(r"^\[([^\]]+)\]\s*(.*)")


class ColourFormatter(logging.Formatter):
    """
    Console formatter:
        YYYY-MM-DD HH:MM:SS  LEVEL  [RepoName]  message text
    Each part has its own colour. Message text is coloured by keyword.
    File/plain formatter stays plain (no ANSI codes).
    """
    def format(self, record: logging.LogRecord) -> str:
        ts    = self.formatTime(record, LOG_DATE_FORMAT)
        level = record.levelname
        lc    = _LEVEL_COLOURS.get(level, "")
        level_tag = f"{lc}{_BOLD}{'▶' if level == 'INFO' else '⚠' if level == 'WARNING' else '✖' if level == 'ERROR' else '●'} {level:<8}{_R}"

        msg   = record.getMessage()

        # Pre-rendered colour art (the startup repo pie): console gets the
        # coloured version with no timestamp prefix, so it fits the ~60-column
        # split-screen log pane without wrapping. The log file keeps the plain
        # message with its usual prefix.
        ansi = getattr(record, "ansi", None)
        if ansi is not None:
            return f"  {ansi}{_R}"

        # Separate [RepoName] from the rest
        m = _REPO_PAT.match(msg)
        if m:
            repo, body = m.group(1), m.group(2)
            repo_part  = f"{_REPO_COLOUR}{_BOLD}[{repo}]{_R}"
        else:
            repo_part  = ""
            body       = msg

        # Colour the message body by leading keyword
        body_colour = _R
        for kw, colour in _MSG_COLOURS.items():
            if body.startswith(kw):
                body_colour = colour
                break

        # Shade the timestamp by the record's age: today darkest → older lighter
        age = (datetime.now().date() - datetime.fromtimestamp(record.created).date()).days
        ts_colour = _DAY_SHADES[min(max(age, 0), len(_DAY_SHADES) - 1)]
        time_part = f"{ts_colour}{ts}{_R}"
        body_part = f"{body_colour}{body}{_R}"

        if repo_part:
            return f"{time_part}  {level_tag}  {repo_part}  {body_part}"
        return f"{time_part}  {level_tag}  {body_part}"


class GitSafeFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating log file that keeps working when git replaces it.

    The log is tracked in a repo this script pushes. `git stash` and
    `pull --autostash` swap the file for a new one, and a plain handler goes on
    writing to the old, deleted copy. So the file is reopened whenever it has
    been replaced.

    Lines are also held in memory while that repo is being pushed. Writing to
    the file between `git stash` and `git stash pop` makes the pop refuse, which
    would leave the user's own changes stuck in the stash.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._holds = 0
        self._held: list = []

    def emit(self, record):
        if self._holds:
            self._held.append(record)
            return
        try:
            self._reopen_if_replaced()
        except OSError:
            self.handleError(record)
        super().emit(record)

    def _reopen_if_replaced(self):
        if self.stream is None:
            return
        try:
            if os.path.samestat(os.stat(self.baseFilename),
                                os.fstat(self.stream.fileno())):
                return
        except FileNotFoundError:
            pass
        self.stream.close()
        self.stream = self._open()

    def is_inside(self, folder: str) -> bool:
        return os.path.realpath(self.baseFilename).startswith(
            os.path.realpath(folder) + os.sep)

    @contextmanager
    def hold(self):
        with self.lock:
            self._holds += 1
        try:
            yield
        finally:
            with self.lock:
                self._holds -= 1
                if not self._holds:
                    held, self._held = self._held, []
                    for record in held:
                        self.emit(record)


def hold_log_file(git_job):
    """Hold the log file's lines while git_job works on the repo it lives in."""
    @wraps(git_job)
    def wrapper(local_path, *args, **kwargs):
        for h in logging.getLogger().handlers:
            if isinstance(h, GitSafeFileHandler) and h.is_inside(local_path):
                with h.hold():
                    return git_job(local_path, *args, **kwargs)
        return git_job(local_path, *args, **kwargs)
    return wrapper


def setup_logging(logfile: str = "watcher.log", console=None) -> logging.Logger:
    """
    Configure root logger:
      Console  → INFO+,  coloured, time-only timestamp
      Log file → DEBUG+, plain,    full date+time timestamp, rotating 5 MB × 3

    `console`, when given, replaces the default scrolling console handler — the
    LiveUI passes its buffering handler here so log lines feed the split-screen
    renderer instead of being printed directly.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    # Console — coloured, with live stats panel repaint (or the LiveUI buffer)
    ch = console if console is not None else PanelStreamHandler()
    ch.setLevel(logging.INFO)
    if console is None:
        ch.setFormatter(ColourFormatter(datefmt=LOG_DATE_FORMAT))
    root.addHandler(ch)

    # Rotating file — plain text, full timestamps
    fh = GitSafeFileHandler(
        logfile, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(LOG_FILE_FORMAT, datefmt=LOG_FILE_DATE))
    root.addHandler(fh)

    # watchdog logs every raw file event at DEBUG. The log file lives in a
    # watched folder, so each line written would trigger the next one, forever.
    logging.getLogger("watchdog").setLevel(logging.INFO)

    return logging.getLogger(__name__)


log: logging.Logger = logging.getLogger(__name__)  # replaced in main()

PUSH_LOG_LOCK = threading.Lock()


# ══════════════════════════════════════════════════════════════════════════════
# Push CSV log helpers
# ══════════════════════════════════════════════════════════════════════════════

PUSH_LOG_HEADERS = [
    "timestamp", "repo_name", "repo_url",
    "file_changed", "event_type", "status", "message"
]


def flatten_msg(text: str) -> str:
    """Collapse real newlines into literal \\n so the CSV stays single-line."""
    if not text:
        return ""
    return "\\n".join(line.rstrip() for line in text.splitlines())


def _repair_push_log_header(log_path: str):
    """Put the header row back if it is missing.

    Every reader uses csv.DictReader, which takes the first line as the column
    names. Without a header it silently counts zero pushes.
    """
    with open(log_path, encoding="utf-8", newline="") as f:
        if f.readline().startswith(PUSH_LOG_HEADERS[0] + ","):
            return
        f.seek(0)
        # Write a full copy, then swap it in, so a crash can't truncate the log.
        tmp = log_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as out:
            out.write(",".join(PUSH_LOG_HEADERS) + "\n")
            shutil.copyfileobj(f, out)
            out.flush()
            os.fsync(out.fileno())
    shutil.copymode(log_path, tmp)
    os.replace(tmp, log_path)
    log.warning(f"Push log had no header row; restored it: {log_path}")


def init_push_log(log_path: str):
    """Create push_log.csv with headers if it does not exist, or restore them."""
    if os.path.exists(log_path):
        _repair_push_log_header(log_path)
    else:
        with open(log_path, "w", newline="") as f:
            # lineterminator="\n": csv defaults to \r\n, which git then silently
            # normalises to LF on commit. Writing LF directly keeps the working
            # copy and the committed blob byte-identical.
            writer = csv.DictWriter(f, fieldnames=PUSH_LOG_HEADERS,
                                    lineterminator="\n")
            writer.writeheader()
        log.info(f"Push log created: {log_path}")


def write_push_log(log_path: str, **fields):
    """
    Append one row to push_log.csv (thread-safe).
    The message field always ends with --END-- as a sentinel so the HTML
    dashboard knows where the message text finishes.
    """
    row = {h: fields.get(h, "") for h in PUSH_LOG_HEADERS}
    row["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = row.get("message", "") or ""
    msg = flatten_msg(msg)
    msg = msg.rstrip().removesuffix("--END--").rstrip()
    row["message"] = f"{msg} --END--" if msg else "--END--"
    with PUSH_LOG_LOCK:
        with open(log_path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=PUSH_LOG_HEADERS,
                                    lineterminator="\n")
            writer.writerow(row)
    if STATS_PANEL is not None:
        STATS_PANEL.invalidate()
    log.debug(f"Push log written: status={row['status']} file={row['file_changed']}")


def commits_last_7_days(log_path: str) -> int:
    """Count successful pushes recorded in push_log.csv over the past 7 days."""
    cutoff = datetime.now() - timedelta(days=7)
    count = 0
    try:
        with PUSH_LOG_LOCK:
            with open(log_path, newline="") as f:
                for row in csv.DictReader(f):
                    if (row.get("status") or "").strip() != "success":
                        continue
                    try:
                        ts = datetime.strptime(
                            (row.get("timestamp") or "").strip(), "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        continue
                    if ts >= cutoff:
                        count += 1
    except OSError as exc:
        log.debug(f"Could not read push log for 7-day stat: {exc}")
    return count


def log_weekly_commits(log_path: str):
    log.info(f"📊 Commits pushed in past 7 days: {commits_last_7_days(log_path)}")


def commits_per_day_last_7(log_path: str) -> dict:
    """Successful pushes per calendar day for the past 7 days (oldest first)."""
    today = datetime.now().date()
    counts = {today - timedelta(days=i): 0 for i in range(6, -1, -1)}
    try:
        with PUSH_LOG_LOCK:
            with open(log_path, newline="") as f:
                for row in csv.DictReader(f):
                    if (row.get("status") or "").strip() != "success":
                        continue
                    try:
                        ts = datetime.strptime(
                            (row.get("timestamp") or "").strip(), "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        continue
                    d = ts.date()
                    if d in counts:
                        counts[d] += 1
    except OSError:
        pass  # keep zeros; may run inside a log-handler emit, so don't log here
    return counts


# ══════════════════════════════════════════════════════════════════════════════
# Live stats panel — per-day push counts pinned to the terminal's top-right
# ══════════════════════════════════════════════════════════════════════════════

# Shades for log-line timestamps: darkest green for lines logged today,
# progressively lighter the older the line's date is. Index = days ago.
_DAY_SHADES = [
    "[38;5;45m",    # today      — bright blue
    "[38;5;39m",
    "[38;5;38m",
    "[38;5;33m",
    "[38;5;32m",
    "[38;5;66m",
    "[38;5;244m",   # 6 days ago — grey
]


class StatsPanel:
    """
    Repaints a small box in the top-right corner of the terminal after every
    console log line (and periodically from the main loop), showing successful
    pushes per day over the past 7 days. No-op when the stream isn't a TTY.
    """
    WIDTH     = 30            # total box width incl. borders
    BAR_WIDTH = 10
    CACHE_TTL = 60            # seconds between push_log.csv re-reads
    MIN_COLS  = WIDTH + 50    # skip drawing on terminals too narrow to share

    def __init__(self, push_log_path: str):
        self.push_log_path = push_log_path
        self._cache        = None
        self._cache_time   = 0.0
        self._draw_lock    = threading.Lock()

    def invalidate(self):
        """Force a CSV re-read on the next draw (called after each push)."""
        self._cache_time = 0.0

    def _counts(self) -> dict:
        now = time.time()
        if self._cache is None or now - self._cache_time > self.CACHE_TTL:
            self._cache      = commits_per_day_last_7(self.push_log_path)
            self._cache_time = now
        return self._cache

    def _render(self) -> list:
        counts = self._counts()
        inner  = self.WIDTH - 2
        total  = sum(counts.values())
        peak   = max(counts.values()) or 1
        today  = datetime.now().date()

        border = _LEVEL_COLOURS["DEBUG"]
        lines  = [f"{border}┌{' Pushes · last 7 days '.center(inner, '─')}┐{_R}"]
        for d, n in counts.items():
            bar  = "▇" * (max(1, round(n / peak * self.BAR_WIDTH)) if n else 0)
            text = f" {d.strftime('%a %d')} {bar:<{self.BAR_WIDTH}} {n:>4} ".ljust(inner)[:inner]
            if d == today:
                body = f"{_MSG_COLOURS['✓']}{_BOLD}{text}{_R}"
            elif n == 0:
                body = f"{border}{text}{_R}"
            else:
                body = f"{_TIME_COLOUR}{text}{_R}"
            lines.append(f"{border}│{_R}{body}{border}│{_R}")
        lines.append(f"{border}├{'─' * inner}┤{_R}")
        total_text = f" Total {total:>{inner - 8}} "
        lines.append(f"{border}│{_R}{_BOLD}{total_text}{_R}{border}│{_R}")
        lines.append(f"{border}└{'─' * inner}┘{_R}")
        return lines

    def draw(self, stream=None):
        stream = stream or sys.stderr
        try:
            if not stream.isatty():
                return
            cols = shutil.get_terminal_size().columns
        except (OSError, ValueError, AttributeError):
            return
        if cols < self.MIN_COLS:
            return
        left = cols - self.WIDTH + 1
        with self._draw_lock:
            out = ["\x1b7"]                               # save cursor
            for i, line in enumerate(self._render(), start=1):
                out.append(f"\x1b[{i};{left}H{line}")     # paint row i at right edge
            out.append("\x1b8")                           # restore cursor
            try:
                stream.write("".join(out))
                stream.flush()
            except (OSError, ValueError):
                pass


STATS_PANEL = None   # set in AutoGitPusher.start(); None until then


class PanelStreamHandler(logging.StreamHandler):
    """Console handler that repaints the stats panel after each log line."""
    def emit(self, record):
        super().emit(record)
        if STATS_PANEL is not None:
            STATS_PANEL.draw(self.stream)


# ══════════════════════════════════════════════════════════════════════════════
# Live split-screen UI — dashboard (left) + logs (right), driven by dashboard.py
# ══════════════════════════════════════════════════════════════════════════════

class _BufferHandler(logging.Handler):
    """Feeds INFO+ log records into the LiveUI's log buffer (never prints).

    Records are rendered with the same ColourFormatter the console uses, so the
    live log pane looks identical to the classic scrolling output — full
    timestamp, coloured level tag, purple [repo], keyword-coloured message.
    """
    def __init__(self, ui: "LiveUI"):
        super().__init__()
        self.ui = ui
        self.setFormatter(ColourFormatter(datefmt=LOG_DATE_FORMAT))

    def emit(self, record):
        try:
            self.ui.push_line(self.format(record))
        except Exception:       # logging must never raise
            pass


class LiveUI:
    """
    Full-screen renderer that repaints on its own thread:

      • terminal wide  (cols >= split_cols) → analytics dashboard on the LEFT
        half + live log tail on the RIGHT half
      • terminal narrow (cols <  split_cols) → logs only, full width

    All rendering is delegated to dashboard.py so the two stay in lockstep.
    Active only on a TTY with dashboard.py importable; otherwise inert and the
    watcher keeps its classic scrolling output.
    """
    def __init__(self, push_log_path: str, logfile: str, split_cols: int = 120,
                 interval: float = 0.5, config_path: str = "repos_config.csv"):
        self.push_log_path = push_log_path
        self.logfile       = logfile
        self.config_path   = config_path
        self.split_cols    = split_cols
        self.interval      = interval
        self._buf          = deque(maxlen=500)
        self._stop         = threading.Event()
        self._thread       = None
        self._out          = sys.stdout
        self._rows         = None
        self._stats        = None
        self._stats_mtime  = -1.0
        self._repos        = _dash.load_repos(config_path) if _dash else []
        self._repos_mtime  = -1.0
        self._view         = _dash.LogView() if _dash else None
        self._repos_view   = _dash.LogView() if _dash else None
        self._focus        = "logs"
        self._old_term     = None            # saved stdin tty state (for scroll keys)
        self._loading      = None            # startup progress for the loading card
        if _dash:
            _dash.deepdive.UI.in_flight = 0  # lets the deep dive show watcher health

    # -- startup "Loading repos" card ------------------------------------------
    def loading_update(self, counts: dict, done: int, total: int, current: str = ""):
        """Called by the loader before/after each repo; the render thread draws it."""
        self._loading = {"counts": dict(counts), "done": done, "total": total,
                         "current": current, "t0": (self._loading or {}).get("t0", time.time()),
                         "finished": None}

    def loading_finished(self):
        if self._loading:
            self._loading = dict(self._loading, finished=time.time(), current="")

    _CARD_LINGER = 8.0      # seconds the finished card stays up

    def _loading_card(self, cols: int, rows: int) -> str:
        """The card as absolute-positioned ANSI, top-right of the log pane."""
        st = self._loading
        if not st:
            return ""
        if st["finished"] and time.time() - st["finished"] > self._CARD_LINGER:
            self._loading = None
            return ""
        done, n, c = st["done"], st["total"], st["counts"]
        elapsed = (st["finished"] or time.time()) - st["t0"]
        mins, secs = divmod(int(elapsed), 60)
        took = f"{mins}m{secs:02d}s" if mins else f"{secs}s"
        key = (tuple(sorted(c.items())), done, bool(st["finished"]))
        if getattr(self, "_card_key", None) != key:     # the donut is the slow part
            self._card_key = key
            w = c.get("watching", 0)
            if st["finished"]:
                hdr = f"{_BOLD}{w} of {sum(c.values())} repos watching{_R}"
                lab = (f"{w}/{n}", "watching")
            else:
                hdr = f"{_BOLD}Setting up {done} of {n}{_R}"
                lab = (f"{done}/{n}", "loading")
            self._card_donut = render_repo_donut(c, label=lab, header=hdr)
        body = list(self._card_donut)

        # Cover the live-log pane exactly: in split view it starts right after
        # the dashboard column (same maths as dashboard.frame); otherwise sit
        # top-right at a fixed width.
        if cols >= self.split_cols:
            x0 = min(56, max(44, cols // 2)) + 2         # 1-based first column
        else:
            x0 = cols - 63
        W = cols - x0 - 1                                # inner width
        if W < 58 or rows < len(body) + 8:
            return ""
        base = (_dash._panel if _dash else "") or ""
        border = (getattr(_dash, "BORDER", "") or "") if _dash else ""
        pct = done / n if n else 1.0
        barw = W - 16
        fill = int(round(pct * barw))
        bar = (f"\x1b[38;5;42m{'█' * fill}{_R}\x1b[38;5;238m{'░' * (barw - fill)}{_R}"
               f"  {done:>3}/{n:<3} {pct * 100:3.0f}%")
        if st["finished"]:
            title = f" Repos loaded · {took} "
            foot = f"\x1b[38;5;42m✓{_R} done · the full log keeps rolling below"
        else:
            title = f" Loading repos · {took} "
            cur = st["current"]
            cur = cur if len(cur) <= W - 14 else cur[:W - 15] + "…"
            foot = f"\x1b[38;5;250m→ setting up{_R} {_BOLD}{cur}{_R}"
        body += ["", bar, foot]

        def vis(t):
            return len(_re.sub(r"\x1b\[[0-9;]*m", "", t))
        lines = [f"{border}┌─{title}{'─' * max(0, W - len(title) - 1)}┐{_R}"]
        for b in body:
            b = b.replace(_R, _R + base)
            lines.append(f"{border}│{_R}{base} {b}{' ' * max(0, W - 1 - vis(b))}{_R}{border}│{_R}")
        lines.append(f"{border}└{'─' * W}┘{_R}")
        return "".join(f"\x1b[{2 + i};{x0}H{base}{ln}{_R}" for i, ln in enumerate(lines))

    # -- logging bridge --------------------------------------------------------
    def handler(self) -> logging.Handler:
        h = _BufferHandler(self)
        h.setLevel(logging.INFO)
        return h

    def push_line(self, line: str):
        self._buf.append(line)

    # -- lifecycle -------------------------------------------------------------
    def active(self) -> bool:
        return _dash is not None and self._out.isatty()

    def _stdin_scrolls(self) -> bool:
        return termios is not None and sys.stdin.isatty()

    def start(self) -> bool:
        if not self.active():
            return False
        self._out.write("\x1b[?1049h\x1b[?25l\x1b[2J")   # alt screen, hide cursor, clear
        self._out.flush()
        if self._stdin_scrolls():                        # cbreak so arrow keys scroll logs
            try:
                self._old_term = termios.tcgetattr(sys.stdin)
                tty.setcbreak(sys.stdin.fileno())         # leaves ISIG on, so Ctrl-C still quits
            except (termios.error, ValueError):
                self._old_term = None
        self._thread = threading.Thread(target=self._loop, name="LiveUI", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self._old_term is not None:
            try:
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self._old_term)
            except (termios.error, ValueError):
                pass
        try:
            self._out.write("\x1b[?25h\x1b[?1049l")       # show cursor, leave alt screen
            self._out.flush()
        except (OSError, ValueError):
            pass

    # -- render loop -----------------------------------------------------------
    def _current_stats(self):
        try:
            mtime = os.path.getmtime(self.push_log_path)
            if mtime != self._stats_mtime:          # re-parse only when it changes
                self._rows = _dash.load(self.push_log_path)
                self._stats_mtime = mtime
        except (OSError, csv.Error):
            pass
        # rebuild Stats every tick (≈2ms with cached timestamps) so Today /
        # Last 24h / per-day slide with the wall clock, not just when a push lands.
        if self._rows is not None:
            self._stats = _dash.Stats(self._rows)
        return self._stats

    def _current_repos(self):
        try:                                    # hot-reload the watched-repos list
            mtime = os.path.getmtime(self.config_path)
            if mtime != self._repos_mtime:
                self._repos = _dash.load_repos(self.config_path)
                self._repos_mtime = mtime
        except OSError:
            pass
        return self._repos

    def _loop(self):
        scrolls = self._stdin_scrolls()
        while not self._stop.is_set():
            try:
                stats = self._current_stats()
                repos = self._current_repos()
                logs  = list(self._buf)
                cols, rows = shutil.get_terminal_size((80, 24))
                out = _dash.frame(
                    stats, logs, None, self.push_log_path, self.logfile,
                    cols, rows, self.split_cols, self._view,
                    repos, self._repos_view, self._focus)
                try:
                    out += self._loading_card(cols, rows)
                except Exception:
                    pass          # the card is decoration; never block the frame
                self._out.write(out)
                self._out.flush()
            except (OSError, ValueError):
                pass
            except Exception:
                pass          # a render glitch must never kill the watcher

            # pace the loop; wake early on a keypress to scroll the focused pane
            if scrolls:
                try:
                    r, _, _ = select.select([sys.stdin], [], [], self.interval)
                    if r:
                        data = os.read(sys.stdin.fileno(), 64)
                        # q is ignored here: only Ctrl-C stops the watcher
                        self._focus, _ = _dash.handle_keys(
                            data, self._view, self._repos_view, self._focus,
                            max(1, rows - 4))
                except (OSError, ValueError):
                    self._stop.wait(self.interval)
            else:
                self._stop.wait(self.interval)


# ══════════════════════════════════════════════════════════════════════════════
# Git helpers
# ══════════════════════════════════════════════════════════════════════════════

# Absolute path to git: subprocess only takes the posix_spawn() fast path when
# the executable has a directory component (no PATH search in posix_spawn).
GIT_BIN = shutil.which("git") or "git"

def run(cmd: list, cwd: str, strip: bool = True) -> tuple[int, str, str]:
    """
    Run a git command, log it at DEBUG level, return (code, stdout, stderr).

    strip=False returns stdout verbatim. Needed for `git status --porcelain`,
    whose first field is a single-character status that may itself be a space
    (" M path"). Stripping eats it and shifts every fixed offset into the
    path by one.
    """
    log.debug(f"  $ {' '.join(cmd)}  [cwd={cwd}]")
    # Never block on an interactive credential prompt. If git can't find a
    # credential helper / stored token it fails fast with a clear error that
    # we log, instead of hanging on "Username for 'https://github.com':".
    env = {k: v for k, v in os.environ.items() if not k.startswith("Malloc")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_ASKPASS", "")
    env.setdefault("SSH_ASKPASS", "")
    # Use `git -C <dir>` instead of cwd=, an absolute git path, and
    # close_fds=False so CPython spawns via posix_spawn() rather than fork().
    # fork() trips libmalloc's at-fork handler on recent macOS, which spams
    # "MallocStackLogging: can't turn off malloc stack logging" to the terminal.
    if cmd and cmd[0] == "git":
        cmd = [GIT_BIN, "-C", cwd] + cmd[1:]
        result = subprocess.run(cmd, capture_output=True, text=True, env=env,
                                close_fds=False)
    else:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                                env=env)
    if result.stdout.strip():
        log.debug(f"  stdout: {result.stdout.strip()[:400]}")
    if result.stderr.strip():
        log.debug(f"  stderr: {result.stderr.strip()[:400]}")
    out = result.stdout if not strip else result.stdout.strip()
    return result.returncode, out, result.stderr.strip()


# Files that are always append-only — rebase conflicts are resolved by keeping
# the local (ours) version rather than failing.
APPEND_ONLY_PATTERNS = {"push_log.csv", "push_log.csv.bak",
                        DEFAULT_PUSH_LOG, DEFAULT_PUSH_LOG + ".bak",
                        "push_log_mac.csv", "push_log_linux.csv"}

def is_append_only(filename: str) -> bool:
    return Path(filename).name in APPEND_ONLY_PATTERNS

# GitHub hard limit, and the margin we actually refuse at. Blocking a little
# under the limit leaves room for the ~1-2% a packfile can add over the raw
# blob size, so we never hand GitHub something it will reject at pre-receive.
GITHUB_MAX_BYTES = 100 * 1024 * 1024   # 100 MB - GitHub's hard limit
MAX_COMMIT_BYTES = 95  * 1024 * 1024   # 95 MB  - what the watcher refuses at


# Dirs never to commit (supplements .gitignore)
DEFAULT_IGNORE_DIRS = {
    "venv", ".venv", "env", ".env",
    "node_modules", "__pycache__",
    ".tox", "dist", "build",
    ".mypy_cache", ".pytest_cache",
}


def check_large_files(local_path: str, repo_name: str) -> list:
    """Return staged files exceeding GITHUB_MAX_BYTES."""
    # -z (NUL-separated) is required, not cosmetic. Plain --name-only QUOTES any
    # path with non-ASCII bytes: a macOS screen recording holds U+202F before
    # "PM", so git returned the literal 25-char-escaped string
    #     "Screen Recording ... 6.31.40\\342\\200\\257PM.mov"
    # os.path.isfile() on that is False, the size check was skipped, and a
    # 122 MB blob went into history and blocked every push for two days.
    _, files_out, _ = run(
        ["git", "-c", "core.quotepath=false",
         "diff", "--cached", "--name-only", "-z"], cwd=local_path)
    oversized = []
    for rel in files_out.split("\0"):
        if not rel:
            continue
        abs_path = os.path.join(local_path, rel)
        if not os.path.isfile(abs_path):
            # Staged deletion, or a path we still failed to decode. Say so —
            # silently skipping here is the exact bug described above.
            log.debug(f"[{repo_name}] staged path not statable, no size check: {rel!r}")
            continue
        size = os.path.getsize(abs_path)
        if size >= MAX_COMMIT_BYTES:
            mb = size / (1024 * 1024)
            log.warning(
                f"[{repo_name}] Oversized: {rel} ({mb:.1f} MB) — refusing at "
                f"{MAX_COMMIT_BYTES / 1024 / 1024:.0f} MB, GitHub rejects at 100 MB")
            oversized.append(rel)
    return oversized


def _gitignore_entry(rel: str) -> str:
    """
    Turn a repo-relative path into a .gitignore line that matches it literally.
    Anchored at the repo root, with glob metacharacters escaped, so a filename
    containing [ ] * ? # ! does not silently become a pattern.
    """
    return "/" + _re.sub(r"([*?\[\]!#\\ ])", r"\\\1", rel)


def unstage_and_ignore(local_path: str, repo_name: str, files: list):
    """Unstage oversized files and add them to .gitignore."""
    gitignore_path = os.path.join(local_path, ".gitignore")
    existing = set()
    if os.path.exists(gitignore_path):
        with open(gitignore_path) as f:
            existing = {ln.strip() for ln in f}
    new_entries = []
    for f in files:
        run(["git", "rm", "--cached", "--force", "--", f], cwd=local_path)
        log.info(f"[{repo_name}] Unstaged {f} from index")
        entry = _gitignore_entry(f)
        if entry not in existing and f not in existing:
            new_entries.append(entry)
    if new_entries:
        with open(gitignore_path, "a") as gi:
            gi.write("\n# Auto-added by watcher (too large for GitHub)\n")
            for entry in new_entries:
                gi.write(entry + "\n")
        run(["git", "add", ".gitignore"], cwd=local_path)
        log.info(f"[{repo_name}] Added to .gitignore: {new_entries}")


def ensure_gitignore(local_path: str, repo_name: str):
    """Ensure common junk dirs are in .gitignore."""
    gitignore_path = os.path.join(local_path, ".gitignore")
    existing_text  = ""
    if os.path.exists(gitignore_path):
        with open(gitignore_path) as f:
            existing_text = f.read()
    missing = [d for d in DEFAULT_IGNORE_DIRS if (d + "/") not in existing_text and d not in existing_text]
    if not missing:
        return
    with open(gitignore_path, "a") as gi:
        gi.write("\n# Auto-added by watcher\n")
        for d in missing:
            gi.write(f"{d}/\n")
    log.info(f"[{repo_name}] Updated .gitignore with: {missing}")
    run(["git", "add", ".gitignore"], cwd=local_path)



def is_auth_or_network_error(err: str) -> bool:
    """
    True if a git pull/push failure is due to authentication or connectivity,
    NOT a merge conflict. These need a stored token / network, not conflict
    resolution, so they should be reported honestly instead of as "conflicts".
    """
    e = err.lower()
    signals = (
        "could not read username",
        "terminal prompts disabled",
        "authentication failed",
        "invalid username or token",
        "password authentication is not supported",
        "permission denied",
        "could not resolve host",
        "could not resolve proxy",
        "connection timed out",
        "connection refused",
        "failed to connect",
        "does not appear to be a git repository",
        "repository not found",
    )
    return any(s in e for s in signals)


def resolve_rebase_conflict(local_path: str, repo_name: str) -> bool:
    """
    After a failed `git pull --rebase`, attempt to auto-resolve conflicts:
      - Append-only files (push_log.csv) → keep ours (local version)
      - All other conflicted files        → abort and report

    Returns True if conflict was fully resolved and rebase can continue.
    Returns False if conflict could not be auto-resolved (rebase is aborted).
    """
    # An interrupted run leaves .git/rebase-merge behind, and every later pull
    # then dies with "there is already a rebase-merge directory". That stuck
    # directory blocked CasaVault for ~30 hours across 41 identical failures,
    # so clear it before doing anything else.
    for d in ("rebase-merge", "rebase-apply"):
        stale = os.path.join(local_path, ".git", d)
        if not os.path.isdir(stale):
            continue
        log.warning(f"[{repo_name}] Stale .git/{d} from an interrupted rebase — clearing")
        run(["git", "rebase", "--abort"], cwd=local_path)
        if os.path.isdir(stale):
            shutil.rmtree(stale, ignore_errors=True)
            log.warning(f"[{repo_name}] Force-removed .git/{d}")

    # --diff-filter=U with -z: lists exactly the unmerged paths, NUL-separated
    # so non-ASCII names are not quoted (same trap as check_large_files).
    _, unmerged_out, _ = run(
        ["git", "-c", "core.quotepath=false",
         "diff", "--name-only", "--diff-filter=U", "-z"], cwd=local_path)
    conflicted = [f for f in unmerged_out.split("\0") if f]

    if not conflicted:
        log.warning(f"[{repo_name}] Rebase issue but no conflicted files found.")
        run(["git", "rebase", "--abort"], cwd=local_path)
        return False

    log.info(f"[{repo_name}] Conflicted files: {conflicted}")

    unresolvable = [f for f in conflicted if not is_append_only(f)]
    if unresolvable:
        log.error(
            f"[{repo_name}] Cannot auto-resolve conflicts in: {unresolvable}. "
            "Aborting rebase — resolve manually."
        )
        run(["git", "rebase", "--abort"], cwd=local_path)
        return False

    # All conflicts are in append-only files — keep ours
    for f in conflicted:
        log.info(f"[{repo_name}] Auto-resolving conflict in {f} → keeping local version")
        run(["git", "checkout", "--ours", f], cwd=local_path)
        run(["git", "add", f], cwd=local_path)

    code, _, err = run(
        ["git", "-c", "core.editor=true", "rebase", "--continue"],
        cwd=local_path
    )
    if code != 0:
        log.error(f"[{repo_name}] Rebase --continue failed: {err}")
        run(["git", "rebase", "--abort"], cwd=local_path)
        return False

    log.info(f"[{repo_name}] Rebase conflict auto-resolved successfully.")
    return True


def ensure_repo(local_path: str, repo_url: str, repo_name: str) -> bool:
    path = Path(local_path)
    path.mkdir(parents=True, exist_ok=True)

    if not (path / ".git").exists():
        contents = [p for p in path.iterdir() if p.name != ".git"]
        if not contents:
            log.info(f"[{repo_name}] Cloning {repo_url} → {local_path}")
            code, _, err = run(["git", "clone", repo_url, "."], cwd=local_path)
            if code != 0:
                log.error(f"[{repo_name}] Clone failed: {err}")
                return False
        else:
            log.info(f"[{repo_name}] Initialising existing directory as git repo")
            run(["git", "init"], cwd=local_path)
            run(["git", "remote", "add", "origin", repo_url], cwd=local_path)
            run(["git", "checkout", "-b", "main"], cwd=local_path)
    else:
        code, remote_url, _ = run(["git", "remote", "get-url", "origin"], cwd=local_path)
        if code != 0:
            run(["git", "remote", "add", "origin", repo_url], cwd=local_path)
        elif remote_url != repo_url:
            log.warning(
                f"[{repo_name}] Remote URL mismatch "
                f"(found {remote_url!r}, expected {repo_url!r}) — fixing"
            )
            run(["git", "remote", "set-url", "origin", repo_url], cwd=local_path)

    ensure_gitignore(local_path, repo_name)
    log.info(f"[{repo_name}] Repo ready at {local_path}")
    return True


# ══════════════════════════════════════════════════════════════════════════════
# Startup sync — push offline changes on watcher start
# ══════════════════════════════════════════════════════════════════════════════

@hold_log_file
def startup_sync(local_path: str, repo_name: str, repo_url: str, push_log_path: str):
    """
    Called once per repo when the watcher starts.
    Detects any files changed while the watcher was offline and pushes them.
    """
    log.info(f"[{repo_name}] Startup sync — checking for offline changes…")

    # A branch with no commits yet (freshly `git init`-ed, nothing pushed) can
    # be neither stashed nor rebased: `git stash` reports "You do not have the
    # initial commit yet" and `pull --rebase origin HEAD` dies with "Updating
    # an unborn branch with changes added to the index". Neither is a conflict,
    # so skip to the add/commit/push below, which makes the first commit and
    # creates the remote branch via `push --set-upstream`.
    unborn = run(["git", "rev-parse", "--verify", "HEAD"], cwd=local_path)[0] != 0

    ss_stashed = False
    if unborn:
        log.info(f"[{repo_name}] Startup sync: no commits yet — skipping pull, "
                 "creating the initial commit.")
    else:
        # A stash that errored out left the tree alone; only a real stash may
        # be popped, or the pop fails and logs a phantom problem.
        ss_code, ss_out, _ = run(["git", "stash", "--include-untracked"], cwd=local_path)
        ss_stashed = ss_code == 0 and "No local changes" not in ss_out
        if ss_stashed:
            log.debug(f"[{repo_name}] Startup: stashed working tree before pull")

    # -c diff.ignoreSubmodules=all → dirty nested repos (gitlinks) can't be
    # stashed and would otherwise fail rebase's clean-tree check forever.
    # --autostash → files written between our stash and the rebase (e.g. an
    # app appending to a log) get stashed by the rebase itself, closing the race.
    pull_code, pull_err = 0, ""
    if not unborn:
        pull_code, _, pull_err = run(
            ["git", "-c", "diff.ignoreSubmodules=all", "pull", "--rebase",
             "--autostash", "origin", "HEAD"], cwd=local_path
        )
    # A remote with no refs at all (repo created empty, never pushed to) makes
    # `pull origin HEAD` fail on the missing ref. There is nothing to rebase
    # onto, so carry on to the push instead of calling it a conflict.
    if pull_code != 0 and "couldn't find remote ref" in pull_err.lower():
        log.info(f"[{repo_name}] Remote has no branches yet — nothing to pull.")
        pull_code, pull_err = 0, ""
    if pull_code != 0:
        if is_auth_or_network_error(pull_err):
            if ss_stashed:
                run(["git", "stash", "pop"], cwd=local_path)
            log.error(
                f"[{repo_name}] Startup sync skipped — cannot reach remote "
                f"(auth/network): {pull_err}"
            )
            write_push_log(push_log_path, repo_name=repo_name, repo_url=repo_url,
                           file_changed="", event_type="startup-sync",
                           status="failed", message=f"auth/network error: {pull_err}")
            return
        log.warning(f"[{repo_name}] Startup pull --rebase issue: {pull_err}")
        if not resolve_rebase_conflict(local_path, repo_name):
            if ss_stashed:
                run(["git", "stash", "pop"], cwd=local_path)
            log.error(f"[{repo_name}] Startup sync aborted due to unresolvable conflict.")
            return

    if ss_stashed:
        pop_code, _, pop_err = run(["git", "stash", "pop"], cwd=local_path)
        if pop_code != 0:
            log.warning(f"[{repo_name}] Startup stash pop issue (non-fatal): {pop_err}")

    # -z, not line-based. Porcelain is "XY PATH" and the old code sliced line[3:],
    # but run() strips the whole stdout, so the FIRST line lost its leading space
    # and that slice ate the first character of its path: " M push_log.csv" came
    # back as "ush_log.csv". 21 commit messages carry a mangled name because of
    # it. -z also stops git quoting non-ASCII paths.
    _, status_out, _ = run(["git", "-c", "core.quotepath=false",
                            "status", "--porcelain", "-z"], cwd=local_path,
                           strip=False)
    if not status_out:
        log.info(f"[{repo_name}] Startup sync: nothing to push — already up to date.")
        return

    changed_files = []
    entries = [e for e in status_out.split("\0") if e]
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        # A rename/copy stores the destination in this entry and the ORIGINAL
        # path as the next NUL-separated field; consume it so it is not read as
        # a status entry of its own.
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1
        changed_files.append(path)

    log.info(f"[{repo_name}] Startup sync: {len(changed_files)} offline change(s) → {changed_files[:5]}")

    code, _, err = run(["git", "add", "-A"], cwd=local_path)
    if code != 0:
        log.error(f"[{repo_name}] Startup sync: git add failed: {err}")
        return

    # Nothing actually staged? This happens when the only changes live inside
    # nested/submodule repos (dirty content the parent can't stage) or when
    # everything is gitignored. Skip gracefully instead of failing the commit.
    _, cached_out, _ = run(["git", "diff", "--cached", "--name-only"], cwd=local_path)
    if not cached_out.strip():
        log.info(
            f"[{repo_name}] Startup sync: nothing staged after git add "
            "(changes may be inside submodules or gitignored) — skipping."
        )
        return

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if len(changed_files) <= 5:
        names   = ", ".join(Path(f).name for f in changed_files)
        subject = f"startup-sync: {names} [{ts}]"
        commit_msg = subject
    else:
        subject    = f"startup-sync: {len(changed_files)} offline changes [{ts}]"
        body       = "Files changed while watcher was offline:\n" + "\n".join(f"- {f}" for f in changed_files)
        commit_msg = f"{subject}\n\n{body}"

    code, _, err = run(["git", "commit", "-m", commit_msg], cwd=local_path)
    if code != 0:
        log.error(f"[{repo_name}] Startup sync commit failed: {err}")
        write_push_log(push_log_path, repo_name=repo_name, repo_url=repo_url,
                       file_changed=", ".join(changed_files[:5]),
                       event_type="startup-sync", status="error",
                       message=f"commit failed: {err}")
        return

    code, out, err = run(
        ["git", "push", "--set-upstream", "origin", "HEAD"], cwd=local_path
    )
    if code != 0:
        log.error(f"[{repo_name}] Startup sync push failed: {err}")
        write_push_log(push_log_path, repo_name=repo_name, repo_url=repo_url,
                       file_changed=", ".join(changed_files[:5]),
                       event_type="startup-sync", status="failed", message=err)
    else:
        log.info(f"[{repo_name}] Startup sync: pushed {len(changed_files)} change(s) ✓")
        write_push_log(push_log_path, repo_name=repo_name, repo_url=repo_url,
                       file_changed=", ".join(changed_files[:5]),
                       event_type="startup-sync", status="success", message=subject)


# ══════════════════════════════════════════════════════════════════════════════
# Smart commit message builder
# ══════════════════════════════════════════════════════════════════════════════

def build_commit_message(local_path: str, ts: str) -> str:
    """
    ≤ 5 staged files → list filenames in subject.
    > 5 staged files → count in subject, full list in body.
    """
    _, files_out, _ = run(
        ["git", "diff", "--cached", "--name-only"], cwd=local_path
    )
    staged = [f.strip() for f in files_out.splitlines() if f.strip()]

    if not staged:
        return f"auto-push: bulk update [{ts}]"
    if len(staged) <= 5:
        names = ", ".join(Path(f).name for f in staged)
        return f"auto-push: {names} [{ts}]"

    subject = f"auto-push: {len(staged)} files changed [{ts}]"
    body    = "Modified files:\n" + "\n".join(f"- {f}" for f in staged)
    return f"{subject}\n\n{body}"


# ══════════════════════════════════════════════════════════════════════════════
# Main push function
# ══════════════════════════════════════════════════════════════════════════════

@hold_log_file
def git_add_commit_push(
    local_path: str,
    repo_name: str,
    repo_url: str,
    push_log_path: str,
    changed_file: str = "",
    event_type: str = "modified",
):
    t0 = time.time()

    def _log(status: str, msg: str):
        elapsed = f"{time.time()-t0:.2f}s"
        log.info(f"[{repo_name}] Push result: {status} ({elapsed}) — {msg[:120]}")
        write_push_log(
            push_log_path, repo_name=repo_name, repo_url=repo_url,
            file_changed=changed_file, event_type=event_type,
            status=status, message=msg,
        )
        if status == "success":
            log_weekly_commits(push_log_path)

    # Stage
    log.debug(f"[{repo_name}] Staging all changes…")
    code, _, err = run(["git", "add", "-A"], cwd=local_path)
    if code != 0:
        log.error(f"[{repo_name}] git add failed: {err}")
        _log("error", f"git add failed: {err}")
        return

    # Nothing to commit?
    code, status_out, _ = run(["git", "status", "--porcelain"], cwd=local_path)
    if not status_out:
        log.info(f"[{repo_name}] Nothing to commit.")
        return

    # Reject oversized files before committing
    oversized = check_large_files(local_path, repo_name)
    if oversized:
        log.warning(f"[{repo_name}] Removing {len(oversized)} oversized file(s) from commit")
        unstage_and_ignore(local_path, repo_name, oversized)
        _, status_out2, _ = run(["git", "status", "--porcelain"], cwd=local_path)
        if not status_out2:
            log.info(f"[{repo_name}] Nothing left to commit after removing oversized files.")
            _log("skipped", f"oversized files removed: {', '.join(oversized)}")
            return

    # Verify something is actually staged before committing
    _, cached_out, _ = run(["git", "diff", "--cached", "--name-only"], cwd=local_path)
    if not cached_out.strip():
        log.info(f"[{repo_name}] Nothing staged after git add (files may be gitignored).")
        return

    # Build commit message
    ts  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = build_commit_message(local_path, ts)
    subject_line = msg.splitlines()[0]
    log.info(f"[{repo_name}] Committing: {subject_line}")

    code, out, err = run(["git", "commit", "-m", msg], cwd=local_path)
    if code != 0:
        reason = err.strip() or out.strip() or "unknown reason"
        log.error(f"[{repo_name}] git commit failed: {reason}")
        _log("error", f"git commit failed: {reason}")
        return

    # Stash any unstaged changes so pull --rebase has a clean working tree
    log.info(f"[{repo_name}] Pull --rebase before push…")
    _, stash_out, _ = run(["git", "stash", "--include-untracked"], cwd=local_path)
    stashed = "No local changes" not in stash_out
    if stashed:
        log.debug(f"[{repo_name}] Stashed working tree changes: {stash_out}")

    # -c diff.ignoreSubmodules=all → dirty nested repos (gitlinks) can't be
    # stashed and would otherwise fail rebase's clean-tree check forever.
    # --autostash → files written between our stash and the rebase (e.g. an
    # app appending to a log) get stashed by the rebase itself, closing the race.
    pull_code, _, pull_err = run(
        ["git", "-c", "diff.ignoreSubmodules=all", "pull", "--rebase",
         "--autostash", "origin", "HEAD"], cwd=local_path
    )
    # A remote with no refs at all (repo created empty, never pushed to) makes
    # `pull origin HEAD` fail on the missing ref. There is nothing to rebase
    # onto, so carry on to the push instead of calling it a conflict.
    if pull_code != 0 and "couldn't find remote ref" in pull_err.lower():
        log.info(f"[{repo_name}] Remote has no branches yet — nothing to pull.")
        pull_code, pull_err = 0, ""
    if pull_code != 0:
        if is_auth_or_network_error(pull_err):
            if stashed:
                run(["git", "stash", "pop"], cwd=local_path)
            log.error(f"[{repo_name}] Cannot reach remote (auth/network): {pull_err}")
            _log("failed", f"auth/network error: {pull_err}")
            return
        log.warning(f"[{repo_name}] pull --rebase issue: {pull_err}")
        resolved = resolve_rebase_conflict(local_path, repo_name)
        if not resolved:
            # Restore stash before giving up
            if stashed:
                run(["git", "stash", "pop"], cwd=local_path)
            log.error(f"[{repo_name}] Rebase not resolved — skipping push.")
            _log("failed", f"rebase conflict unresolved: {pull_err}")
            return

    # Restore stashed changes after successful rebase
    if stashed:
        pop_code, _, pop_err = run(["git", "stash", "pop"], cwd=local_path)
        if pop_code != 0:
            log.warning(f"[{repo_name}] Stash pop issue (non-fatal): {pop_err}")

    # Push
    log.info(f"[{repo_name}] Pushing to origin…")
    code, out, err = run(
        ["git", "push", "--set-upstream", "origin", "HEAD"], cwd=local_path
    )
    if code != 0:
        log.error(f"[{repo_name}] Push failed: {err}")
        _log("failed", err)
    else:
        elapsed = f"{time.time()-t0:.2f}s"
        log.info(f"[{repo_name}] ✓ Push successful in {elapsed}")
        _log("success", subject_line)


# ══════════════════════════════════════════════════════════════════════════════
# File-system watcher per repo
# ══════════════════════════════════════════════════════════════════════════════

class RepoEventHandler(FileSystemEventHandler):
    COOLDOWN = 5  # seconds

    def __init__(self, local_path, repo_name, repo_url, push_log_path,
                 watcher_log_path=DEFAULT_WATCHER_LOG):
        super().__init__()
        self.local_path = local_path
        self.repo_name  = repo_name
        self.repo_url   = repo_url
        self.push_log   = push_log_path
        self.watcher_log_name = os.path.basename(watcher_log_path)
        self._last_push = 0.0
        # Serialises pushes for THIS repo so two events can't run git add/commit
        # concurrently and collide on .git/index.lock.
        self._push_lock = threading.Lock()

    def _should_ignore(self, path: str) -> bool:
        ignore = {".git", "__pycache__", ".DS_Store", "Thumbs.db"}
        parts  = Path(path).parts
        if any(p in ignore for p in parts) or path.endswith((".tmp", ".swp", "~")):
            return True
        # The watcher writes its own push log + rotating logs into whichever repo
        # it lives in; those writes must never trigger a push, or the repo keeps
        # re-committing itself in a loop. Matched against the *actual* --log /
        # --logfile names (not a hardcoded "watcher.log") so custom filenames
        # (e.g. push_log_linux.csv / watcher_linux.log) are still excluded.
        # startswith() also covers the rotations: watcher_mac.log.3 etc.
        name = Path(path).name
        return (name == os.path.basename(self.push_log)
                or name.startswith(self.watcher_log_name))

    def _handle(self, event, event_type: str):
        if event.is_directory or self._should_ignore(event.src_path):
            return
        if time.time() - self._last_push < self.COOLDOWN:
            log.debug(f"[{self.repo_name}] Cooldown active, skipping {event.src_path}")
            return
        # Drop the event if a push for this repo is already in flight — the file
        # change is already covered by that push, and starting a second git
        # sequence now is exactly what caused the 'Unable to create index.lock'
        # errors.
        if not self._push_lock.acquire(blocking=False):
            log.debug(f"[{self.repo_name}] Push in progress, skipping {event.src_path}")
            return
        if _dash:
            _dash.deepdive.push_started()
        try:
            rel = os.path.relpath(event.src_path, self.local_path)
            log.info(f"[{self.repo_name}] {event_type.upper()}: {rel}")
            git_add_commit_push(
                self.local_path, self.repo_name, self.repo_url,
                self.push_log, changed_file=rel, event_type=event_type,
            )
        finally:
            # Start the cooldown when the push *finishes*, so the burst of events
            # it generated is coalesced instead of each launching another push.
            self._last_push = time.time()
            self._push_lock.release()
            if _dash:
                _dash.deepdive.push_finished()

    def on_created(self, e):  self._handle(e, "created")
    def on_modified(self, e): self._handle(e, "modified")
    def on_moved(self, e):    self._handle(e, "moved")
    def on_deleted(self, e):  self._handle(e, "deleted")


# ══════════════════════════════════════════════════════════════════════════════
# Shared watch roots — one FSEvents stream per parent folder, not per repo
# ══════════════════════════════════════════════════════════════════════════════
#
# macOS gives a process only ~460 FSEvents streams, and each stream also holds
# ~8 open handles on its parent folders (/, /System, /Users, ~ …). One stream
# per repo meant that past ~460 repos the extra ones were silently never
# watched ("Unhandled exception in FSEventsEmitter: Cannot start fsevents
# stream") and the process ran out of file handles ("Too many open files" on
# CSV reload). Repos are now grouped under a shared root two levels below
# home (e.g. ~/ClaudeCode/day29) and a router hands each event to its repo.

def watch_root(local_path: str) -> str:
    """The folder whose stream covers this repo: ~/<a>/<b> for deeper repos,
    otherwise the repo itself (never the home folder or anything above it)."""
    rp = os.path.realpath(local_path)
    home = os.path.realpath(os.path.expanduser("~"))
    if rp.startswith(home + os.sep):
        parts = os.path.relpath(rp, home).split(os.sep)
        if len(parts) > 2:
            return os.path.join(home, *parts[:2])
    return rp


class RepoRouter(FileSystemEventHandler):
    """Receives every event under one watch root and forwards it to the repo
    whose folder contains it (deepest match wins, so nested repos behave as
    they did with one watch each)."""
    def __init__(self):
        super().__init__()
        self._repos: list = []        # (real path, handler), longest path first

    def add(self, local_path: str, handler: FileSystemEventHandler):
        rp = os.path.realpath(local_path)
        # swap in a new list so the observer thread never sees it half-built
        self._repos = sorted(self._repos + [(rp, handler)], key=lambda t: -len(t[0]))

    def __len__(self):
        return len(self._repos)

    def _owner(self, path):
        path = os.fsdecode(path)
        for rp, h in self._repos:
            if path == rp or path.startswith(rp + os.sep):
                return h
        return None

    def dispatch(self, event):
        h = self._owner(event.src_path)
        if h is None and getattr(event, "dest_path", ""):
            h = self._owner(event.dest_path)          # moved into a repo
        if h is not None:
            h.dispatch(event)


# ══════════════════════════════════════════════════════════════════════════════
# CSV config watcher — hot-reload when config file changes
# ══════════════════════════════════════════════════════════════════════════════

class ConfigCSVHandler(FileSystemEventHandler):
    def __init__(self, csv_path, reload_callback):
        super().__init__()
        self._csv_path        = os.path.abspath(csv_path)
        self._reload_callback = reload_callback
        self._last_reload     = 0.0

    def _trigger(self, path: str):
        if os.path.abspath(path) != self._csv_path:
            return
        now = time.time()
        if now - self._last_reload < 2:
            return
        self._last_reload = now
        log.info("Config CSV changed — reloading…")
        self._reload_callback()

    def on_modified(self, event): self._trigger(event.src_path)
    def on_created(self, event):  self._trigger(event.src_path)
    # Atomic-write editors (incl. this repo's own Edit tooling) save by writing
    # a temp file then renaming it over the target — watchdog reports that as
    # a move, not a modify/create, so it must be handled here too or the
    # reload never fires and the CSV edit is silently ignored.
    def on_moved(self, event):    self._trigger(event.dest_path)


# ══════════════════════════════════════════════════════════════════════════════
# Startup summary: pie of loaded vs total repos
# ══════════════════════════════════════════════════════════════════════════════

# (key, label, colour, fallback glyph) in clockwise order from 12 o'clock
_PIE_SLICES = (
    ("watching",   "Watching",        "\x1b[38;5;42m",  "█"),
    ("failed",     "Setup failed",    "\x1b[38;5;203m", "▓"),
    ("duplicate",  "Duplicate path",  "\x1b[38;5;214m", "▒"),
    ("incomplete", "Incomplete row",  "\x1b[38;5;75m", "▚"),
    ("commented",  "Commented out",   "\x1b[38;5;244m", "░"),
    ("pending",    "Not loaded yet",  "\x1b[38;5;238m", "·"),
)


def render_repo_pie(counts: dict, radius: int = 4) -> list[tuple[str, str]]:
    """Pie chart + legend as (plain, coloured) line pairs.

    Cells are two characters wide so the circle looks round in a terminal.
    The plain version uses a different glyph per slice, so it still reads in
    the log file; the coloured one uses solid blocks.
    """
    import math
    slices = [(k, lab, col, g, counts.get(k, 0)) for k, lab, col, g in _PIE_SLICES]
    total = sum(n for *_, n in slices) or 1
    bounds, acc = [], 0
    for k, lab, col, g, n in slices:
        acc += n
        bounds.append(acc / total)

    rows = []
    for y in range(-radius, radius + 1):
        plain, ansi = [], []
        for x in range(-radius, radius + 1):
            if x * x + y * y > radius * radius + radius * 0.6:
                plain.append("  "); ansi.append("  ")
                continue
            # angle measured clockwise from 12 o'clock, as a fraction of a turn
            frac = (math.atan2(x, -y) / (2 * math.pi)) % 1.0
            i = next((j for j, b in enumerate(bounds) if frac < b), len(bounds) - 1)
            while slices[i][4] == 0:                 # never land on an empty slice
                i = (i + 1) % len(slices)
            _, _, col, g, _ = slices[i]
            plain.append(g * 2); ansi.append(f"{col}██{_R}")
        rows.append(["".join(plain), "".join(ansi)])

    # legend beside the pie, vertically centred
    w = counts.get("watching", 0)
    legend = [(f"{w} of {total} repos watching ({w * 100 // total}%)",
               f"{_BOLD}{w} of {total} repos watching{_R} ({w * 100 // total}%)"), ("", "")]
    for k, lab, col, g, n in slices:
        if n:
            legend.append((f"{g} {lab:<15}{n:>4}  {n * 100 / total:4.0f}%",
                           f"{col}█{_R} {lab:<15}{n:>4}  {n * 100 / total:4.0f}%"))
    top = max(0, (len(rows) - len(legend)) // 2)
    for j, (lp, la) in enumerate(legend):
        if top + j < len(rows):
            rows[top + j][0] += "   " + lp
            rows[top + j][1] += "   " + la
    return [(p.rstrip(), a) for p, a in rows]


# truecolour (shaded) and flat xterm-256 fallbacks per slice, same order as
# _PIE_SLICES. The 256 numbers avoid the ones dashboard.py re-themes in logs.
_DONUT_RGB = {"watching": (61, 220, 132), "failed": (255, 95, 109),
              "duplicate": (255, 169, 77), "incomplete": (77, 171, 247),
              "commented": (134, 142, 150), "pending": (52, 58, 66)}
_DONUT_256 = {"watching": 42, "failed": 203, "duplicate": 215,
              "incomplete": 75, "commented": 245, "pending": 237}


def render_repo_donut(counts: dict, radius: float = 11.0, label: tuple | None = None,
                      header: str | None = None) -> list[str]:
    """A shaded donut chart drawn with half-block pixels, legend on the right.

    Each terminal cell holds two square pixels (▀ = top in fg, bottom in bg),
    each pixel is supersampled 4×4 for smooth edges, slices are separated by a
    thin gap, and the watching count sits in the hole.
    """
    import math
    truecolor = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
    slices = [(k, n) for k, *_ in _PIE_SLICES if (n := counts.get(k, 0))]
    total = sum(n for _, n in slices) or 1
    # every non-empty slice gets at least a visible sliver; the legend keeps
    # the true numbers
    shares = [max(n / total, 0.06) if len(slices) > 1 else 1.0 for _, n in slices]
    starts, acc = [], 0.0
    for sh in shares:
        starts.append(acc); acc += sh / sum(shares)
    hole, gap = radius * 0.56, 0.6                  # hole radius, gap half-width (px)
    size = int(math.ceil(radius)) * 2                 # pixel rows (even: 2 per cell)
    width = size + 1                                  # odd, so 12 o'clock is one column
    cx, cy = width / 2, size / 2

    def slice_at(x, y):
        dx, dy = x - cx, y - cy
        d = math.hypot(dx, dy)
        if d > radius or d < hole:
            return None
        frac = (math.atan2(dx, -dy) / (2 * math.pi)) % 1.0
        i = max(j for j, st in enumerate(starts) if st <= frac) if frac >= starts[0] else 0
        if len(slices) > 1:                          # gap along each slice boundary
            for b in (starts[i], starts[(i + 1) % len(slices)]):
                a = b * 2 * math.pi
                if abs(dx * math.cos(a) + dy * math.sin(a)) < gap and \
                        dx * math.sin(a) - dy * math.cos(a) > 0:
                    return None
        return i

    def pixel(px, py):
        hits = {}
        for sx in range(4):
            for sy in range(4):
                i = slice_at(px + (sx + .5) / 4, py + (sy + .5) / 4)
                hits[i] = hits.get(i, 0) + 1
        filled = 16 - hits.get(None, 0)
        if filled < 9:
            return None
        if not truecolor:
            i = max((k for k in hits if k is not None), key=hits.get)
            return f"5;{_DONUT_256[slices[i][0]]}"
        r = g = b = 0.0
        for i, c in hits.items():
            if i is not None:
                cr, cg, cb = _DONUT_RGB[slices[i][0]]
                r += cr * c; g += cg * c; b += cb * c
        r, g, b = r / filled, g / filled, b / filled
        # light from the upper left, plus a rounded rim (darker at both edges)
        dx, dy = px + .5 - cx, py + .5 - cy
        d = math.hypot(dx, dy)
        mid, half = (radius + hole) / 2, (radius - hole) / 2
        shade = (1 - 0.16 * (dx * 0.55 + dy * 0.83) / radius) * (1 - 0.22 * ((d - mid) / half) ** 2)
        r, g, b = (max(0, min(255, int(v * shade))) for v in (r, g, b))
        return f"2;{r};{g};{b}"

    grid = [[pixel(x, y) for x in range(width)] for y in range(size)]
    rows = []
    for ty in range(size // 2):
        cells = []
        for x in range(width):
            top, bot = grid[2 * ty][x], grid[2 * ty + 1][x]
            if top and bot:
                cells.append(f"\x1b[38;{top}m\x1b[48;{bot}m▀{_R}")
            elif top:
                cells.append(f"\x1b[38;{top}m▀{_R}")
            elif bot:
                cells.append(f"\x1b[38;{bot}m▄{_R}")
            else:
                cells.append(" ")
        rows.append(cells)

    # label in the hole: "9/12" over "watching", only where the cells are empty
    w = counts.get("watching", 0)
    mid_row = size // 4
    lab_top, lab_bot = label or (f"{w}/{total}", "watching")
    for text, ty, style in ((lab_top, mid_row - 1, _BOLD), (lab_bot, mid_row, "\x1b[38;5;250m")):
        x0 = (width - len(text)) // 2
        if 0 <= ty < len(rows) and all(rows[ty][x] == " " for x in range(x0, x0 + len(text))):
            for j, ch in enumerate(text):
                rows[ty][x0 + j] = f"{style}{ch}{_R}"

    legend = [header if header is not None else
              f"{_BOLD}{w} of {total} repos watching{_R} ({w * 100 // total}%)", ""]
    for k, lab, *_ in _PIE_SLICES:
        n = counts.get(k, 0)
        if n:
            sw = (f"\x1b[38;2;{';'.join(map(str, _DONUT_RGB[k]))}m" if truecolor
                  else f"\x1b[38;5;{_DONUT_256[k]}m")
            legend.append(f"{sw}██{_R} {lab:<15}{n:>4}  {n * 100 / total:4.0f}%")
    top = max(0, (len(rows) - len(legend)) // 2)
    out = ["".join(r) for r in rows]
    for j, line in enumerate(legend):
        if top + j < len(out):
            out[top + j] += "   " + line
    return out


def log_repo_pie(counts: dict, secs: float):
    """Log the startup repo summary: a shaded donut on the console and the
    glyph pie in the log file, one record per line."""
    from itertools import zip_longest
    total = sum(counts.get(k, 0) for k, *_ in _PIE_SLICES)
    log.info(f"Repo summary: {counts.get('watching', 0)}/{total} watching, "
             f"set up in {secs:.1f}s")
    plain = [p for p, _ in render_repo_pie(counts)]
    for p, a in zip_longest(plain, render_repo_donut(counts), fillvalue=""):
        log.info(p, extra={"ansi": a})


# ══════════════════════════════════════════════════════════════════════════════
# CSV helpers
# ══════════════════════════════════════════════════════════════════════════════

def load_csv(csv_path: str, counts: dict | None = None) -> list[dict]:
    """Valid repo rows. Pass `counts` to get how many rows were commented out
    ('commented') or missing a field ('incomplete')."""
    repos = []
    if counts is not None:
        counts.update(commented=0, incomplete=0)
    with open(csv_path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            row = {k.strip(): (v.strip() if v is not None else "") for k, v in row.items()}
            # A leading '#' on local_path comments a repo out of the watch list
            # without deleting its row — csv.DictReader has no comment syntax,
            # so without this the row becomes a repo at a literal '#...' path.
            if row.get("local_path", "").startswith("#"):
                if counts is not None:
                    counts["commented"] += 1
                continue
            if row.get("local_path") and row.get("repo_url") and row.get("repo_name"):
                repos.append(row)
            elif any(row.values()):
                log.warning(f"Skipping incomplete CSV row: {row}")
                if counts is not None:
                    counts["incomplete"] += 1
    return repos


# ══════════════════════════════════════════════════════════════════════════════
# Main orchestrator
# ══════════════════════════════════════════════════════════════════════════════

class AutoGitPusher:
    def __init__(self, csv_path: str, push_log_path: str, live_ui: "LiveUI" = None,
                 watcher_log_path: str = DEFAULT_WATCHER_LOG):
        self.csv_path      = csv_path
        self.push_log_path = push_log_path
        self.watcher_log_path = watcher_log_path
        self.live_ui       = live_ui
        self.observer      = Observer()
        self._watched: dict = {}      # local_path -> watch root
        self._routers: dict = {}      # watch root -> RepoRouter

    def _add_repo(self, repo: dict, progress: str = "") -> str:
        """Set up and watch one repo. Returns 'watching', 'failed' or 'duplicate'."""
        local_path = repo["local_path"]
        repo_url   = repo["repo_url"]
        repo_name  = repo["repo_name"]

        if local_path in self._watched:
            log.warning(f"[{repo_name}] Same local_path as an earlier row — skipped.{progress}")
            return "duplicate"

        log.info(f"[{repo_name}] Setting up repo…{progress}")
        ok = ensure_repo(local_path, repo_url, repo_name)
        if not ok:
            log.warning(f"[{repo_name}] Skipping — setup failed.")
            return "failed"

        startup_sync(local_path, repo_name, repo_url, self.push_log_path)

        handler = RepoEventHandler(local_path, repo_name, repo_url, self.push_log_path,
                                   self.watcher_log_path)
        root = watch_root(local_path)
        router = self._routers.get(root)
        if router is None:
            router = RepoRouter()
            try:
                self.observer.schedule(router, path=root, recursive=True)
            except Exception as exc:
                log.error(f"[{repo_name}] Could not watch {root}: {exc}")
                return "failed"
            self._routers[root] = router
        router.add(local_path, handler)
        self._watched[local_path] = root
        log.info(f"[{repo_name}] Watching: {local_path}")
        return "watching"

    def reload_config(self):
        try:
            repos = load_csv(self.csv_path)
        except Exception as exc:
            log.error(f"Failed to reload CSV: {exc}")
            return

        current_paths = set(self._watched.keys())
        new_paths     = {r["local_path"] for r in repos}

        for repo in repos:
            if repo["local_path"] not in current_paths:
                log.info(f"New repo detected: {repo['repo_name']}")
                self._add_repo(repo)

        for removed in current_paths - new_paths:
            log.warning(f"{removed} removed from CSV (still watching until restart)")

    def start(self):
        global STATS_PANEL
        # The LiveUI renders its own full-screen dashboard, so the small
        # top-right stats panel is only used in the classic (non-UI) path.
        STATS_PANEL = None if self.live_ui else StatsPanel(self.push_log_path)

        init_push_log(self.push_log_path)

        counts = {}
        repos = load_csv(self.csv_path, counts)
        if not repos:
            log.error("No valid entries in CSV. Exiting.")
            return

        rows = len(repos) + counts["commented"] + counts["incomplete"]
        log.info(f"Loaded {len(repos)} repo(s) from {self.csv_path} ({rows} rows)")
        t0 = time.time()
        for st in ("watching", "failed", "duplicate"):
            counts[st] = 0
        counts["pending"] = len(repos)
        ui = self.live_ui
        for i, repo in enumerate(repos, 1):
            if ui:
                ui.loading_update(counts, i - 1, len(repos), repo["repo_name"])
            counts[self._add_repo(repo, f" ({i}/{len(repos)})")] += 1
            counts["pending"] -= 1
        if ui:
            ui.loading_update(counts, len(repos), len(repos))
            ui.loading_finished()
        counts.pop("pending")
        log_repo_pie(counts, time.time() - t0)

        csv_handler = ConfigCSVHandler(self.csv_path, self.reload_config)
        self.observer.schedule(
            csv_handler,
            path=str(Path(self.csv_path).parent),
            recursive=False,
        )

        self.observer.start()
        log.info(f"Watching {len(self._watched)} repos through "
                 f"{len(self._routers)} folder stream(s)")
        time.sleep(1)                       # let the emitters start their streams
        dead = [e.watch.path for e in list(self.observer.emitters) if not e.is_alive()]
        if dead:
            log.error(f"{len(dead)} watch stream(s) failed to start; repos under "
                      f"these folders are NOT being watched: {', '.join(dead[:5])}"
                      f"{' …' if len(dead) > 5 else ''}")
        log.info("Auto Git Pusher v4 running. Press Ctrl+C to stop.\n")
        log.info(f"Detailed logs → {logging.getLogger().handlers[1].baseFilename}")
        log_weekly_commits(self.push_log_path)

        STAT_INTERVAL  = 3600  # repeat the 7-day commit stat every hour
        PANEL_INTERVAL = 5     # keep the stats panel painted even when idle
        next_stat  = time.time() + STAT_INTERVAL
        next_panel = time.time() + PANEL_INTERVAL
        try:
            while True:
                time.sleep(1)
                if STATS_PANEL is not None and time.time() >= next_panel:
                    next_panel = time.time() + PANEL_INTERVAL
                    STATS_PANEL.draw()
                if time.time() >= next_stat:
                    next_stat = time.time() + STAT_INTERVAL
                    log_weekly_commits(self.push_log_path)
        except KeyboardInterrupt:
            # Stopping FSEvents can take a few seconds. A second Ctrl+C used to
            # land inside observer.stop() and dump a traceback; now it restores
            # the terminal and exits at once. Installed first, before logging,
            # so even a double-tap can't slip in ahead of it.
            def _force_quit(*_):
                if self.live_ui:
                    try:
                        self.live_ui.stop()
                    except Exception:
                        pass
                sys.stderr.write("\nForce quit.\n")
                os._exit(130)
            signal.signal(signal.SIGINT, _force_quit)
            log.info("Stopping… (Ctrl+C again to force quit)")
            self.observer.stop()

        self.observer.join(timeout=10)
        log.info("Done.")


# ══════════════════════════════════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Auto Git Pusher v4")
    parser.add_argument("--csv",     required=True,          help="Path to repos config CSV")
    parser.add_argument("--log",     default=DEFAULT_PUSH_LOG,
                        help=f"Push events CSV output path (default: {DEFAULT_PUSH_LOG})")
    parser.add_argument("--logfile", default=DEFAULT_WATCHER_LOG,
                        help=f"Detailed log file path (default: {DEFAULT_WATCHER_LOG})")
    parser.add_argument("--no-dashboard", action="store_true",
                        help="Disable the live split-screen dashboard; use classic scrolling logs")
    parser.add_argument("--split-cols", type=int, default=120,
                        help="Min terminal width to show the dashboard beside the logs; "
                             "narrower shows logs only (default: 120)")
    parser.add_argument("--theme", choices=("1", "2", "3", "4", "5", "6", "7", "8",
                                            "auto", "dark", "light"), default=None,
                        help="Dashboard theme: 1–8 PULSE themes (keys 1–8 switch live, "
                             "C toggles panel colors), or classic auto/dark/light "
                             "(default: the last one picked, else 6)")
    args = parser.parse_args()

    # A typo here silently starts a brand-new, empty push log (and the
    # dashboard then shows only the handful of pushes in it). That happened
    # with "--log push_log.csvclear", so refuse anything that isn't a .csv.
    if not args.log.endswith(".csv"):
        parser.error(f"--log must be a .csv file, got {args.log!r}")

    if _dash is not None:
        _dash.apply_theme(args.theme or _dash.saved_theme())

    # Build the live UI first (if wanted + possible) so its buffering handler
    # captures the startup banner too. Inert on a non-TTY or if dashboard.py
    # is unavailable, in which case the classic scrolling console is used.
    live_ui = None
    if not args.no_dashboard:
        candidate = LiveUI(args.log, args.logfile, split_cols=args.split_cols,
                           config_path=args.csv)
        if candidate.active():
            live_ui = candidate

    global log
    log = setup_logging(args.logfile, console=live_ui.handler() if live_ui else None)

    # push_log.csv is the retired pre-split archive. Both machines used to append
    # to it, which conflicted on every concurrent write and left unresolved merge
    # markers committed in the file. Passing --log push_log.csv silently puts us
    # back in that state, so say so loudly rather than letting it drift again.
    if os.path.basename(args.log) in RETIRED_PUSH_LOGS:
        log.warning("=" * 70)
        log.warning(f"--log {args.log} is the RETIRED shared archive, not a live log.")
        log.warning(f"Both machines appending to it is what caused the committed")
        log.warning(f"conflict markers. Drop the flag to use {DEFAULT_PUSH_LOG}.")
        log.warning("=" * 70)

    if not os.path.exists(args.csv):
        log.error(f"CSV not found: {args.csv}")
        return

    # Running under sudo uses root's HOME/keychain, so the user's stored
    # GitHub token is invisible and git falls back to interactive prompts.
    if os.geteuid() == 0 or os.environ.get("SUDO_USER"):
        log.warning(
            "Running as root (sudo) — git can't see your keychain credentials "
            "and will fail auth. Run WITHOUT sudo: python auto_git_push.py ..."
        )

    if live_ui:
        live_ui.start()      # enter alt-screen + start the render thread

    log.info("=" * 60)
    log.info("Auto Git Pusher v4 starting")
    log.info(f"  Config CSV : {args.csv}")
    log.info(f"  Push log   : {args.log}")
    log.info(f"  Watcher log: {args.logfile}")
    log.info("=" * 60)

    try:
        AutoGitPusher(csv_path=args.csv, push_log_path=args.log,
                      live_ui=live_ui, watcher_log_path=args.logfile).start()
    finally:
        if live_ui:
            live_ui.stop()   # always restore the terminal, even on crash


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Ctrl+C before the watch loop starts (or a stray one during cleanup):
        # exit quietly instead of printing a traceback.
        sys.stderr.write("\nStopped.\n")
        sys.exit(130)
