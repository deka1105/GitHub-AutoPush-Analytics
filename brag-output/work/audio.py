"""Soundtrack: A minor, 100 BPM, cuts on the beat. Music and effects in one key.
python3 audio.py -> work/audio.wav"""
import os
import numpy as np
from scipy.io import wavfile
from scipy.signal import butter, sosfilt

SR, DUR, BEAT = 44100, 22.8, 0.6
N = int(SR * DUR)
t_all = np.arange(N) / SR
rng = np.random.default_rng(7)
CUTS = [3.0, 7.2, 11.4, 15.0, 19.2]


def hz(midi): return 440.0 * 2 ** ((midi - 69) / 12)
def lp(x, f): return sosfilt(butter(2, f, "low", fs=SR, output="sos"), x)
def hp(x, f): return sosfilt(butter(2, f, "high", fs=SR, output="sos"), x)
def bp(x, lo, hi): return sosfilt(butter(2, [lo, hi], "band", fs=SR, output="sos"), x)


def place(buf, sig, at, gain=1.0):
    i = int(at * SR)
    j = min(N, i + len(sig))
    if i < N:
        buf[i:j] += sig[:j - i] * gain


def env(n, a, r):
    e = np.ones(n)
    na, nr = int(a * SR), int(r * SR)
    e[:na] = np.linspace(0, 1, na)
    e[-nr:] *= np.linspace(1, 0, nr)
    return e


# ── pad: Am – F – C – G, one chord per bar, soft detuned saws through a low-pass
CHORDS = [[57, 60, 64, 69], [53, 57, 60, 65], [48, 55, 60, 64], [55, 59, 62, 67]]
pad = np.zeros(N)
bar = BEAT * 4
k = 0
start = 0.0
while start < DUR:
    notes = CHORDS[k % 4]
    if start >= 19.2:                              # outro: resolve on Am(add9) and hold
        notes = [45, 57, 60, 64, 71]
    length = (DUR - start) if start >= 19.2 else bar + 0.4
    n = int(length * SR)
    tt = np.arange(n) / SR
    v = np.zeros(n)
    for m in notes:
        for det in (-0.08, 0.08):
            f = hz(m + det)
            v += sum(np.sin(2 * np.pi * f * h * tt) / h for h in (1, 2, 3, 4)) * 0.18
    v *= env(n, 0.35, 0.6 if start < 19.2 else 2.2)
    place(pad, v, start)
    if start >= 19.2:
        break
    start = round(start + bar, 4)
    if 19.2 - start < bar and start < 19.2:       # the last full chord leads into the outro
        nxt = 19.2
        n2 = int((nxt - start + 0.4) * SR)
        tt = np.arange(n2) / SR
        v = np.zeros(n2)
        for m in CHORDS[(k + 1) % 4]:
            for det in (-0.08, 0.08):
                v += sum(np.sin(2 * np.pi * hz(m + det) * h * tt) / h for h in (1, 2, 3, 4)) * 0.18
        place(pad, v * env(n2, 0.3, 0.5), start)
        start = 19.2
    k += 1
# the filter opens as the video builds
cut = np.interp(t_all, [0, 3, 11.4, 19.2, DUR], [500, 900, 1600, 2000, 1200])
pad = 0.5 * lp(pad, 700) + 0.5 * lp(pad, 1800) * (cut - 500) / 1500
pad *= np.interp(t_all, [0, 0.3, 3.0, DUR], [0, 0.55, 0.8, 0.8])

# ── pulse: soft sub kick on each beat from the reveal; quiet ticks from the proof
drums = np.zeros(N)
kick_n = int(0.32 * SR)
kt = np.arange(kick_n) / SR
kick = np.sin(2 * np.pi * (45 * kt + (110 - 45) * (1 - np.exp(-kt * 30)) / 30)) * np.exp(-kt * 11)
tick = hp(rng.standard_normal(int(0.04 * SR)), 7000) * np.exp(-np.arange(int(0.04 * SR)) / SR * 90)
b = 3.0
while b < 19.2 - 1e-6:
    place(drums, kick, b, 0.55)
    if b >= 7.2:
        place(drums, tick, b + BEAT / 2, 0.05)
    b = round(b + BEAT, 4)
place(drums, kick, 19.2, 0.6)                      # one last hit on the outro, then air

# ── effects, tuned to A
fx = np.zeros(N)
# keycap: a felt click plus a quiet A5 body
cn = int(0.09 * SR); ct = np.arange(cn) / SR
click = bp(rng.standard_normal(cn), 1500, 5000) * np.exp(-ct * 70) * 0.5 \
    + np.sin(2 * np.pi * hz(81) * ct) * np.exp(-ct * 40) * 0.25
place(fx, click, 0.45, 0.6)
# "it's already on GitHub": a soft two-note confirmation, E5 then A5
for i, m in enumerate((76, 81)):
    nn = int(0.5 * SR); tt = np.arange(nn) / SR
    tone = np.sin(2 * np.pi * hz(m) * tt) * np.exp(-tt * 6) * env(nn, 0.005, 0.1)
    place(fx, tone, 1.25 + i * 0.12, 0.12)
# log lines arriving in the reveal: tiny blips, background only
for i, at in enumerate(np.arange(3.4, 7.0, 0.2)):
    nn = int(0.06 * SR); tt = np.arange(nn) / SR
    m = (69, 72, 76, 81)[i % 4] + 12
    place(fx, np.sin(2 * np.pi * hz(m) * tt) * np.exp(-tt * 60), at, 0.025)
# counter ticking up in the proof
for at in np.arange(8.5, 9.5, 0.05):
    nn = int(0.02 * SR); tt = np.arange(nn) / SR
    place(fx, np.sin(2 * np.pi * hz(93) * tt) * np.exp(-tt * 200), at, 0.02)
# swells into each cut: filtered noise rising for half a second
for c in CUTS:
    nn = int(0.55 * SR); tt = np.arange(nn) / SR
    sw = lp(rng.standard_normal(nn), 2500) * (tt / tt[-1]) ** 2.5
    place(fx, sw, c - 0.55, 0.07)
# failure rows: muted low thuds as the rows land
for i in range(6):
    nn = int(0.12 * SR); tt = np.arange(nn) / SR
    place(fx, np.sin(2 * np.pi * hz(45) * tt) * np.exp(-tt * 30), 15.5 + i * 0.21, 0.08)

# ── mix: effects sit under the music, gentle glue, soft limit
mix = pad * 0.55 + drums * 0.8 + lp(fx, 9000) * 1.0
mix = hp(mix, 30)
mix *= np.interp(t_all, [0, DUR - 1.2, DUR], [1, 1, 0])
mix = np.tanh(mix * 1.4) / np.tanh(1.4)
mix *= 0.89 / np.max(np.abs(mix))
stereo = np.stack([mix, mix], axis=1)
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audio.wav")
wavfile.write(out, SR, (stereo * 32767).astype(np.int16))
print(out, f"{len(mix) / SR:.2f}s")
