"""
Deep-dive screens for dashboard.py: Overview, Trends, Failures and Repos.

The home dashboard is unchanged; these open with V (or Ctrl+P) and Esc returns
home. Read-only with respect to the repos and the push log — the only file
written is a CSV export, which goes to ~/Downloads so the watcher never commits
it. All drawing primitives come from dashboard.py, handed in by attach().
"""
from __future__ import annotations

import csv
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

d = None                                    # the dashboard module, see attach()

VIEWS = ("home", "overview", "trends", "failures", "repos")
WINDOWS = {"24h": 1, "7d": 7, "30d": 30, "all": None}
IDLE_DAYS = 30
KINDS = ("rebase conflict", "index.lock", "large file", "commit failed",
         "git add failed", "auth/network")
_STARTED = time.time()


class State:
    def __init__(self):
        self.view = "home"
        self.window = "7d"
        self.hide_self = True
        self.help = False
        self.mode = ""                      # "", "search" or "command"
        self.text = ""                      # command being typed
        self.search = ""
        self.cursor = 0                     # selected repo
        self.day = 0                        # trend inspector: buckets back from newest
        self.scroll = 0
        self.notice = ""
        self.in_flight = None               # None = unknown (standalone dashboard)
        self.self_name = "GitHub-AutoPush-Analytics"
        self.rows: list = []
        self.repos: list = []


UI = State()


def attach(module):
    global d
    d = module


def push_started():
    UI.in_flight = (UI.in_flight or 0) + 1


def push_finished():
    UI.in_flight = max(0, (UI.in_flight or 0) - 1)


# ── data ──────────────────────────────────────────────────────────────────────
def reason(row: dict) -> str:
    kind = row.get("_why")
    if kind is None:
        msg = (row.get("message") or "").lower()
        kind = row["_why"] = next((k for k in KINDS if k in msg), "other")
    return kind


def _bad(row):
    return row.get("status") in ("failed", "error")


def _rate(rows):
    return 100 * sum(r.get("status") == "success" for r in rows) / len(rows) if rows else 0.0


def _message(row):
    return (row.get("message") or "").replace("--END--", "").replace("\\n", " ").strip()


def _dated():
    return sorted((r for r in UI.rows if r.get("_dt")), key=lambda r: r["_dt"])


def _scoped(rows, window=None):
    """Rows inside the time window, minus the watcher's own repo when hidden."""
    days = WINDOWS[window or UI.window]
    cut = datetime.now() - timedelta(days=days) if days else None
    return [r for r in rows
            if (cut is None or r["_dt"] >= cut)
            and not (UI.hide_self and r.get("repo_name") == UI.self_name)]


def _matches(name: str) -> bool:
    return UI.search.lower() in name.lower()


def attention(rows):
    """Watched repos whose most recent push did not succeed, newest first."""
    last = {r.get("repo_name"): r for r in rows}
    watched = {r.get("repo_name") for r in UI.repos}
    return sorted((r for n, r in last.items() if _bad(r) and n in watched
                   and not (UI.hide_self and n == UI.self_name)),
                  key=lambda r: r["_dt"], reverse=True)


def idle(rows):
    cut = datetime.now() - timedelta(days=IDLE_DAYS)
    recent = {r.get("repo_name") for r in rows
              if r.get("status") == "success" and r["_dt"] >= cut}
    return sorted(r["repo_name"] for r in UI.repos if r["repo_name"] not in recent)


def repo_names(rows):
    """Watched repos matching the search: busiest in the window first."""
    count = Counter(r.get("repo_name") for r in _scoped(rows))
    names = {r["repo_name"] for r in UI.repos
             if _matches(r["repo_name"])
             and not (UI.hide_self and r["repo_name"] == UI.self_name)}
    return sorted(names, key=lambda n: (-count[n], n.lower()))


def _ago(td):
    return f"{td.days}d" if td.days >= 2 else d._ago(td)


# ── drawing helpers ───────────────────────────────────────────────────────────
def _fit(text, n):
    return f"{text[:n]:<{n}}"


def _bar(value, peak, width):
    filled = max(1, round(value / peak * width)) if value else 0
    return [d.seg(d._FILL * filled, d.GREEN), d.seg(d._EMPTY * (width - filled), d.BORDER)]


def _box(title, rows, width, role, empty="nothing to show"):
    return d.box(title, rows or [[d.seg(" " + empty, d.GREY)]], width, None, role)


def _beside(left_fn, right_fn, width):
    """Two panels side by side when there is room, stacked otherwise."""
    if width < 110:
        return left_fn(width) + right_fn(width)
    lw = width // 2
    a, b = left_fn(lw), right_fn(width - lw - 1)
    out = []
    for i in range(max(len(a), len(b))):
        left = a[i] if i < len(a) else ""
        right = b[i] if i < len(b) else ""
        out.append(f"{left}{' ' * max(0, lw - d._plain_len(left))} {right}")
    return out


def _pad_rows(a, b):
    n = max(len(a), len(b))
    return a + [[]] * (n - len(a)), b + [[]] * (n - len(b))


def _reason_rows(rows):
    return [[d.seg(f" {v:>5}  ", d._BOLD), d.seg(k)]
            for k, v in Counter(reason(r) for r in rows if _bad(r)).most_common(7)]


def _git_says(row):
    """git's own words, without repeating the reason already in the next column."""
    text = _message(row)
    for lead in ("git add failed:", "git commit failed:", "commit failed:",
                 "rebase conflict unresolved:", "auth/network error:"):
        if text.lower().startswith(lead):
            text = text[len(lead):].strip()
    return text.removeprefix("fatal: ").removeprefix("remote: error: ")


def _bars_panel(title, pairs, width, role, name_w=24):
    peak = max((v for _, v in pairs), default=1) or 1
    name_w = min(name_w, max(8, width // 2 - 6))
    bar_w = max(4, width - name_w - 12)
    return _box(title, [[d.seg(f" {_fit(k, name_w)} ", d.PURPLE), *_bar(v, peak, bar_w),
                         d.seg(f" {v:>5}", d._BOLD)] for k, v in pairs], width, role)


def _reasons_panel(rows, title, width):
    pairs = Counter(reason(r) for r in rows if _bad(r)).most_common(7)
    return _bars_panel(title, pairs, width, "allocation", 17)


def _attention_panel(rows, width, limit):
    items = attention(rows)
    now = datetime.now()
    body = [[d.seg(" ✖ ", d.RED), d.seg(_fit(r.get("repo_name", "?"), 26), d._BOLD),
             *d.tape(rows, r.get("repo_name"), 10), d.seg("  "),
             d.seg(_fit(reason(r), 17), d.RED),
             d.seg(f"{_ago(now - r['_dt']):>4} ago  ", d.GREY),
             d.seg(_git_says(r) if width >= 100 else "", d.GREY)] for r in items[:limit]]
    return _box(f"Needs attention · {len(items)}", body, width,
                "insights", "every repo's latest push succeeded")


# ── views ─────────────────────────────────────────────────────────────────────
def _overview(rows, width, height, logs):
    scoped = _scoped(rows)
    cells = [(f"{len(scoped):,}", "Pushes"), (f"{_rate(scoped):.1f}%", "Success"),
             (str(sum(map(_bad, scoped))), "Failures"),
             (str(len({r.get('repo_name') for r in scoped})), "Active repos"),
             (str(len(attention(rows))), "Need attention"),
             (str(len(idle(rows))), f"Idle {IDLE_DAYS}d+")]
    cw = (width - 2) // len(cells)
    big, lab = [], []
    for value, label in cells:
        colour = d.RED if label in ("Failures", "Need attention") and value != "0" else ""
        big += d.pad([d.seg(value, colour + d._BOLD)], cw, "center")
        lab += d.pad([d.seg(label, d.GREY)], cw, "center")
    out = _attention_panel(rows, width, 8)
    title = "All time" if UI.window == "all" else f"Last {UI.window}"
    out += _box(title, [big, lab], width, "performance")

    today = datetime.now().date()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    per = Counter(r["_dt"].date() for r in _scoped(rows, "all") if r.get("status") == "success")
    peak = max(per[x] for x in days) or 1

    weekly = [[d.seg(f" {x:%a %d} ", d.GREY),
               d.seg("▇" * round(per[x] / peak * max(4, width // 2 - 18)),
                     d.GREEN if x == today else d.GREY),
               d.seg(f" {per[x]:>4}", d._BOLD)] for x in days]
    busy = Counter(r.get("repo_name", "?") for r in scoped if r.get("status") == "success")
    busiest = [[d.seg(f" {_fit(n, 24)} "), *d.tape(rows, n, 10), d.seg(f"  {v:>5}", d._BOLD)]
               for n, v in busy.most_common(7)]
    reasons = _reason_rows(scoped) or [[d.seg(" no failures", d.GREY)]]
    if width >= 110:
        weekly, busiest = _pad_rows(weekly, busiest)
    out += _beside(lambda w: _box("Pushes per day", weekly, w, "histogram"),
                   lambda w: _box("Busiest repos", busiest, w, "tasks"), width)
    out += _box(f"Failure reasons", reasons, width, "allocation")
    shown = [l for l in logs if UI.search.lower() in l.lower()]
    out += d.log_box(shown, width, max(5, min(8, height - len(out))), focused=False)
    return out


def _trends(rows, width, height):
    hourly = UI.window == "24h"
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    now = datetime.now()

    def key(t):
        return t.replace(minute=0, second=0, microsecond=0) if hourly else \
               t.replace(hour=0, minute=0, second=0, microsecond=0)

    data = _scoped(rows, "all")
    if UI.search:
        data = [r for r in data if _matches(r.get("repo_name", ""))]
    count = WINDOWS[UI.window] or ((now - data[0]["_dt"]).days + 1 if data else 1)
    count = 24 if hourly else count
    plot_w = max(10, width - 11)
    count = min(count, plot_w)                  # newest buckets that fit
    cell = max(1, min(8, plot_w // count))
    marks = [key(now) - step * i for i in range(count - 1, -1, -1)]
    groups = defaultdict(list)
    for r in data:
        groups[key(r["_dt"])].append(r)
    values = [_rate(groups[m]) if groups.get(m) else None for m in marks]
    UI.day = max(0, min(UI.day, count - 1))
    sel = count - 1 - UI.day

    levels = max(5, min(11, height - 14))
    known = [v for v in values if v is not None]
    low = min(int(min(known, default=0) // 10 * 10), 90)
    grid = []
    for row in range(levels):
        y = 100 - (100 - low) * row / (levels - 1)
        line = [d.seg(f" {y:>5.0f}% │", d.GREY)]
        for i, v in enumerate(values):
            hit = v is not None and round((100 - v) / (100 - low) * (levels - 1)) == row
            mark = "●" if hit else ("┊" if i == sel else " ")
            colour = d.AMBER if i == sel else d.GREEN
            line.append(d.seg(_fit(mark, cell), colour + d._BOLD))
        grid.append(line)
    span = count * cell
    fmt = "%H:00" if hourly else "%b %d"
    first, last = marks[0].strftime(fmt), marks[-1].strftime(fmt)
    grid.append([d.seg("        └" + "─" * span, d.GREY)])
    grid.append([d.seg("         " + first + " " * max(1, span - len(first) - len(last)) + last,
                       d.GREY)])
    picked = groups.get(marks[sel], [])
    label = marks[sel].strftime("%a %d %b %H:00" if hourly else "%a %d %b %Y")
    summary = (f"{_rate(picked):.1f}% success · {len(picked)} pushes · "
               f"{sum(map(_bad, picked))} failed") if picked else "no pushes"
    grid.append([d.seg(f"  ◀  {label}  ·  {summary}  ▶", d.TITLE + d._BOLD)])
    unit = "hour" if hourly else "day"
    out = _box(f"Success rate per {unit}  /  ← → inspect", grid, width, "trend")

    volume = [len(groups.get(m, [])) for m in marks]
    peak = max(volume, default=0) or 1
    spark = "".join(_fit(d._SPARK[min(7, round(v / peak * 7))] if v else "·", cell)
                    for v in volume)
    out += _box(f"Push volume per {unit}", [[d.seg("         " + spark, d.GREEN)],
                                            [d.seg(f"         peak {peak}", d.GREY)]],
                width, "histogram")
    return out


def _failures(rows, width, height):
    scoped = [r for r in _scoped(rows) if _matches(r.get("repo_name", ""))]
    bad = [r for r in scoped if _bad(r)]
    by_repo = Counter(r.get("repo_name", "?") for r in bad).most_common(7)
    out = _attention_panel(rows, width, 6)
    left = _reason_rows(scoped)
    right = [[d.seg(f" {v:>5}  ", d._BOLD), d.seg(_fit(n, 26) + " "), *d.tape(rows, n, 10)]
             for n, v in by_repo]
    if width >= 110:
        left, right = _pad_rows(left, right)
    out += _beside(lambda w: _box("Failure reasons", left, w, "allocation"),
                   lambda w: _box("Failures by repo", right, w, "tasks"), width)
    limit = max(5, height - len(out) - 2)
    recent = [[d.seg(f" {r['_dt']:%d %b %H:%M}  ", d.GREY),
               d.seg(_fit(r.get("repo_name", "?"), 26)), d.seg(" "),
               d.seg(_fit(reason(r), 17), d.RED), d.seg(_git_says(r), d.GREY)]
              for r in bad[::-1][:limit]]
    out += _box("Recent failures", recent, width, "commands", "no failures in this window")
    return out


def _repos(rows, width, height):
    names = repo_names(rows)
    UI.cursor = max(0, min(UI.cursor, len(names) - 1))
    left_w = min(42, max(30, width // 3))
    right_w = width - left_w - 1
    if width < 80:
        left_w = right_w = width
    slots = max(5, height - 2)
    start = max(0, min(UI.cursor - slots // 2, len(names) - slots))
    scoped = defaultdict(list)
    for r in _scoped(rows):
        scoped[r.get("repo_name")].append(r)
    listing = []
    for i, name in enumerate(names[start:start + slots], start):
        on = i == UI.cursor
        share = f"{_rate(scoped[name]):>4.0f}%" if scoped.get(name) else "   –"
        listing.append([d.seg(" ▶ " if on else "   ", d.GREEN),
                        d.seg(_fit(name, left_w - 16), d._BOLD if on else ""),
                        *d.tape(rows, name, 6), d.seg(share, d.GREY)])
    left = _box(f"Watched · {len(names)}" + (f" · /{UI.search}" if UI.search else ""),
                listing, left_w, "help", "no repo matches")
    if not names:
        return left

    pick = names[UI.cursor]
    history = [r for r in rows if r.get("repo_name") == pick]
    ok = next((r for r in reversed(history) if r.get("status") == "success"), None)
    err = next((r for r in reversed(history) if _bad(r)), None)
    now = datetime.now()
    path = next((r.get("local_path", "") for r in UI.repos if r["repo_name"] == pick), "")
    week = [r for r in history if r["_dt"] >= now - timedelta(days=7)]
    info = [[d.seg(f" {len(history):,} pushes · {_rate(history):.1f}% success all time · "
                   + (f"{_rate(week):.1f}% last 7d" if week else "none in 7d"))],
            [d.seg(" last success: " + (f"{_ago(now - ok['_dt'])} ago" if ok else "never"),
                   d.GREY)],
            [d.seg(" last error:   ", d.GREY),
             d.seg(f"{reason(err)} · {_ago(now - err['_dt'])} ago" if err else "none", d.AMBER)],
            [d.seg(f" {path}", d.GREY)]]
    right = _box(pick, info, right_w, "performance")
    recent = []
    for r in history[::-1][:10]:
        good = r.get("status") == "success"
        recent.append([d.seg(f" {r['_dt']:%d %b %H:%M:%S}  ", d.GREY),
                       d.seg("✓ " if good else "✖ ", d.GREEN if good else d.RED),
                       d.seg(_message(r))])
    right += _box("Recent pushes", recent, right_w, "trend", "no pushes logged")
    quiet = idle(rows)
    per_row = max(1, (right_w - 4) // 28)
    room = max(1, min(6, height - len(right) - 2))
    grid = [[d.seg("  " + "  ".join(_fit(n, 26) for n in quiet[i:i + per_row]), d.PURPLE)]
            for i in range(0, min(len(quiet), per_row * room), per_row)]
    right += _box(f"Idle: no successful push in {IDLE_DAYS} days · {len(quiet)}", grid,
                  right_w, "help")
    if width < 80:
        return right + left
    out = []
    for i in range(max(len(left), len(right))):
        a = left[i] if i < len(left) else ""
        b = right[i] if i < len(right) else ""
        out.append(f"{a}{' ' * max(0, left_w - d._plain_len(a))} {b}")
    return out


_KEYS = [("V", "Next view: Home → Overview → Trends → Failures → Repos"),
         ("Esc", "Clear search, then go home"), ("F", "Time window: 24h / 7d / 30d / all"),
         ("X", "Hide or show the watcher's own repo"), ("↑ ↓", "Select a repo, or scroll"),
         ("← →", "Inspect a point on the trend chart"), ("Enter", "Open the Repos view"),
         ("/", "Search repos, failures and log"), ("Ctrl+P  :", "Command palette"),
         ("E", "Export the current view to ~/Downloads"),
         ("1–7", "Theme, remembered across restarts"), ("C", "Colored or flat panels"),
         ("H", "Toggle this help")]
_COMMANDS = [("window 24h|7d|30d|all", "change the time window"),
             ("view overview|trends|failures|repos", "switch view"),
             ("repo NAME", "open a repo"), ("search TEXT", "filter repos and log"),
             ("export [name.csv]", "save the current view"), ("theme 1-7", "switch theme"),
             ("self show|hide", "the watcher's own repo"), ("home", "back to the dashboard")]


def _help(width):
    return _box("Keyboard reference", [[d.seg("  " + _fit(k, 12), d.GREEN + d._BOLD), d.seg(v)]
                                       for k, v in _KEYS], width, "help")


def _palette(width):
    body = [[d.seg(f" > {UI.text}▌", d.TITLE + d._BOLD)], [d.seg("")]]
    body += [[d.seg("   " + _fit(a, 38), d.GREEN), d.seg(b, d.GREY)] for a, b in _COMMANDS]
    body += [[d.seg("")], [d.seg("   Enter run · Esc cancel", d.GREY)]]
    return _box("Commands", body, width, "commands")


def _health(log_path):
    up = _ago(timedelta(seconds=time.time() - _STARTED))
    parts = []
    if UI.in_flight is not None:                # running inside the watcher
        parts.append(d.seg(f"  ● watcher up {up} · PID {os.getpid()} · "
                           f"{UI.in_flight} in flight", d.GREY))
    else:
        parts.append(d.seg(f"  ● dashboard up {up}", d.GREY))
    try:
        age = timedelta(seconds=max(0, time.time() - os.path.getmtime(log_path)))
        parts.append(d.seg(f" · log updated {_ago(age)} ago", d.GREY))
    except OSError:
        parts.append(d.seg(" · watcher log not found", d.GREY))
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("auto_git_push.py", "dashboard.py", "deepdive.py"):
        try:
            if os.path.getmtime(os.path.join(here, name)) > _STARTED:
                parts.append(d.seg("   ⚠ code changed on disk: restart", d.AMBER + d._BOLD))
                break
        except OSError:
            pass
    return parts


def render(stats, logs, err, log_path, cols, rows, repos):
    """One full-screen frame of the active deep-dive view."""
    height = max(8, rows)
    UI.rows = stats.rows if stats else []
    UI.repos = repos or []
    data = _dated()

    tabs = [d.seg("  GitHub AutoPush ", d.TITLE + d._BOLD)]
    for name in VIEWS[1:]:
        on = name == UI.view
        tabs.append(d.seg(f" [{name.title()}]" if on else f"  {name.title()} ",
                          d.TITLE + d._BOLD if on else d.GREY))
    tabs.append(d.seg("   ", d.GREY))
    for key in WINDOWS:
        tabs.append(d.seg(f"[{key}]" if key == UI.window else f" {key} ",
                          d.GREEN + d._BOLD if key == UI.window else d.GREY))
    tabs.append(d.seg("  self: " + ("hidden" if UI.hide_self else "shown"), d.AMBER))
    # themes 3/4 have a dark desktop, so header text uses the screen ink there
    if d._theme_key in ("3", "4"):
        tabs = [d.seg(t, d._BOLD if d._BOLD in a else "") for t, a in tabs]
    head = [d.render(d._truncate(tabs, cols)), d.render(d._truncate(_health(log_path), cols))]

    body_h = height - 4
    if UI.help:
        body = _help(cols)
    elif UI.mode == "command":
        body = _palette(cols)
    elif err:
        body = [d.render([d.seg("  ⚠ " + err, d.AMBER + d._BOLD)])]
    elif UI.view == "overview":
        body = _overview(data, cols, body_h, logs)
    elif UI.view == "trends":
        body = _trends(data, cols, body_h)
    elif UI.view == "failures":
        body = _failures(data, cols, body_h)
    else:
        body = _repos(data, cols, body_h)
    UI.scroll = max(0, min(UI.scroll, len(body) - body_h))
    body = (body[UI.scroll:] + [""] * body_h)[:body_h]

    if UI.mode == "search":
        foot = f"  search: {UI.search}▌   Enter keep · Esc clear"
    elif UI.notice:
        foot = f"  {UI.notice}"
    else:
        foot = ("  Esc home · V view · F window · X self · / search · : commands · "
                "E export · H help · 1–7 theme")
    foot = d.render(d._truncate([d.seg(foot, "" if d._theme_key in ("3", "4") else d.GREY)], cols))
    lines = [d._fit_raw(l, cols).rstrip() if d._plain_len(l) > cols else l
             for l in head + [""] + body + [foot]][:height]
    text = "\r\n".join(f"{d._screen}{l.replace(d._R, d._R + d._screen)}\x1b[K" for l in lines)
    return d.HOME + text + "\x1b[J" + d._R


# ── input ─────────────────────────────────────────────────────────────────────
_SEQUENCES = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
              b"\x1b[5~": "pageup", b"\x1b[6~": "pagedown", b"\x1b[H": "top",
              b"\x1b[F": "bottom", b"\x1b[1~": "top", b"\x1b[4~": "bottom"}


def tokens(data: bytes) -> list:
    """Split raw terminal input into key names and single characters."""
    out, i = [], 0
    while i < len(data):
        for raw, name in _SEQUENCES.items():
            if data.startswith(raw, i):
                out.append(name)
                i += len(raw)
                break
        else:
            byte = data[i]
            named = {27: "esc", 13: "enter", 10: "enter", 127: "backspace", 8: "backspace",
                     16: "palette", 9: "tab"}.get(byte)
            if named:
                out.append(named)
            elif 32 <= byte < 127:
                out.append(chr(byte))
            i += 1
    return out


def go(view: str):
    UI.view, UI.scroll, UI.help, UI.notice = view, 0, False, ""


def export(name: str = "") -> str:
    """Write the rows behind the current view to ~/Downloads."""
    data = _scoped(_dated())
    if UI.search or UI.view == "repos":
        names = repo_names(_dated())
        if UI.view == "repos" and names:
            data = [r for r in data if r.get("repo_name") == names[UI.cursor]]
        else:
            data = [r for r in data if _matches(r.get("repo_name", ""))]
    if UI.view == "failures":
        data = [r for r in data if _bad(r)]
    name = os.path.basename(name) or f"autopush_{UI.view}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    folder = os.path.expanduser("~/Downloads")
    path = os.path.join(folder, name)
    try:
        os.makedirs(folder, exist_ok=True)
        with open(path, "x", newline="") as f:       # never overwrite a file
            writer = csv.DictWriter(f, extrasaction="ignore", fieldnames=[
                "timestamp", "repo_name", "repo_url", "file_changed",
                "event_type", "status", "message"])
            writer.writeheader()
            writer.writerows(data)
    except OSError as exc:
        return f"export failed: {exc}"
    return f"exported {len(data)} rows to {path}"


def _command(text: str):
    word, _, arg = text.strip().partition(" ")
    word, arg = word.lower(), arg.strip()
    UI.notice = ""
    if word == "window" and arg in WINDOWS:
        UI.window = arg
    elif word == "view" and arg in VIEWS:
        go(arg)
    elif word == "home":
        go("home")
    elif word == "search":
        UI.search, UI.cursor = arg, 0
    elif word == "repo" and arg:
        names = {r["repo_name"].lower(): r["repo_name"] for r in UI.repos}
        found = names.get(arg.lower()) or next(
            (v for k, v in sorted(names.items()) if arg.lower() in k), None)
        if not found:
            UI.notice = f"no repo matches {arg!r}"
            return
        UI.search = ""
        if found == UI.self_name:
            UI.hide_self = False
        go("repos")
        UI.cursor = repo_names(_dated()).index(found)
    elif word == "export":
        UI.notice = export(arg)
    elif word == "theme" and arg in tuple("1234567"):
        d.theme_key_action(f"theme:{arg}")
    elif word == "self" and arg in ("show", "hide"):
        UI.hide_self = arg == "hide"
    elif word:
        UI.notice = f"unknown command: {text}"


def handle(tok: str) -> bool:
    """Apply one key to the deep-dive state. False = leave it to the home screen."""
    if UI.mode:                                     # typing a search or a command
        target = "search" if UI.mode == "search" else "text"
        if tok == "esc":
            UI.mode, UI.text = "", ""
            if target == "search":
                UI.search = ""
        elif tok == "enter":
            text, mode = UI.text, UI.mode
            UI.mode, UI.text = "", ""
            if mode == "command":
                _command(text)
        elif tok == "backspace":
            setattr(UI, target, getattr(UI, target)[:-1])
        elif len(tok) == 1:
            setattr(UI, target, getattr(UI, target) + tok)
            UI.cursor = 0
        return True

    if tok in ("v", "V"):
        go(VIEWS[(VIEWS.index(UI.view) + 1) % len(VIEWS)])
        return True
    if tok in ("palette", ":"):
        if UI.view == "home":
            go("overview")
        UI.mode, UI.text = "command", ""
        return True
    if UI.view == "home":
        return False                                # home keys behave as before

    UI.notice = ""
    if tok == "esc":
        if UI.help:
            UI.help = False
        elif UI.search:
            UI.search = ""
        else:
            go("home")
    elif tok in ("h", "H"):
        UI.help = not UI.help
    elif tok in ("f", "F"):
        keys = list(WINDOWS)
        UI.window = keys[(keys.index(UI.window) + 1) % len(keys)]
        UI.day = UI.scroll = 0
    elif tok in ("x", "X"):
        UI.hide_self = not UI.hide_self
    elif tok == "/":
        UI.mode, UI.search, UI.cursor = "search", "", 0
    elif tok in ("e", "E"):
        UI.notice = export()
    elif tok == "enter":
        go("repos")
    elif tok in ("left", "right"):
        UI.day = max(0, UI.day + (1 if tok == "left" else -1))
    elif tok in ("up", "down", "k", "j", "pageup", "pagedown", "top", "bottom"):
        step = {"up": -1, "k": -1, "down": 1, "j": 1, "pageup": -10, "pagedown": 10,
                "top": -10 ** 9, "bottom": 10 ** 9}[tok]
        if UI.view == "repos":
            UI.cursor = max(0, UI.cursor + step)
        else:
            UI.scroll = max(0, UI.scroll + step)
    elif tok in tuple("1234567"):
        d.theme_key_action(f"theme:{tok}")
    elif tok in ("c", "C"):
        d.theme_key_action("panels")
    else:
        return tok not in ("q", "Q")                # q still quits the dashboard
    return True
