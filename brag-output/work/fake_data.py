"""Build a stand-in dataset for the video: real timestamps and statuses (so every
total, chart and ratio stays true), invented repo names, paths, files and messages.
Writes data/push_log.csv, data/repos_config.csv, data/watcher_mac.log(.1)."""
import csv, os, random, re
from datetime import datetime, timedelta

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # repo root
DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
SELF = "GitHub-AutoPush-Analytics"          # the product itself stays itself
rnd = random.Random(1105)

A = ["amber", "brisk", "cedar", "copper", "drift", "ember", "fern", "flint", "harbor", "hollow",
     "indigo", "juniper", "kestrel", "lantern", "maple", "meadow", "nimbus", "north", "oak", "orbit",
     "pebble", "pine", "quarry", "quill", "raven", "ridge", "rook", "saffron", "slate", "sparrow",
     "stone", "tidal", "timber", "umber", "vale", "willow", "wren", "yarrow", "zephyr", "basil"]
B = ["api", "app", "board", "cli", "deck", "desk", "forms", "grid", "hub", "kit", "lab", "ledger",
     "lens", "maps", "notes", "pay", "planner", "radar", "reader", "relay", "scout", "sheets",
     "shop", "site", "studio", "sync", "tasks", "tracker", "ui", "web"]
FILES = ["src/App.tsx", "src/main.ts", "src/routes/index.tsx", "src/components/Header.tsx",
         "src/components/Chart.tsx", "src/lib/api.ts", "src/lib/format.ts", "src/styles.css",
         "README.md", "package.json", "notes.md", "server/index.js", "server/db.js",
         "app.py", "models.py", "tests/test_api.py", "index.html", "docs/setup.md",
         "src/hooks/useData.ts", "src/pages/Settings.tsx", "data/seed.json", "scripts/build.sh"]


def names(n):
    seen, out = set(), []
    while len(out) < n:
        s = f"{rnd.choice(A)}-{rnd.choice(B)}"
        if s not in seen:
            seen.add(s); out.append(s)
    return out


real_cfg = list(csv.DictReader(open(os.path.join(REPO, "repos_config.csv"), errors="replace")))
real_log = list(csv.DictReader(open(os.path.join(REPO, "push_log.csv"), errors="replace")))
real_names = list(dict.fromkeys([r["repo_name"] for r in real_cfg] + [r["repo_name"] for r in real_log]))
fake = dict(zip(real_names, names(len(real_names))))
fake[SELF] = SELF
path = {f: f"/Users/dev/code/{f}" for f in fake.values()}
url = {f: f"https://github.com/example/{f}.git" for f in fake.values()}


def files_for(repo):
    r = random.Random(repo)
    return r.sample(FILES, 6)


def reason_kind(msg):
    m = msg.lower()
    for k in ("rebase conflict", "index.lock", "large file", "commit failed", "git add failed",
              "auth/network"):
        if k in m:
            return k
    return "other"


def fail_message(kind, repo, f):
    return {
        "rebase conflict": f"rebase conflict unresolved: CONFLICT (content): Merge conflict in {f}",
        "index.lock": f"git add failed: fatal: Unable to create '{path[repo]}/.git/index.lock': File exists",
        "large file": f"push rejected: large file {f.rsplit('/', 1)[0]}/export.bin is 112.40 MB",
        "commit failed": "git commit failed: On branch main, nothing added to commit",
        "git add failed": f"git add failed: fatal: unable to stat '{f}': No such file or directory",
        "auth/network": "auth/network error: Could not resolve host: github.com",
    }.get(kind, f"push failed: remote rejected main -> main ({f})")


os.makedirs(DATA, exist_ok=True)
with open(os.path.join(DATA, "push_log.csv"), "w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=real_log[0].keys())
    w.writeheader()
    for r in real_log:
        repo = fake.get(r["repo_name"], r["repo_name"])
        f = rnd.choice(files_for(repo))
        ts = r.get("timestamp", "")
        if r.get("status") == "success":
            msg = f"auto-push: {f} [{ts}] --END--"
        else:
            msg = fail_message(reason_kind(r.get("message") or ""), repo, f)
        w.writerow({**r, "repo_name": repo, "repo_url": url[repo], "file_changed": f, "message": msg})

with open(os.path.join(DATA, "repos_config.csv"), "w", newline="") as fh:
    w = csv.writer(fh)
    w.writerow(["local_path", "repo_url", "repo_name"])
    for r in real_cfg:
        repo = fake[r["repo_name"]]
        w.writerow([path[repo], url[repo], repo])

# watcher log: startup banner, then save -> commit -> push cycles on a few busy repos
busy = [fake[n] for n in real_names[:60] if fake[n] != SELF][:8]


def watcher(start, cycles, seed):
    r = random.Random(seed)
    t = start
    out = [f"{t:%Y-%m-%d %H:%M:%S} [INFO    ] Auto Git Pusher v4 starting",
           f"{t:%Y-%m-%d %H:%M:%S} [INFO    ]   Config CSV : repos_config.csv",
           f"{t:%Y-%m-%d %H:%M:%S} [INFO    ]   Push log   : push_log.csv",
           f"{t:%Y-%m-%d %H:%M:%S} [INFO    ] Loaded {len(real_cfg)} repo(s) from repos_config.csv"]
    for repo in busy[:4]:
        out += [f"{t:%Y-%m-%d %H:%M:%S} [INFO    ] [{repo}] Repo ready at {path[repo]}",
                f"{t:%Y-%m-%d %H:%M:%S} [INFO    ] [{repo}] Watching: {path[repo]}"]
    for _ in range(cycles):
        t += timedelta(seconds=r.randint(4, 90))
        repo = r.choice(busy[:5])
        f = r.choice(files_for(repo))
        ev = r.choice(["MODIFIED", "MODIFIED", "MODIFIED", "CREATED", "DELETED"])
        s = lambda dt: f"{dt:%Y-%m-%d %H:%M:%S}"
        out.append(f"{s(t)} [INFO    ] [{repo}] {ev}: {f}")
        t2 = t + timedelta(seconds=1)
        out.append(f"{s(t2)} [INFO    ] [{repo}] Committing: auto-push: {f} [{s(t)}]")
        out.append(f"{s(t2)} [INFO    ] [{repo}] Pushing to origin…")
        if r.random() < 0.06:
            out.append(f"{s(t2 + timedelta(seconds=2))} [WARNING ] [{repo}] Push rejected, "
                       f"rebasing on origin/main and retrying")
        out.append(f"{s(t2 + timedelta(seconds=2))} [INFO    ] [{repo}] ✓ Push successful in "
                   f"{r.uniform(1.4, 3.9):.2f}s")
    return out


now = datetime.now().replace(microsecond=0)
open(os.path.join(DATA, "watcher_mac.log.1"), "w").write("\n".join(watcher(now - timedelta(hours=6), 160, 1)) + "\n")
open(os.path.join(DATA, "watcher_mac.log"), "w").write("\n".join(watcher(now - timedelta(minutes=40), 22, 2)) + "\n")
print(DATA, len(real_log), "rows,", len(fake), "names mapped")
