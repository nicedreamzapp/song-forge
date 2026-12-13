#!/usr/bin/env python3
"""loop_guard — no Song Forge song ends in a lyric-less loop (Matt 2026-11-02).

What happened: a 2:21 hip-hop render whose lyric sheet ran out at 1:29. ACE-Step
does not stop when the words do; it filled the last ~50s by looping ad-libs
("I know, I know..."). A paid customer must never get that.

Three layers, used by forge_server.py:
  1. PREVENTION  plan_sections()/pad_sheet(): the sheet is long enough for the
     purchased length (rap burns words ~2.7s per bar, sung lines ~4s).
  2. DETECTION   analyse(): whisper word timestamps on the FINAL audio, find
     where the last real lyric line ends, and look at what is left. A tail
     longer than LOOP_MIN_TAIL_S that is full of repeated vocal fragments is a
     loop. forge_server re-renders ONCE on a hit.
  3. FALLBACK    clean_cut(): if the retry still loops, end the song on the
     quietest moment just after the last lyric, with a natural fade. Shorter
     than purchased beats a 40s loop; the shortfall is logged.

This file is identical on the M5 (~/SongForgeM5) and the mini (~/SongForgeProd).
CLI:  python3 loop_guard.py SONG.wav LYRICS.txt      -> JSON verdict
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

LOOP_MIN_TAIL_S = 14.0     # lyric-less vocals longer than this before the end = loop
LONG_TAIL_S = 30.0         # any wordy non-lyric tail this long counts, repetitive or not
WHISPER_REPO = "mlx-community/whisper-medium.en-mlx"   # same model _align_lyrics uses

# Rough sung time per line, measured off the 11/2 hip-hop render (16 bars + 8
# hook lines finished at 1:29 incl. a ~10s intro) and ACE's usual sung pace.
RAP_BAR_S = 2.7
HOOK_LINE_S = 3.3
SUNG_LINE_S = 4.2
SECTION_GAP_S = 4.0
INTRO_S = 8.0
# ACE's pace swings a lot: the same 5-section sheet filled 176s of a 180s boom
# bap song and only 89s of the 11/2 141s one. So the sheet is sized to cover
# COVER_FRAC of the length (the classic sheet stays as-is up to ~2:15) and the
# detector + one retry handle the rest. Oversizing has its own cost: a sheet
# far longer than the song gets faded out mid-verse at the purchased length.
COVER_FRAC = 0.80

_STOP = {"the", "a", "an", "and", "or", "of", "in", "on", "to", "i", "my", "you",
         "with", "is", "it", "be", "for", "at", "me", "we", "so", "oh", "yeah"}


# ----------------------------------------------------------------- prevention
# 2026-11-21 (Matt: "every song sounds too repetitive"): the 11/2 sheets grew
# by appending verse + chorus, so a 3-min song sang the identical chorus 4-5
# times and a short customer sheet got up to 3 more copies tacked on. Length
# now comes from longer verses, a bridge, an instrumental break and an outro;
# the chorus is sung at most 3 times and the last one changes.
MAX_CHORUSES = 3
BREAK_S = 10.0             # an [instrumental break] with no words, roughly
_BREAK_TAGS = ("instrumental", "inst", "break", "interlude", "solo", "breakdown")


def estimate_sung_seconds(sections: List[tuple], rap: bool) -> float:
    """sections = [(kind, n_lines)], kind in chorus|verse|bridge|outro|break."""
    t = INTRO_S
    for kind, n in sections:
        if kind == "break":
            t += BREAK_S + SECTION_GAP_S
            continue
        if kind == "verse":
            per = RAP_BAR_S if rap else SUNG_LINE_S
        else:  # chorus / bridge / outro: short sung lines in both registers
            per = HOOK_LINE_S if rap else SUNG_LINE_S
        t += n * per + SECTION_GAP_S
    return t


def plan_sections(duration: float, rap: bool) -> List[tuple]:
    """Hook-first structure (keeps ACE's vocal entry early, 2026-07-29), with
    the chorus capped at MAX_CHORUSES. Grown until the words cover the
    purchased length by, in order: a longer verse 2, an instrumental break,
    verse 3, an outro. Never by another chorus."""
    vb = 8 if rap else 4
    if float(duration) < 135:
        return [("chorus", 4), ("verse", vb), ("chorus", 4), ("verse", vb), ("chorus", 4)]
    secs = [("chorus", 4), ("verse", vb), ("chorus", 4), ("verse", vb),
            ("bridge", 4), ("chorus", 4)]
    goal = COVER_FRAC * float(duration)
    steps = ("longer_v2", "break", "verse3", "outro")
    for step in steps:
        if estimate_sung_seconds(secs, rap) >= goal:
            break
        if step == "longer_v2":
            secs[3] = ("verse", vb * 2)
        elif step == "break":
            secs.insert(4, ("break", 0))
        elif step == "verse3":
            secs.insert(5, ("verse", vb))
        else:
            secs.append(("outro", 2))
    return secs


def structure_text(duration: float, rap: bool) -> str:
    """The 'Structure:' block for the lyric prompt (>90s songs)."""
    secs = plan_sections(duration, rap)
    lines = ["Structure:"]
    verse_no = 0
    n_ch = sum(1 for k, _ in secs if k == "chorus")
    ch_no = 0
    for kind, n in secs:
        if kind == "chorus":
            ch_no += 1
            if ch_no == 1:
                lines.append("[chorus] 4 short lines — the sung hook; the song OPENS on this")
            elif ch_no == n_ch:
                lines.append("[chorus] the LAST chorus: same hook, but rewrite its last line "
                             "so it lands the ending of the story")
            else:
                lines.append("[chorus] same chorus")
        elif kind == "verse":
            verse_no += 1
            what = f"{n} rapped bars" if rap else f"{n} short lines"
            if verse_no > 1:
                what += f" (verse {verse_no}: DIFFERENT imagery{' and rhymes' if rap else ''}, later in the story)"
            lines.append(f"[verse]  {what}")
        elif kind == "bridge":
            lines.append("[bridge] 4 short SUNG lines — new angle, new melody, builds into the last chorus")
        elif kind == "break":
            lines.append("[instrumental break] — write this tag ALONE on its line, no words under it")
        else:
            lines.append("[outro] 2 short sung lines that close the story — new words, not the chorus")
    lines.append(f"Write EVERY section above in full — {len(secs)} sections. The chorus is "
                 f"sung exactly {n_ch} times, never more; every other section is NEW words. "
                 f"Never stop early; the song is {int(duration)} seconds long and needs all of these words.")
    return "\n".join(lines) + "\n"


def _sheet_sections(sheet: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    cur = None
    for ln in (sheet or "").splitlines():
        s = ln.strip()
        m = re.match(r"^\[([^\]]+)\]", s)
        if m:
            cur = {"tag": m.group(1).strip().lower(), "lines": []}
            out.append(cur)
            continue
        if s and cur is not None:
            cur["lines"].append(s)
        elif s and cur is None:
            cur = {"tag": "verse", "lines": [s]}
            out.append(cur)
    return out


def _kind(tag: str) -> str:
    if tag.startswith(("chorus", "hook")):
        return "chorus"
    if tag.startswith(_BREAK_TAGS):
        return "break"
    if tag.startswith(("bridge", "outro", "pre-chorus", "pre chorus", "prechorus")):
        return "bridge"
    return "verse"


def sheet_estimate(sheet: str, rap: bool) -> float:
    secs = []
    for s in _sheet_sections(sheet):
        k = _kind(s["tag"])
        secs.append((k, 0 if k == "break" else len(s["lines"])))
    return estimate_sung_seconds(secs, rap)


def pad_sheet(sheet: str, duration: float, rap: bool, retry: bool = False) -> Optional[str]:
    """For a sheet that is too short for the length: first an instrumental
    break before the last section (room to breathe, no words to loop), then
    ONE more chorus only while the sheet has fewer than MAX_CHORUSES. The
    loop-guard retry (retry=True) may add that one chorus regardless.
    Never touches a word they wrote. Returns the padded sheet, or None if no
    padding was needed / possible."""
    secs = _sheet_sections(sheet)
    if not secs or not duration:
        return None
    goal = COVER_FRAC * float(duration)
    est = sheet_estimate(sheet, rap)
    if est >= goal:
        return None
    out = sheet.rstrip()
    changed = False
    rows = out.splitlines()
    # Real section tags only: "[laughs]" or "[spoken]" in a customer sheet is
    # not a place to put a break.
    sec_rows = [i for i, r in enumerate(rows) if re.match(
        r"^\s*\[\s*(verse|chorus|hook|bridge|outro|pre-?\s?chorus)\b", r, re.IGNORECASE)]
    if not any(_kind(s["tag"]) == "break" for s in secs) and len(sec_rows) >= 2:
        rows[sec_rows[-1]:sec_rows[-1]] = ["[instrumental break]", ""]
        out = "\n".join(rows)
        est += BREAK_S + SECTION_GAP_S
        changed = True
    chorus = next((s for s in secs if _kind(s["tag"]) == "chorus" and s["lines"]), None)
    if chorus:
        n_ch = sum(1 for s in secs if _kind(s["tag"]) == "chorus")
        per = len(chorus["lines"]) * (HOOK_LINE_S if rap else SUNG_LINE_S) + SECTION_GAP_S
        added = 0
        # First pass: up to MAX_CHORUSES in total. Retry (the song already
        # looped once): up to 3 more, because a looped or cut-short song costs
        # a paying customer more than a repeated hook.
        while est < goal and added < 3 and (retry or n_ch + added < MAX_CHORUSES):
            out += "\n\n[chorus]\n" + "\n".join(chorus["lines"])
            est += per
            added += 1
            changed = True
    return (out + "\n") if changed else None


# ------------------------------------------------------------------ detection
def _toks(s: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", (s or "").lower().replace("’", "'"))


def _lyric_lines(sheet: str) -> List[List[str]]:
    out = []
    for ln in (sheet or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("["):
            continue
        t = _toks(s)
        if t:
            out.append(t)
    return out


def transcribe(path: str) -> List[Dict[str, Any]]:
    import mlx_whisper  # type: ignore
    res = mlx_whisper.transcribe(
        str(path), path_or_hf_repo=WHISPER_REPO, verbose=False,
        word_timestamps=True, condition_on_previous_text=False,
        no_speech_threshold=0.20, compression_ratio_threshold=2.4)
    segs = []
    for s in res.get("segments") or []:
        words = [{"w": (w.get("word") or "").strip(),
                  "start": float(w.get("start") or s.get("start") or 0),
                  "end": float(w.get("end") or s.get("end") or 0)}
                 for w in (s.get("words") or []) if (w.get("word") or "").strip()]
        segs.append({"start": float(s.get("start") or 0), "end": float(s.get("end") or 0),
                     "text": (s.get("text") or "").strip(), "words": words})
    return segs


def _is_lyric(seg_toks: List[str], lines: List[List[str]], grams: set) -> bool:
    """A segment is real lyric if it shares a 3-word run with the sheet, or most
    of its content words sit in one sheet line. Repeated ad-libs ("I know I
    know") share neither."""
    if len(seg_toks) >= 3:
        for i in range(len(seg_toks) - 2):
            if tuple(seg_toks[i:i + 3]) in grams:
                return True
    content = [t for t in seg_toks if t not in _STOP]
    if len(content) < 2:
        return False
    for ln in lines:
        lset = set(ln)
        if sum(1 for t in content if t in lset) / len(content) >= 0.6 and \
                sum(1 for t in content if t in lset) >= 2:
            return True
    return False


def _repetitive(words: List[str]) -> Dict[str, Any]:
    n = len(words)
    if n == 0:
        return {"repetitive": False, "distinct_ratio": 1.0, "top_phrase": "", "top_count": 0}
    distinct = len(set(words)) / n
    best, best_c, best_cov = "", 0, 0
    for k in (2, 3, 4):
        grams = Counter(tuple(words[i:i + k]) for i in range(n - k + 1))
        if grams:
            g, c = grams.most_common(1)[0]
            if c >= 2 and c * k > best_cov:      # the phrase covering most of the tail
                best, best_c, best_cov = " ".join(g), c, c * k
    rep = n >= 6 and (distinct <= 0.45 or best_c >= 3)
    return {"repetitive": rep, "distinct_ratio": round(distinct, 2),
            "top_phrase": best, "top_count": best_c}


def audio_seconds(path: str) -> float:
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=30)
    return float((r.stdout or "0").strip() or 0)


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


def _crop(path: str, start: float, out: Path, sr: int = 44100) -> None:
    subprocess.run([_ffmpeg(), "-y", "-loglevel", "error", "-ss", f"{max(0.0, start):.2f}",
                    "-i", str(path), "-ar", str(sr), "-ac", "2", str(out)],
                   capture_output=True, timeout=120)


def vocal_activity(path: str, start: float) -> Optional[float]:
    """Fraction of half-second frames after `start` where the demucs vocal stem
    is within 12 dB of the backing track, i.e. someone is audibly singing.
    Measured 11/2: the looping hip-hop tail 0.94, a dub outro 0.07. None if
    demucs is not installed."""
    demucs = DEMUCS_BIN if DEMUCS_BIN.is_file() else None
    if demucs is None:
        return None
    import tempfile
    import numpy as np
    import soundfile as sf
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        tail = tdp / "tail.wav"
        _crop(path, start, tail)
        r = subprocess.run([str(demucs), "--two-stems", "vocals", "-d", "mps", "-o", str(tdp), str(tail)],
                           capture_output=True, text=True, timeout=600)
        vp, ap = tdp / "htdemucs" / "tail" / "vocals.wav", tdp / "htdemucs" / "tail" / "no_vocals.wav"
        if r.returncode != 0 or not vp.is_file():
            return None
        v, sr = sf.read(str(vp), always_2d=True)
        a, _ = sf.read(str(ap), always_2d=True)
        v, a = v.mean(axis=1), a.mean(axis=1)
        hop = sr // 2
        n = (min(len(v), len(a)) - hop) // hop
        if n <= 0:
            return None
        act = 0
        for i in range(n):
            rv = float(np.sqrt(np.mean(v[i * hop:(i + 1) * hop] ** 2)))
            ra = float(np.sqrt(np.mean(a[i * hop:(i + 1) * hop] ** 2)))
            if 20 * np.log10((rv + 1e-9) / (ra + 1e-9)) > -12:
                act += 1
        return act / n


DEMUCS_BIN = Path.home() / "Library" / "Python" / "3.9" / "bin" / "demucs"
VOCAL_ACTIVE_FRAC = 0.45


def _last_lyric_end(segs, lines, grams, offset: float = 0.0) -> Optional[float]:
    last = None
    for s in segs:
        if _is_lyric(_toks(s["text"]), lines, grams):
            last = offset + s["end"]
    return last


def analyse(path: str, sheet: str, segs: Optional[List[Dict[str, Any]]] = None,
            use_demucs: bool = True) -> Dict[str, Any]:
    """Verdict on the delivered audio. loop=True means: re-render (or cut).

    1. whisper the whole song, find the end of the last line that matches the sheet
    2. whisper the tail AGAIN on its own (a fresh 30s window often hears late
       lines the full pass dropped) and move the end forward if it finds more
    3. tail shorter than LOOP_MIN_TAIL_S -> fine
    4. tail transcript collapses into a repeated phrase -> loop
    5. otherwise demucs the tail: mostly vocals with no lyric in them -> loop;
       mostly instrumental (an outro, a dub section) -> fine
    """
    import tempfile
    total = audio_seconds(path)
    lines = _lyric_lines(sheet)
    grams = {tuple(l[i:i + 3]) for l in lines for i in range(len(l) - 2)}
    if segs is None:
        segs = transcribe(path)
    last_end = _last_lyric_end(segs, lines, grams)
    if last_end is None:
        return {"loop": False, "reason": "no lyric heard (instrumental or whisper miss) — not judged",
                "total_s": round(total, 1), "last_lyric_end_s": None}
    tail_segs: List[Dict[str, Any]] = []
    tail_off = last_end
    with tempfile.TemporaryDirectory() as td:
        for _ in range(3):
            if total - last_end < LOOP_MIN_TAIL_S:
                break
            tail_off = max(0.0, last_end - 0.5)
            tw = Path(td) / "tail.wav"
            _crop(path, tail_off, tw, sr=16000)
            tail_segs = transcribe(str(tw))
            more = _last_lyric_end(tail_segs, lines, grams, offset=tail_off)
            if more is None or more <= last_end + 1.0:
                break
            last_end = more
    tail_words: List[str] = []
    for s in tail_segs:
        for w in s["words"]:
            if tail_off + w["start"] >= last_end - 0.05:
                tail_words.extend(_toks(w["w"]))
    tail_s = total - last_end
    rep = _repetitive(tail_words)
    out: Dict[str, Any] = {
        "total_s": round(total, 1),
        "last_lyric_end_s": round(last_end, 1),
        "tail_s": round(tail_s, 1),
        "tail_words": len(tail_words),
        "tail_sample": " ".join(tail_words[:12]),
        **rep,
        "vocal_frac": None,
    }
    if tail_s < LOOP_MIN_TAIL_S:
        loop, why = False, f"words run to {last_end:.0f}s of {total:.0f}s — fine"
    elif rep["repetitive"]:
        loop, why = True, (f"{tail_s:.0f}s after the last lyric is a repeated fragment "
                           f"('{rep['top_phrase']}' x{rep['top_count']})")
    else:
        vf = vocal_activity(path, last_end) if use_demucs else None
        out["vocal_frac"] = None if vf is None else round(vf, 2)
        if vf is not None and vf >= VOCAL_ACTIVE_FRAC:
            loop, why = True, (f"{tail_s:.0f}s after the last lyric is vocals with no lyric in "
                               f"them ({vf:.0%} vocal)")
        elif vf is None:
            loop, why = False, f"{tail_s:.0f}s lyric-less tail, vocal check unavailable — not judged"
        else:
            loop, why = False, f"{tail_s:.0f}s instrumental ending ({vf:.0%} vocal) — fine"
    out["loop"] = bool(loop)
    out["loop_start_s"] = round(last_end, 1) if loop else None
    out["reason"] = why
    return out


# ------------------------------------------------------------------- fallback
def clean_cut(path: str, last_lyric_end: float, fade_s: float = 3.0) -> Optional[float]:
    """End the song on the quietest moment 2-8s after the last lyric (the
    breath/bar break after the last hook), fading out over fade_s. In place.
    Returns the new length, or None if nothing was done."""
    try:
        import numpy as np
        import soundfile as sf
        x, sr = sf.read(str(path), always_2d=True)
        mono = x.mean(axis=1)
        hop = int(sr * 0.05)
        lo, hi = int((last_lyric_end + 2.0) * sr), int(min(len(mono) / sr, last_lyric_end + 8.0) * sr)
        if hi - lo < hop * 4:
            return None
        rms = [float(np.sqrt(np.mean(mono[i:i + hop] ** 2))) for i in range(lo, hi - hop, hop)]
        cut = (lo + int(np.argmin(rms)) * hop) / sr
        end = cut + 1.0                               # let the last beat ring a moment
        end = min(end, len(mono) / sr)
        ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        tmp = Path(path).with_suffix(".cut.wav")
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(path), "-t", f"{end:.2f}",
                        "-af", f"afade=t=out:st={max(0.0, end - fade_s):.2f}:d={fade_s}",
                        "-ar", "48000", "-ac", "2", "-sample_fmt", "s16", str(tmp)],
                       capture_output=True, timeout=120)
        if tmp.is_file() and tmp.stat().st_size > 100_000:
            shutil.move(str(tmp), str(path))
            return round(end, 2)
    except Exception as e:
        print(f"[loopguard] clean_cut failed: {e}", flush=True)
    return None


if __name__ == "__main__":
    wav, sheet_path = sys.argv[1], sys.argv[2]
    print(json.dumps(analyse(wav, Path(sheet_path).read_text()), indent=1))
