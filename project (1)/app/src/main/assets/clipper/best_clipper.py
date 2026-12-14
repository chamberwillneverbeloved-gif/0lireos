#!/usr/bin/env python3
"""
Best-of clipper: loudest AND best.

LOUD = sustained loud speech/reaction (not a single bang).
BEST = what viewers actually replay (YouTube "Most replayed" heatmap, via yt-dlp).
A moment that is both ranks first. Without a heatmap (Twitch, local files, small
videos) it falls back to loudness only.

  py -3.12 best_clipper.py "https://www.youtube.com/watch?v=VIDEO_ID"
  py -3.12 best_clipper.py "C:\\path\\video.mp4" --layout horizontal
  py -3.12 best_clipper.py "URL" --captions       (needs: pip install faster-whisper)

Needs: ffmpeg, yt-dlp (only for URLs), numpy.
"""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

SR = 16000
WIN = 10

VF = {
    "horizontal": "",
    "crop": "crop=ih*9/16:ih,scale=1080:1920,setsar=1",
    "blur": (
        "split[a][b];"
        "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];"
        "[b]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1"
    ),
}


# ----------------------------------------------------------------------- input
def get_video(src, work, quality):
    p = Path(src)
    if p.exists():
        return p.resolve()
    print("downloading…")
    subprocess.run(
        ["yt-dlp", "-q", "--progress", "-f", quality, "--merge-output-format", "mp4",
         "-o", str(work / "video.%(ext)s"), src],
        check=True,
    )
    return next(work.glob("video.*")).resolve()


def get_heatmap(src):
    """YouTube 'Most replayed' segments: [{start_time, end_time, value 0-1}, ...]."""
    if Path(src).exists():
        return []
    try:
        r = subprocess.run(
            ["yt-dlp", "-q", "--no-warnings", "--skip-download", "--dump-single-json", src],
            capture_output=True, text=True, check=True,
        )
        return json.loads(r.stdout).get("heatmap") or []
    except Exception:
        return []


def probe_dur(p):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
        capture_output=True, text=True,
    )
    return float(r.stdout.strip() or 0)


# --------------------------------------------------------------------- scoring
def loudness_db(x):
    n = SR // 4
    k = len(x) // n
    if k == 0:
        return -80.0
    rms = np.sqrt((x[: k * n].reshape(k, n) ** 2).mean(1)) + 1e-9
    return float(np.clip(20 * np.log10(np.percentile(rms, 90)), -80, 0))


def window_loudness(video):
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
        capture_output=True,
    )
    a = np.frombuffer(r.stdout, np.int16)
    n = WIN * SR
    return np.array([loudness_db(a[k * n:(k + 1) * n].astype(np.float32) / 32768) for k in range(len(a) // n)])


def score_windows(db, heatmap):
    med = np.median(db)
    mad = max(1.4826 * np.median(np.abs(db - med)), 1.5)
    z = np.clip((db - med) / mad, 0, 5)
    loud = np.convolve(z, np.ones(3) / 3, mode="same") / 5  # smoothing rewards sustained, not one-off bangs
    if not heatmap:
        return loud, loud, None
    top = max(h["value"] for h in heatmap) or 1.0
    heat = np.zeros(len(db))
    for k in range(len(db)):
        t = k * WIN + WIN / 2
        for h in heatmap:
            if h["start_time"] <= t < h["end_time"]:
                heat[k] = h["value"] / top
                break
    return 0.5 * loud + 0.5 * heat, loud, heat


def pick(scores, count, gap, min_score):
    picks = []
    for k in np.argsort(-scores):
        if scores[k] < min_score or len(picks) >= count:
            break
        t = (int(k) + 1) * WIN
        if all(abs(t - (p + 1) * WIN) >= gap for p in picks):
            picks.append(int(k))
    return sorted(picks)


# ---------------------------------------------------------------- optional captions
_model = None


def transcribe(wav, name):
    global _model
    if _model is None:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            sys.exit("captions need: py -3.12 -m pip install faster-whisper")
        _model = WhisperModel(name, device="auto", compute_type="int8")
    segs, _ = _model.transcribe(str(wav), word_timestamps=True, vad_filter=True, beam_size=1)
    return [(w.start, w.end, w.word.strip()) for s in segs for w in (s.words or []) if w.word.strip()]


def ts(t):
    h, r = divmod(t, 3600)
    m, s = divmod(r, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def write_ass(path, words, vertical):
    w, h, fs, mv = (1080, 1920, 78, 420) if vertical else (1280, 720, 46, 50)
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Cap,Arial,{fs},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,2,2,50,50,{mv},1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    lines, cur = [], []
    for wd in words:
        if cur and (len(cur) >= 4 or wd[0] - cur[-1][1] > 0.7 or wd[1] - cur[0][0] > 2.5):
            lines.append(cur)
            cur = []
        cur.append(wd)
    if cur:
        lines.append(cur)
    ev = []
    for g in lines:
        text = " ".join(x[2] for x in g).replace("{", "").replace("}", "").replace("\\", "").upper()
        ev.append(f"Dialogue: 0,{ts(g[0][0])},{ts(max(g[-1][1], g[0][0] + 0.3))},Cap,,0,0,0,,{text}")
    path.write_text(head + "\n".join(ev) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------- clip
def make_clip(a, video, work, out, n, start, dur, pct):
    seek = ["-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(video)]
    vf, cwd = VF[a.layout], None
    if a.captions:
        cwd = work / f"c{n}"
        cwd.mkdir(exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", *seek, "-vn", "-ac", "1", "-ar", str(SR), "audio.wav"],
                       cwd=cwd, check=True)
        write_ass(cwd / "captions.ass", transcribe(cwd / "audio.wav", a.whisper), a.layout != "horizontal")
        vf = (vf + "," if vf else "") + "subtitles=captions.ass"
    dest = out / f"clip_{n:02d}_at_{int(start // 60)}m{int(start % 60):02d}s_score{pct}.mp4"
    cmd = ["ffmpeg", "-y", "-v", "error", *seek]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dest)]
    subprocess.run(cmd, cwd=cwd, check=True)
    print(f"  saved {dest.name}")


def main():
    ap = argparse.ArgumentParser(description="Loudest + best moments clipper")
    ap.add_argument("source", help="video URL or local file")
    ap.add_argument("--out", default="clips_best")
    ap.add_argument("--count", type=int, default=8, help="max clips")
    ap.add_argument("--pre", type=float, default=20, help="seconds before the peak")
    ap.add_argument("--length", type=float, default=30, help="clip length in seconds")
    ap.add_argument("--gap", type=float, default=60, help="min seconds between clips")
    ap.add_argument("--min-score", type=float, default=0.25, help="lower = more (weaker) clips")
    ap.add_argument("--layout", choices=list(VF), default="blur", help="horizontal / crop / blur (vertical)")
    ap.add_argument("--captions", action="store_true", help="burn in captions (faster-whisper)")
    ap.add_argument("--whisper", default="small")
    ap.add_argument("--quality", default="bv*[height<=720]+ba/b[height<=720]/b")
    a = ap.parse_args()

    need = ["ffmpeg", "ffprobe"] + ([] if Path(a.source).exists() else ["yt-dlp"])
    for tool in need:
        if not shutil.which(tool):
            sys.exit(f"missing on PATH: {tool}")
    work = Path(".best_work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    out = Path(a.out).resolve()
    out.mkdir(exist_ok=True)
    try:
        heatmap = get_heatmap(a.source)
        print("viewer 'Most replayed' data: " + ("found" if heatmap else "none (using loudness only)"))
        video = get_video(a.source, work, a.quality)
        total = probe_dur(video)
        print("scoring moments…")
        db = window_loudness(video)
        scores, loud, heat = score_windows(db, heatmap)
        picks = pick(scores, a.count, a.gap, a.min_score)
        if not picks:
            sys.exit("nothing scored high enough; try --min-score 0.15")
        print(f"{len(picks)} moments found")
        for n, k in enumerate(picks, 1):
            anchor = (k + 1) * WIN
            start = max(0.0, anchor - a.pre)
            dur = min(a.length, total - start)
            why = f"loud {loud[k]:.0%}" + (f", viewers {heat[k]:.0%}" if heat is not None else "")
            print(f"clip {n}/{len(picks)} at {int(start // 60)}:{int(start % 60):02d}  ({why})")
            try:
                make_clip(a, video, work, out, n, start, dur, int(scores[k] * 100))
            except Exception as e:
                print(f"  failed: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"done. clips in {out}")


if __name__ == "__main__":
    main()
