"""brag video renderer. Every frame is a pure function of t.
  python3 render.py stills 1.0 5.0 ...   -> work/still_<t>.png
  python3 render.py video                -> work/video.mp4 (silent)
"""
import csv, os, re, sys, subprocess
from collections import Counter
from PIL import Image, ImageDraw, ImageFont

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # repo root
WORK = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(WORK), "data")   # invented names, real timestamps
CODE = os.path.join(REPO, "mockup", "unslop2", "code")     # the unslopped dashboard
W, H, FPS, DUR = 1920, 1080, 30, 22.8

BG, PANEL, INK, MUTED = (2, 11, 5), (7, 23, 11), (190, 223, 196), (131, 173, 140)
NOW, BORDER, AMBER, RED = (114, 232, 155), (42, 89, 60), (216, 180, 90), (239, 125, 109)

AV = "/System/Library/Fonts/Avenir Next.ttc"
ME = "/System/Library/Fonts/Menlo.ttc"
def av(size, face=5): return ImageFont.truetype(AV, size, index=face)   # 5 Medium, 7 Regular
def me(size, bold=False): return ImageFont.truetype(ME, size, index=1 if bold else 0)

# ── the real product, painted from its own ANSI output ────────────────────────
os.environ["COLORTERM"] = "truecolor"
sys.path.insert(0, CODE)
os.chdir(DATA)
import dashboard as d
d.apply_theme("6")

X256 = [(0,0,0),(205,0,0),(0,205,0),(205,205,0),(0,0,238),(205,0,205),(0,205,205),(229,229,229),
        (127,127,127),(255,0,0),(0,255,0),(255,255,0),(92,92,255),(255,0,255),(0,255,255),(255,255,255)]
_lv = (0, 95, 135, 175, 215, 255)
X256 += [(_lv[r], _lv[g], _lv[b]) for r in range(6) for g in range(6) for b in range(6)]
X256 += [(8 + 10 * i,) * 3 for i in range(24)]
BLOCKS = {"█": 1, "▉": 1, "▇": .875, "▆": .75, "▅": .625, "▄": .5, "▃": .375, "▂": .25, "▁": .125}


def paint(txt, cols, rows, size):
    """ANSI text -> RGBA image. Returns (image, cell width, cell height)."""
    F, FB = me(size), me(size, True)
    cw, ch = round(F.getlength("M")), round(size * 1.3)
    img = Image.new("RGBA", (cols * cw, rows * ch), (0, 0, 0, 0))
    dr = ImageDraw.Draw(img)
    fg, bg, bold, x, y = INK, None, False, 0, 0
    txt = txt.replace("\x1b[H", "").replace("\r\n", "\n")
    for tok in re.split(r"(\x1b\[[0-9;?]*[A-Za-z])", txt):
        if tok.startswith("\x1b["):
            cmd, args = tok[-1], tok[2:-1]
            if cmd == "K" and bg:
                dr.rectangle([x * cw, y * ch, cols * cw, (y + 1) * ch], fill=bg)
            if cmd != "m":
                continue
            p = [int(a) if a else 0 for a in args.split(";")] or [0]
            i = 0
            while i < len(p):
                c = p[i]
                if c == 0: fg, bg, bold = INK, None, False
                elif c == 1: bold = True
                elif c in (38, 48):
                    if p[i + 1] == 5: col = X256[p[i + 2]]; i += 2
                    else: col = tuple(p[i + 2:i + 5]); i += 4
                    if c == 38: fg = col
                    else: bg = col
                i += 1
            continue
        for chr_ in tok:
            if chr_ == "\n":
                y += 1; x = 0; continue
            if y >= rows: break
            wdt = 2 if d._cw(chr_) == 2 else 1
            if bg: dr.rectangle([x * cw, y * ch, (x + wdt) * cw - 1, (y + 1) * ch - 1], fill=bg)
            frac = BLOCKS.get(chr_)
            if frac:
                top = (y + 1) * ch - int(ch * frac * 0.8) - int(ch * 0.1)
                dr.rectangle([x * cw, top, x * cw + cw - 1, (y + 1) * ch - int(ch * 0.1)], fill=fg)
            elif chr_ != " ":
                dr.text((x * cw, y * ch + size * 0.12), chr_, font=FB if bold else F, fill=fg)
            x += wdt
    return img, cw, ch


def product_frames():
    rows = d.MultiLog(["push_log.csv"]).poll()[0]
    st, repos = d.Stats(rows), d.load_repos("repos_config.csv")
    logs = d.tail_log("watcher_mac.log")
    def frame(view, cols, rws):
        d.deepdive.UI.view = view
        return d.frame(st, logs, None, ["push_log.csv"], "watcher_mac.log", cols, rws, 140,
                       d.LogView(), repos, d.LogView(), "logs")
    home = paint(frame("home", 200, 56), 200, 56, 22)
    fail = paint(frame("failures", 132, 22), 132, 22, 22)
    d.deepdive.UI.view = "home"
    return home, fail


def log_strip(cols=64, size=21, short=False):
    """Real watcher activity lines, styled by the dashboard's own formatter."""
    keep = re.compile(r"Push successful|Committing|CREATED|MODIFIED|DELETED|Staged|Pushing")
    out = []
    for name in ("watcher_mac.log.1",):
        for line in open(name, encoding="utf-8", errors="replace"):
            m = d._LOG_RE.match(line.rstrip("\n"))
            if m and m.group(2) == "INFO" and keep.search(m.group(3)) and "📊" not in line:
                if short:
                    rm = d._REPO_RE.match(m.group(3))
                    repo, msg = (rm.group(1), rm.group(2)) if rm else ("", m.group(3))
                    out.append(f"{d.GREY}{m.group(1)[11:16]}{d._R}  {repo[:12]:<12}  {msg}")
                else:
                    out.append(d._format_tail(m.group(1)[11:], m.group(2), m.group(3)))
        if len(out) > 400:
            break
    out = out[-90:]
    txt = "\n".join(d._fit_raw(l, cols) for l in out)
    return paint(txt, cols, len(out), size)


def hours():
    c = Counter()
    for r in csv.DictReader(open("push_log.csv", encoding="utf-8", errors="replace")):
        if r.get("status") == "success" and r.get("timestamp"):
            c[int(r["timestamp"][11:13])] += 1
    return [c[h] for h in range(24)]


# ── motion helpers ────────────────────────────────────────────────────────────
def clamp(x, a=0.0, b=1.0): return max(a, min(b, x))
def ease(x): x = clamp(x); return 1 - (1 - x) ** 3
def ease_io(x): x = clamp(x); return 4 * x ** 3 if x < .5 else 1 - (-2 * x + 2) ** 3 / 2
def life(t, a, b, fin=0.35, fout=0.25):
    """Opacity for content living in [a, b]: fade in from a, fade out ending at b."""
    return ease((t - a) / fin) * clamp((b - t) / fout)


def text(canvas, s, xy, font, fill, alpha=1.0, anchor="la", rise=0.0):
    if alpha <= 0.003:
        return
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((xy[0], xy[1] + rise), s, font=font, fill=fill + (round(255 * alpha),),
                               anchor=anchor)
    canvas.alpha_composite(layer)


def blit(canvas, img, xy, alpha=1.0, scale=1.0):
    if alpha <= 0.003:
        return
    if scale != 1.0:
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    if alpha < 1:
        a = img.getchannel("A").point(lambda v: round(v * alpha))
        img = img.copy(); img.putalpha(a)
    canvas.alpha_composite(img, (round(xy[0]), round(xy[1])))


def rrect(canvas, box, fill, outline, alpha=1.0, r=16, width=2):
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    a = round(255 * alpha)
    ImageDraw.Draw(layer).rounded_rectangle(box, r, fill=fill + (a,) if fill else None,
                                            outline=outline + (a,) if outline else None, width=width)
    canvas.alpha_composite(layer)


# ── assets, built once ────────────────────────────────────────────────────────
(HOME, HCW, HCH), (FAIL, FCW, FCH) = product_frames()
STRIP, SCW, SCH = log_strip(51, 21, short=True)
FAINT_STRIP, _, FSCH = log_strip(150, 22)
HOURS = hours()
_rows = [r for r in csv.DictReader(open("push_log.csv", encoding="utf-8", errors="replace"))
         if r.get("status") == "success"]
PUSHES, REPOS = len(_rows), len({r["repo_name"] for r in _rows})
HOME_BG = Image.new("RGBA", HOME.size, BG + (255,)); HOME_BG.alpha_composite(HOME); HOME = HOME_BG


# ── scenes ────────────────────────────────────────────────────────────────────
def s1_hook(c, t):                       # 0.0 – 3.0
    a = life(t, 0.0, 3.0, 0.2)
    # faint real log ticking behind, starting with the keypress
    if t > 0.45:
        lines = (t - 0.45) * 7
        y = H - lines * FSCH
        blit(c, FAINT_STRIP.crop((0, 0, FAINT_STRIP.width, FAINT_STRIP.height)), (90, y),
             0.10 * a * ease((t - 0.45) / 0.4))
        rrect(c, (0, 0, W, 880), BG, None, 1.0, r=0)            # log stays in the bottom band
    press = 1.0 - clamp(abs(t - 0.52) / 0.1)
    for i, (glyph, x) in enumerate((("⌘", W / 2 - 78), ("S", W / 2 + 78))):
        dy = 6 * press
        box = (x - 64, 300 + dy, x + 64, 428 + dy)
        rrect(c, box, PANEL, NOW if press > 0.2 else BORDER, a, r=18, width=3)
        f = me(64) if glyph == "S" else ImageFont.truetype("/System/Library/Fonts/Apple Symbols.ttf", 72)
        text(c, glyph, (x, 364 + dy), f, INK, a, "mm")
    text(c, "You hit save.", (W / 2, 560), av(88), INK, a * ease((t - 0.1) / 0.35), "mm",
         rise=14 * (1 - ease((t - 0.1) / 0.35)))
    a2 = a * ease((t - 1.25) / 0.35)
    text(c, "It's already on GitHub.", (W / 2, 680), av(88), NOW, a2, "mm",
         rise=14 * (1 - ease((t - 1.25) / 0.35)))
    a3 = a * ease((t - 1.6) / 0.35)
    text(c, "✓ auto-push: src/App.tsx  [2026-11-29 23:29:50]", (W / 2, 790), me(28), MUTED, a3, "mm")


def s2_reveal(c, t):                     # 3.0 – 7.2
    a = life(t, 3.0, 7.2)
    k = ease((t - 3.0) / 0.45)
    text(c, "GitHub AutoPush", (120, 330), av(100), INK, a * k, rise=18 * (1 - k))
    k2 = ease((t - 3.45) / 0.45)
    for i, line in enumerate(("Commits and pushes your work", "while you're still doing it.")):
        text(c, line, (124, 490 + i * 66), av(50, 7), MUTED, a * k2, rise=14 * (1 - k2))
    # the live log pane
    kp = ease((t - 3.2) / 0.5)
    x0, y0, x1, y1 = 1080, 150, 1800, 930
    rrect(c, (x0, y0 + 30 * (1 - kp), x1, y1 + 30 * (1 - kp)), PANEL, BORDER, a * kp, r=16)
    text(c, "Live log", (x0 + 28, y0 + 26 + 30 * (1 - kp)), me(24), MUTED, a * kp)
    text(c, "● ", (x1 - 110, y0 + 26 + 30 * (1 - kp)), me(24), NOW, a * kp)
    text(c, "live", (x1 - 80, y0 + 26 + 30 * (1 - kp)), me(24), MUTED, a * kp)
    inner = (x0 + 24, y0 + 70, x1 - 24, y1 - 24)
    shown = STRIP.crop((0, 0, min(STRIP.width, inner[2] - inner[0]), STRIP.height))
    end = int(60 + (t - 3.0) * 5.0) * SCH                         # a line at a time, like a terminal
    span = (inner[3] - inner[1]) // SCH * SCH
    view = shown.crop((0, max(0, end - span), shown.width, end))
    blit(c, view, (inner[0], inner[3] - view.height), a * kp)


def s3_proof(c, t):                      # 7.2 – 11.4
    a = life(t, 7.2, 11.4)
    k = ease((t - 7.2) / 0.6)
    z = ease_io((t - 8.0) / 2.8)
    # camera: whole dashboard -> the left column's "Last 7 days" chart
    s0 = W / HOME.width
    s = s0 * (1 + 0.85 * z)
    fx, fy = 0.14 * HOME.width, 0.45 * HOME.height              # focus point in the image
    cx = (1 - z) * (HOME.width / 2) + z * fx
    cy = (1 - z) * (HOME.height / 2) + z * fy
    tx, ty = (1 - z) * W / 2 + z * W * 0.30, H / 2
    img = HOME.resize((round(HOME.width * s), round(HOME.height * s)), Image.BILINEAR)
    blit(c, img, (tx - cx * s, ty - cy * s + 60 * (1 - k)), a * k)
    # calm space on the right for the figure
    kz = ease((t - 8.0) / 0.5)
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shade)
    for i in range(240):
        sd.line([(1000 + i, 0), (1000 + i, H)], fill=BG + (round(255 * (i / 240) * a * kz),))
    sd.rectangle([1240, 0, W, H], fill=BG + (round(255 * a * kz),))
    c.alpha_composite(shade)
    kc = ease((t - 8.5) / 1.0)
    n = round(PUSHES * kc)
    ka = a * ease((t - 8.5) / 0.3)
    text(c, f"{n:,}", (1340, 360), av(170), INK, ka)
    text(c, "pushes since March", (1348, 560), av(56, 7), MUTED, ka)
    kb = a * ease((t - 9.3) / 0.35)
    text(c, f"across {REPOS} repos", (1350, 650), me(28), MUTED, kb)


def s4_midnight(c, t):                   # 11.4 – 15.0
    a = life(t, 11.4, 15.0)
    k = ease((t - 11.5) / 0.4)
    text(c, f"{sum(HOURS[:5]):,} of them after midnight.", (160, 150), av(88), INK, a * k, rise=14 * (1 - k))
    text(c, "pushes by hour of day, March 11 to November 29", (164, 268), me(26), MUTED, a * k)
    x0, x1, base, top = 170, 1750, 900, 380
    peak = max(HOURS)
    bw = (x1 - x0) / 24
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    ld.line([(x0, base + 2), (x1, base + 2)], fill=BORDER + (round(255 * a),), width=2)
    for h, v in enumerate(HOURS):
        g = ease((t - 11.7 - h * 0.03) / 0.5)
        ht = (base - top) * v / peak * g
        col = NOW if h < 5 else MUTED
        alpha = 1.0 if h < 5 else 0.55
        bx = x0 + h * bw + 6
        ld.rounded_rectangle([bx, base - ht, bx + bw - 12, base], 6,
                             fill=col + (round(255 * a * alpha),)) if ht > 12 else None
    c.alpha_composite(layer)
    for h in (0, 6, 12, 18, 23):
        text(c, f"{h:02d}:00", (x0 + h * bw + bw / 2, base + 40), me(24), MUTED, a * k, "mm")
    kb = a * ease((t - 12.6) / 0.35)
    text(c, "00:00 – 04:59", (x0 + 2.5 * bw, top - 40), me(26), NOW, kb, "mm")


def s5_failures(c, t):                   # 15.0 – 19.2
    a = life(t, 15.0, 19.2)
    k = ease((t - 15.1) / 0.4)
    q1, q2 = "“A push that didn't land is more", "interesting than one that did.”"
    text(c, q1, (160, 120), av(70), INK, a * k, rise=14 * (1 - k))
    text(c, q2, (160, 205), av(70), INK, a * k, rise=14 * (1 - k))
    text(c, "from the README", (164, 312), me(26), MUTED, a * k)
    # the real Failures screen, revealed row by row (skip the two header rows)
    body = FAIL.crop((0, 2 * FCH, FAIL.width, 20 * FCH))
    sc = 1680 / body.width
    body = body.resize((round(body.width * sc), round(body.height * sc)), Image.LANCZOS)
    rh = FCH * sc
    rows_on = clamp((t - 15.5) / 0.07, 0, 18)
    full = int(rows_on)
    vis = body.crop((0, 0, body.width, max(1, round(full * rh))))
    x, y = 120, 400
    rrect(c, (x - 24, y - 24, x + body.width + 24, y + body.height + 24), PANEL, BORDER, a * k, r=16)
    blit(c, vis, (x, y), a)


def s6_outro(c, t):                      # 19.2 – 22.8
    a = ease((t - 19.3) / 0.4)
    name, f = "GitHub AutoPush Analytics", av(96)
    wn = f.getlength(name)
    left = W / 2 - (wn + 64) / 2
    text(c, "●", (left, 404), me(48), NOW, a, "lm")
    text(c, name, (left + 64, 400), f, INK, a, "lm", rise=12 * (1 - a))
    k2 = ease((t - 19.8) / 0.4)
    text(c, "This video got auto-pushed too.", (W / 2, 560), av(60, 7), MUTED, k2, "mm",
         rise=12 * (1 - k2))
    k3 = ease((t - 20.3) / 0.4)
    text(c, "github.com/deka1105/GitHub-AutoPush-Analytics", (W / 2, 700), me(30), INK, k3, "mm")


SCENES = [(0.0, 3.0, s1_hook), (3.0, 7.2, s2_reveal), (7.2, 11.4, s3_proof),
          (11.4, 15.0, s4_midnight), (15.0, 19.2, s5_failures), (19.2, DUR + 1, s6_outro)]


def render(t):
    c = Image.new("RGBA", (W, H), BG + (255,))
    for a, b, fn in SCENES:
        if a <= t < b:
            fn(c, t)
    return c.convert("RGB")


if __name__ == "__main__":
    if sys.argv[1] == "stills":
        for s in sys.argv[2:]:
            p = os.path.join(WORK, f"still_{s}.png"); render(float(s)).save(p); print(p)
    else:
        poster_t = float(sys.argv[2]) if len(sys.argv) > 2 else None
        out = os.path.join(WORK, "video.mp4")
        ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                               "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-c:v", "libx264",
                               "-pix_fmt", "yuv420p", "-crf", "17", "-preset", "medium", out],
                              stdin=subprocess.PIPE)
        n = round(DUR * FPS)
        for i in range(n):
            t = poster_t if (i == 0 and poster_t is not None) else i / FPS
            ff.stdin.write(render(t).tobytes())
            if i % 60 == 0: print(f"frame {i}/{n}", flush=True)
        ff.stdin.close(); ff.wait(); print(out)
