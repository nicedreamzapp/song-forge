#!/usr/bin/env python3
"""Repetition v2 — detect a model STUCK, not a groove.

v1 averaged each 2s chunk into one log-mel vector. That throws away time, so a
one-drop at 70bpm looks identical bar to bar and scored 93% on songs Matt is
happy with. Useless.

v2 keeps the frames: each chunk is a frames x mels MATRIX, flattened. Two bars
of the same groove still differ frame by frame (different words, fills, phrasing);
audio the model has actually regenerated matches in fine detail too.

No threshold is asserted here. It prints the distribution so a cutoff can be
CALIBRATED against known-good tracks instead of guessed.
"""
import sys
import numpy as np
import soundfile as sf

CHUNK, GAP = 2.0, 3


def spec(x, sr, nfft=1024, hop=256, nmels=40):
    win = np.hanning(nfft)
    frames = 1 + max(0, (len(x) - nfft) // hop)
    S = np.empty((frames, nfft // 2 + 1), dtype=np.float32)
    for i in range(frames):
        S[i] = np.abs(np.fft.rfft(x[i * hop:i * hop + nfft] * win))
    f = np.linspace(0, sr / 2, S.shape[1])
    e = np.linspace(0, 2595 * np.log10(1 + sr / 2 / 700), nmels + 2)
    hz = 700 * (10 ** (e / 2595) - 1)
    mel = np.zeros((S.shape[1], nmels), dtype=np.float32)
    for m in range(nmels):
        lo, c, hi = hz[m], hz[m + 1], hz[m + 2]
        l = (f >= lo) & (f <= c); r = (f > c) & (f <= hi)
        mel[l, m] = (f[l] - lo) / max(c - lo, 1e-9)
        mel[r, m] = (hi - f[r]) / max(hi - c, 1e-9)
    return np.log1p(S @ mel)


def analyse(path):
    x, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = x.mean(axis=1)
    n = int((len(mono) / sr) // CHUNK)
    V = []
    for i in range(n):
        seg = mono[int(i * CHUNK * sr):int((i + 1) * CHUNK * sr)]
        M = spec(seg, sr)
        v = M.flatten()
        V.append(v / (np.linalg.norm(v) + 1e-9))
    L = min(len(v) for v in V)
    F = np.array([v[:L] for v in V])
    sim = F @ F.T
    best = []
    for i in range(n):
        cand = [sim[i, j] for j in range(n) if abs(i - j) >= GAP]
        best.append(max(cand) if cand else 0.0)
    best = np.array(best)
    return {
        "chunks": n,
        "median_best_match": round(float(np.median(best)), 4),
        "p90": round(float(np.percentile(best, 90)), 4),
        "max": round(float(best.max()), 4),
        "pct_over_0.95": round(float((best > 0.95).mean() * 100), 1),
        "pct_over_0.98": round(float((best > 0.98).mean() * 100), 1),
    }


for p in sys.argv[1:]:
    r = analyse(p)
    print(p.rsplit("/", 1)[-1])
    for k, v in r.items():
        print(f"   {k:18} {v}")
