#!/usr/bin/env python3
"""Reel builder (2026-11-10): raw sentence-by-sentence recording -> Shortform project.

Recording style: camera runs, the creator reads ONE sentence, pauses 2-3 s, next
sentence. Misspoken sentences are simply read again.

Steps (each skipped when its output already exists, so reruns are cheap):
  1  source: landscape video (4K webcam) is center-cropped to 9:16 at native
     resolution (no upscale); portrait video is used as is.
  2  audio16k/48k + AssemblyAI words (AAI_KEY) + waveform pause_map.
  3  utterances = word runs separated by a pause >= --gap (default 0.9 s).
  4  with --script: reel_takes picks the last clean take of every sequence;
     what the creator says freely stays in, the script is only a prompt. Long pauses
     inside a take go, speed 1.1. Without script: keep all, drop a take that is
     repeated next.
  5  timeline_clips (cut at measured speech onsets/offsets) + hard zoom
     alternation, sf_layout (hook headline for the whole reel, captions,
     CTA pill, B-roll card = top half), captions_sf via captions_from_words.
  6  quality look (reel_look): grading from the face, light, framing. Single
     person recordings only; without a face the plain layout stays.

Usage:
  reel_build.py <video> <workdir> [--script skript.md] [--hook TEXT] [--cta TEXT]
                [--gap 0.9] [--zoom 1.2] [--force]
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import argparse
import copy
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import reel_look
import studio_profil
import reel_takes
from reel_inserts import HOOK_STD, face_box
from reel_takes import norm, similarity

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PY = sys.executable
FONTS = ROOT / "assets" / "fonts"

LEAD_IN = 0.12     # keep this much before the first word (breath/onset)
TAIL_OUT = 0.22    # keep this much after the last word
GOLD = studio_profil.accent()


def log(msg):
    print(f"[reel] {msg}", flush=True)


def run(cmd, label, env=None):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    if r.returncode != 0:
        sys.stderr.write((r.stderr or "")[-3000:] + (r.stdout or "")[-2000:])
        raise SystemExit(f"[reel] {label} failed (rc={r.returncode})")
    return r


def atomic_json(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_env():
    """AAI_KEY from the repo .env when not already in the environment."""
    env = dict(os.environ)
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
            if m and m.group(1) not in env:
                env[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return env


# --- script ------------------------------------------------------------------
def parse_script(path):
    """skript.md: optional YAML-ish frontmatter (hook, cta), then one
    teleprompter unit per non-empty line. Markdown headings/comments ignored."""
    text = Path(path).read_text(encoding="utf-8")
    meta = {}
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            k, _, v = line.partition(":")
            if v.strip():
                meta[k.strip().lower()] = v.strip().strip('"').strip("'")
        text = text[m.end():]
    sentences = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("<!--") or s.startswith(">"):
            continue
        s = re.sub(r"^[-*]\s+|^\d+[.)]\s+", "", s)
        s = re.sub(r"\[[^\]]*\]", "", s).strip()      # [Regieanweisung]
        if s:
            sentences.append(s)
    return meta, sentences


def coverage(take_tokens, sent_tokens):
    """Share of the sentence tokens found in order in the take."""
    if not sent_tokens:
        return 0.0
    sm = difflib.SequenceMatcher(None, take_tokens, sent_tokens, autojunk=False)
    return sum(b.size for b in sm.get_matching_blocks()) / len(sent_tokens)


# --- free recording (no script) ------------------------------------------------
TIGHT_GAP = 0.5      # a longer pause is cut out
FILLERS = {"äh", "ähm", "ähem", "hm", "mhm"}
EMPHASIS = {"sehr", "viel", "ganz", "nein", "ja", "so", "nie", "immer", "mehr"}   # said twice on purpose


def stutters(words, toks):
    """Indices of directly repeated words / phrases; the later attempt stays."""
    drop = {k for k, t in enumerate(toks) if t in FILLERS}
    idx = [k for k in range(len(toks)) if k not in drop and toks[k]]
    i = 0
    while i < len(idx):
        for n in range(6, 0, -1):
            a, b = idx[i:i + n], idx[i + n:i + 2 * n]
            if len(b) < n or [toks[k] for k in a] != [toks[k] for k in b]:
                continue
            # "Menschen, die, die ..." and "sehr sehr" are normal German
            if n == 1 and (toks[a[0]] in EMPHASIS or words[a[0]]["text"].endswith(",")):
                continue
            drop.update(a)
            i += n - 1
            break
        i += 1
    return drop


def is_retake(first, later, near):
    """True when `later` is another attempt at `first`."""
    if not first or not later:
        return False
    if len(first) >= (3 if near else 4) and similarity(first, later) >= (0.7 if near else 0.8):
        return True
    # broken off and started again: the first words match, then it goes on further
    return (near and 2 <= len(first) <= len(later)
            and coverage(later[:len(first) + 2], first) >= 0.8) or (
            near and len(first) == 1 and len(later) > 1 and first[0] == later[0])


def script_line(tokens, script):
    """Index of the script line these words are a take of, None when they are free."""
    score, k = max(((similarity(tokens, s), k) for k, s in enumerate(script)), default=(0.0, None))
    return k if score >= 0.6 else None


def tight_spans(words, sentences=()):
    """Word spans to keep from a freely spoken take: no repeats, no stutters, no pauses.

    With the script lines at hand two takes of the same line are found however far apart they
    are, and two different lines that sound alike are not mistaken for a retake."""
    script = [norm(s) for s in sentences]
    toks = ["".join(norm(w["text"])) for w in words]
    drop = stutters(words, toks)
    units, cur = [], []
    for k, w in enumerate(words):
        if k in drop:
            continue
        if cur and (float(w["start"]) - float(words[cur[-1]]["end"]) >= TIGHT_GAP
                    or words[cur[-1]]["text"].endswith((".", "?", "!"))):
            units.append(cur)
            cur = []
        cur.append(k)
    if cur:
        units.append(cur)
    said = [[toks[k] for k in u if toks[k]] for u in units]
    line = [script_line(t, script) for t in said]
    for n, u in enumerate(units):
        for d, v in enumerate(range(n + 1, len(units) if line[n] is not None else min(n + 4, len(units)))):
            if None not in (line[n], line[v]):
                # two halves of one line share the line but hardly a word
                again = line[n] == line[v] and similarity(said[n], said[v]) >= 0.4
            else:
                again = d < 3 and is_retake(said[n], said[v], d == 0)
            if again:
                drop.update(u)
                log(f"  retake     {float(words[u[0]]['start']):7.2f}s  "
                    f"{' '.join(words[k]['text'] for k in u)[:70]}")
                break
    spans = []
    for k, w in enumerate(words):
        if k in drop:
            continue
        if spans and spans[-1][1] == k and float(w["start"]) - float(words[k - 1]["end"]) < TIGHT_GAP:
            spans[-1][1] = k + 1
        else:
            spans.append([k, k + 1])
    return [(i, j) for i, j in spans]


def split_pauses(words, spans):
    """Cut every longer pause out of the chosen ranges and join ranges that run on without one."""
    out = []
    for i, j in spans:
        for k in range(i, j):
            if out and out[-1][1] == k and float(words[k]["start"]) - float(words[k - 1]["end"]) < TIGHT_GAP:
                out[-1][1] = k + 1
            else:
                out.append([k, k + 1])
    return [(i, j) for i, j in out]


QUIET_DB, EDGE_MAX, EDGE_STEP = -40.0, 0.3, 0.02
TAKE_EDGE = 1.2      # a picked take: numbers ("2026") come up to 0.7 s late in the transcript
END_AIR = 0.8        # the last clip runs on this long after the last word


def quiet_edges(clips, spans, words, wav, reach=EDGE_MAX, end_air=0.0):
    """ASR word times are often late or early: move a cut that sits in speech outwards
    into the silence, at most `reach` seconds and never onto a neighbouring word.
    end_air: seconds of silence to keep after the last word of the reel."""
    import numpy as np
    import soundfile as sf
    x, sr = sf.read(str(wav), dtype="float32")

    def loud(a):
        s = x[int(max(0.0, a) * sr):int(max(0.0, a + 0.03) * sr)]
        return len(s) > 0 and 20 * np.log10(np.sqrt(np.mean(s ** 2)) + 1e-9) > QUIET_DB

    for c, (i, j) in zip(clips, spans):
        low = float(words[i - 1]["end"]) if i > 0 else 0.0
        high = float(words[j]["start"]) if j < len(words) else len(x) / sr
        t0, t1 = c["in"], c["out"]
        while loud(t0) and c["in"] - t0 < reach and t0 - EDGE_STEP >= low:
            t0 -= EDGE_STEP
        while loud(t1 - 0.03) and t1 - c["out"] < reach and t1 + EDGE_STEP <= high:
            t1 += EDGE_STEP
        if c is clips[-1]:
            stop = min(high - 0.03, t1 + max(0.0, end_air - TAIL_OUT))
            while t1 + EDGE_STEP <= stop and not loud(t1):
                t1 += EDGE_STEP
        c["in"], c["out"] = round(max(0.0, t0), 3), round(t1, 3)


SPEED = 1.1          # the creator's standard tempo for scripted recordings
MIN_SHOT = 1.5       # seconds a zoom stays at least


def zoom_jumps(clips, zoom, min_shot=0.0):
    """Hard jumps wide / tight at the cuts, hook wide. Cuts right after a jump keep the zoom."""
    tight, shown = False, 0.0
    for k, c in enumerate(clips):
        if k and shown >= min_shot:
            tight, shown = not tight, 0.0
        c["zoom"] = zoom if tight else 1.0
        shown += c["out"] - c["in"]


def polish_captions(caps):
    """The transcript marks breaks with dashes and starts a retake in lower case."""
    start = True
    for c in caps:
        for w in c["words"]:
            w["w"] = w["w"].strip("—– ")
            if start and w["w"]:
                w["w"] = w["w"][0].upper() + w["w"][1:]
            start = w["w"].endswith((".", "!", "?")) if w["w"] else start
        c["words"] = [w for w in c["words"] if w["w"]]
        c["text"] = " ".join(w["w"] for w in c["words"])


# --- safe zones ----------------------------------------------------------------
# Instagram crops the preview to 4:5 / 3:4 and covers the bottom with its own text:
# everything that must be read sits between y 285 and y 1600 (of 1920).
CAP_MIN, CAP_DEFAULT, CAP_MAX = 0.667, 0.70, 0.74    # lower third
CTA_Y = 1500


def place_text(lay, clips, face, zoom):
    """Captions below the chin (lower third); punch-ins grow from the top of the head
    so it never moves up into the hook. -> warning text or ""."""
    cap, warn = CAP_DEFAULT, ""
    if face:
        top, bottom = face
        for c in clips:
            c["zy"] = round(top, 3)
        chin = top + (bottom - top) * zoom
        cap = min(max(chin + 0.05, CAP_MIN), CAP_MAX)
        if chin + 0.02 > cap:
            warn = "Gesicht sehr tief/groß: Untertitel am Kinn prüfen"
        if top * 1920 < 520:
            warn = "Kopf sehr weit oben: Hook-Box prüfen, beim nächsten Mal mehr Luft über dem Kopf"
    lay["caption"]["y_body"] = lay["caption"]["y_full"] = int(round(cap * 1920))
    if lay.get("pill"):
        lay["pill"]["y"] = CTA_Y
    return warn


# --- steps -------------------------------------------------------------------
def probe(src):
    w, h = platform_compat.display_size(src)
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", src], "probe")
    return int(w), int(h), float(r.stdout.strip())


def prepare_source(src, wd, force):
    w, h = (int(v) for v in platform_compat.display_size(src))
    webm = Path(src).suffix.lower() in (".webm", ".mkv")
    log(f"source {w}x{h}{' (browser recording)' if webm else ''}")
    if h >= w and not webm:
        return os.path.abspath(src)
    out = wd / "source_9x16.mp4"
    if out.exists() and not force:
        return str(out)
    # Browser recordings (MediaRecorder WebM) have no duration header and a
    # variable frame rate: always rewrite them as constant-30p MP4 + AAC.
    vf = []
    if w > h:
        cw = int(h * 9 / 16) // 2 * 2
        vf.append(f"crop={cw}:{h}")
        log(f"landscape -> center crop {cw}x{h} (native, no scaling)")
        ow = cw
    else:
        ow = w
    if webm:
        vf.append("fps=30")
    enc = platform_compat.pick_video_encoder("hevc_final", ow, h)
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, *(["-vf", ",".join(vf)] if vf else []),
         *enc, *(["-c:a", "aac", "-b:a", "256k", "-ar", "48000"] if webm else ["-c:a", "copy"]),
         "-movflags", "+faststart", str(out)], "normalize source")
    return str(out)


def prepare_audio(src, wd, env, force):
    for rate, name in ((16000, "audio16k.wav"), (48000, "audio48k.wav")):
        if force or not (wd / name).exists():
            # on the presentation axis: the sound track of a recording may start later than the picture
            run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-af", "aresample=async=1:first_pts=0",
                 "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", str(wd / name)], name)
    if force or not (wd / "words_aai.json").exists():
        if not env.get("AAI_KEY"):
            raise SystemExit("[reel] AAI_KEY missing (.env)")
        log("AssemblyAI transcription ...")
        run([PY, str(HERE / "transcribe_aai.py"), str(wd / "audio16k.wav"), str(wd)], "transcribe", env)
    if force or not (wd / "pause_map.json").exists():
        run([PY, str(HERE / "pause_map.py"), str(wd), "--src", src], "pause_map")


def utterances(words, gap):
    out, cur = [], []
    for w in words:
        if cur and float(w["start"]) - float(cur[-1]["end"]) >= gap:
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def best_suffix(take, sent_tokens):
    """Trim a false start inside one take: latest word index from which the
    rest still matches the sentence (almost) as well as the whole take."""
    full = coverage(norm(" ".join(w["text"] for w in take)), sent_tokens)
    best_k = 0
    for k in range(1, len(take)):
        rest = norm(" ".join(w["text"] for w in take[k:]))
        if coverage(rest, sent_tokens) >= full - 0.04 and len(rest) >= 0.6 * len(sent_tokens):
            best_k = k
    return take[best_k:], full


def select_without_script(utts):
    keep = []
    for k, u in enumerate(utts):
        toks = norm(" ".join(w["text"] for w in u))
        if len(toks) < 2:
            continue
        nxt = norm(" ".join(w["text"] for w in utts[k + 1])) if k + 1 < len(utts) else []
        if nxt and similarity(toks, nxt) > 0.6:
            log(f"  retake     {float(u[0]['start']):7.2f}s  {' '.join(w['text'] for w in u)[:70]}")
            continue
        keep.append(u)
    return keep


def snap_bounds(take, pauses, dur, prev_end=None, next_start=None):
    """Cut inside the measured silence around the take, never inside speech."""
    t0, t1 = float(take[0]["start"]) - LEAD_IN, float(take[-1]["end"]) + TAIL_OUT
    # neighbouring words that are NOT part of this take must stay outside
    if prev_end is not None:
        t0 = max(t0, min(float(take[0]["start"]) - 0.02, prev_end + 0.03))
    if next_start is not None:
        t1 = min(t1, max(float(take[-1]["end"]) + 0.02, next_start - 0.03))
    for a, b in pauses:
        if a <= float(take[0]["start"]) <= b + 0.05:      # onset just after a pause
            t0 = max(t0, a)
        if a - 0.05 <= float(take[-1]["end"]) <= b:
            t1 = min(t1, b)
    return max(0.0, t0), min(dur, t1)


def layout(hook, cta):
    return {
        "video_yoff": 0,
        "card": {"w": 1080, "h": 960, "x": 0, "y": 0},
        "title": dict(copy.deepcopy(HOOK_STD), lines=[hook] if hook.strip() else [], font=str(FONTS / "Inter-ExtraBold.ttf")),
        "pill": {"text": cta, "font": str(FONTS / "Inter-ExtraBold.ttf"), "size": 50,
                 "y": 1640, "bg": GOLD, "fg": [6, 6, 7], "from_end_s": 3.0} if cta else {},
        "hook": {},
        "audio": {"mode": "peak", "target_peak_db": -1.5},
        "caption": {"font": str(FONTS / "Inter-SemiBold.ttf"), "size": 44, "uppercase": False,
                    "text": [255, 255, 255], "stroke": 0, "shadow": 3, "hot_style": "none",
                    "y_body": 1060, "y_full": 1060, "lead_s": 0.05},
        "reel": {"style": "brianmark-v1"},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("workdir")
    ap.add_argument("--script")
    ap.add_argument("--hook")
    ap.add_argument("--cta")
    ap.add_argument("--gap", type=float, default=0.9)
    ap.add_argument("--zoom", type=float, default=1.2)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--tight", action="store_true",
                    help="free recording: cut repeats, stutters and every longer pause")
    ap.add_argument("--splits", default="",
                    help="comma separated source times (s) where a new shot starts: zoom jump there too")
    ap.add_argument("--layout", choices=["single", "split"], default="single",
                    help="split = video call stacked (person top, person bottom): text over the seam area")
    a = ap.parse_args()

    wd = Path(a.workdir).resolve()
    wd.mkdir(parents=True, exist_ok=True)
    env = load_env()
    meta, sentences = parse_script(a.script) if a.script else ({}, [])
    if sentences:
        log(f"script: {len(sentences)} sentences")

    src = prepare_source(os.path.abspath(a.video), wd, a.force)
    prepare_audio(src, wd, env, a.force)
    _, _, dur = probe(src)

    words = json.loads((wd / "words_aai.json").read_text(encoding="utf-8"))
    pauses = json.loads((wd / "pause_map.json").read_text(encoding="utf-8")).get("pauses", [])
    picked = None
    if sentences:
        spans, picked = reel_takes.pick(words, sentences, wd, tight_spans)
        spans = split_pauses(words, spans)
    elif a.tight:
        spans = tight_spans(words)
        log(f"{len(words)} words -> {len(spans)} clips (free recording)")
    else:
        utts = utterances(words, a.gap)
        log(f"{len(words)} words -> {len(utts)} takes (gap >= {a.gap}s)")
        keep = select_without_script(utts)
        pos = {id(w): k for k, w in enumerate(words)}
        spans = [(pos[id(u[0])], pos[id(u[-1])] + 1) for u in keep]
    if not spans:
        raise SystemExit("[reel] no usable takes found")
    takes = [words[i:j] for i, j in spans]

    clips = []
    for t, (i, j) in zip(takes, spans):
        t0, t1 = snap_bounds(t, pauses, dur,
                             float(words[i - 1]["end"]) if i > 0 else None,
                             float(words[j]["start"]) if j < len(words) else None)
        clips.append({"id": t[0]["id"], "in": round(t0, 3), "out": round(t1, 3), "gain": 0,
                      "zoom": 1.0, "zx": 0.5, "zy": 0.38})
    if picked or a.tight:
        quiet_edges(clips, spans, words, wd / "audio48k.wav",
                    *((TAKE_EDGE, END_AIR) if picked else ()))
    # extra shot boundaries (reel from a long video: one per selected passage)
    for t in sorted(float(x) for x in a.splits.split(",") if x.strip()):
        for k, c in enumerate(clips):
            if c["in"] + 0.5 < t < c["out"] - 0.5:
                nxt = next((w for w in words if float(w["start"]) >= t - 0.05), None)
                clips[k:k + 1] = [dict(c, out=round(t, 3)), dict(c, id=nxt["id"] if nxt else c["id"], **{"in": round(t, 3)})]
                break
    zoom_jumps(clips, a.zoom, MIN_SHOT if picked else 0.0)
    # sentences spoken back to back: never play the same audio twice
    for c1, c2 in zip(clips, clips[1:]):
        if c1["out"] > c2["in"] and c1["in"] < c2["in"]:
            mid = round((c1["out"] + c2["in"]) / 2, 3)
            c1["out"], c2["in"] = mid, mid
    speed = SPEED if picked else 1.0
    total = sum(c["out"] - c["in"] for c in clips) / speed
    log(f"{len(clips)} clips, reel length {total:.1f}s (raw {dur:.1f}s)")

    first = re.split(r"(?<=[.!?])\s", " ".join(w["text"] for w in words[spans[0][0]:spans[0][0] + 12]))[0]
    if a.hook is not None:                      # --hook "" = no text over the head
        hook = a.hook.strip()
    else:
        hook = meta.get("hook") or (sentences[0] if sentences else " ".join(first.split()[:8]))
    cta = a.cta if a.cta is not None else meta.get("cta", studio_profil.P["cta"])

    project = dict({"timeline_clips": clips}, **({"speed": speed} if speed != 1.0 else {}))
    atomic_json(wd / "cockpit_overrides.json", project)
    atomic_json(wd / "segments_v5_repaired.json",
                {"segments": [{"first_id": c["id"], "in": c["in"], "out": c["out"]} for c in clips]})
    # cockpit expects a list of seam results; reel mode has no seam QA
    if not isinstance(json.loads((wd / "qa_stage_a.json").read_text(encoding="utf-8"))
                      if (wd / "qa_stage_a.json").exists() else None, list):
        atomic_json(wd / "qa_stage_a.json", [])
    lay = layout(hook, cta)
    warn = ""
    if a.layout == "single":
        face = face_box(src, wd)
        look = reel_look.create(src, clips, face, wd)
        if look:
            lay["look"] = look
            warn = reel_look.frame(lay, clips, face, probe(src)[0], a.zoom)
            log(f"look: colour {look['gain']} x {look['exposure']}, zoom {clips[0]['zoom']}")
        else:
            warn = place_text(lay, clips, (face[1], face[3]) if face else None, a.zoom)
        atomic_json(wd / "cockpit_overrides.json", project)
        if warn:
            log(f"WARNING: {warn}")
    warn = " · ".join(x for x in (warn, (picked or {}).get("note")) if x)
    if a.layout == "split":
        # hook above the head of the top person, captions on his chest,
        # CTA on the chest of the bottom one; zoom anchored at the top edge so
        # the tight shot never pushes the head into the hook
        lay["title"].update({"y": 170, "size": 46, "line_h": 76, "max_w": 1000, "fill": [0, 0, 0],
                             "stroke": 0, "shadow": 0, "box": {"bg": [255, 255, 255]}})
        # one sentence per line reads cleaner than a wrap in the middle
        lay["title"]["lines"] = [s.strip() for s in re.split(r"(?<=[.!?])\s+", hook) if s.strip()] or [hook]
        lay["caption"]["y_body"] = lay["caption"]["y_full"] = 800
        for c in clips:
            c["zy"] = 0.0
        atomic_json(wd / "cockpit_overrides.json", project)
        if lay.get("pill"):
            lay["pill"]["y"] = 1600
    reel_look.drop_stale_proxy(wd, lay)
    atomic_json(wd / "sf_layout.json", lay)
    atomic_json(wd / "cockpit.json", {"src_video": src, "segments": "segments_v5_repaired.json",
                                      "qa": "qa_stage_a.json", "port": 8766})
    run([PY, str(HERE / "captions_from_words.py"), str(wd)], "captions")
    caps = json.loads((wd / "captions_sf.json").read_text(encoding="utf-8"))
    if picked:
        polish_captions(caps)
    for c in caps:
        c["size"] = lay["caption"]["size"]
    atomic_json(wd / "captions_sf.json", caps)
    atomic_json(wd / "reel.json", {"video": os.path.abspath(a.video), "source": src,
                                   "script": os.path.abspath(a.script) if a.script else None,
                                   "hook": hook, "cta": cta, "clips": len(clips),
                                   "duration": round(total, 2), "missing_sentences": [],
                                   "takes": picked, "warning": warn})
    log(f"hook: {hook}")
    log(f"done: {wd}")


if __name__ == "__main__":
    main()
