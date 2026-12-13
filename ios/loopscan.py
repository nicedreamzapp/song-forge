"""Find stretches where the audio repeats one short pattern with no change (plain DSP, no model).
Song Forge loopgate (2026-12-10). Source: ~/Scripts/sf-loopcheck/loopscan.py (validated:
bad songs 122/50/18 s stuck, every OK song <= 9 s)."""
import sys, subprocess, numpy as np
SR, HOP, NFFT = 22050, 512, 2048
FFMPEG = "ffmpeg"          # forge sets this to its absolute ffmpeg path
THRESH, STUCK_LIMIT = 0.92, 15.0
def load(p, secs=None):
    a = [FFMPEG, "-v", "error", "-i", str(p)] + (["-t", str(secs)] if secs else []) + ["-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    return np.frombuffer(subprocess.run(a, capture_output=True, timeout=120).stdout, np.float32)
def feats(x):
    w = np.hanning(NFFT); n = (len(x) - NFFT) // HOP
    S = np.abs(np.fft.rfft(np.stack([x[i*HOP:i*HOP+NFFT]*w for i in range(n)]), axis=1))
    edges = np.unique(np.geomspace(2, S.shape[1]-1, 65).astype(int))
    B = np.log1p(np.stack([S[:, a:b].sum(1) for a, b in zip(edges[:-1], edges[1:])], 1))
    B -= B.mean(1, keepdims=True); B /= np.linalg.norm(B, axis=1, keepdims=True) + 1e-9
    return B
def scan(p, win=8.0, secs=None):
    F = feats(load(p, secs)); fps = SR / HOP; W = int(win * fps)
    lags = range(int(0.4 * fps), int(4.5 * fps))
    out = []
    for s in range(0, len(F) - W - max(lags), int(fps)):
        best = max(float((F[s:s+W] * F[s+L:s+L+W]).sum(1).mean()) for L in lags[::2])
        out.append((s / fps, best))
    return out
def stuck_seconds(p):
    """Longest run of consecutive 1 s steps scoring >= THRESH, in seconds."""
    run = best = 0
    for _t, v in scan(p):
        run = run + 1 if v >= THRESH else 0
        best = max(best, run)
    return float(best)
def duration_s(p):
    return len(load(p)) / float(SR)
if __name__ == "__main__":
    for p in sys.argv[1:]:
        print(p.split("/")[-1], "stuck %.0fs" % stuck_seconds(p))
