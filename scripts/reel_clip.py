#!/usr/bin/env python3
"""Reel from a long video (2026-11-15): interview / podcast / talk -> 9:16 clip source.

Steps (each skipped when its output already exists):
  1  long16k.wav + local faster-whisper (word timestamps). The audio of the
     long video never leaves the machine.
  2  clip.json: headless reel-skripter reads the timestamped transcript and
     picks the strongest passage (1-6 ranges), title, 3 hooks, CTA, caption.
  3  clip_src.mp4: the ranges cut from the original (accurate input seek),
     cropped to 9:16 at the chosen x position, concatenated.
     words_aai.json is written for the clip timeline, so reel_build.py reuses
     it and does not transcribe again.

Afterwards the server runs reel_build.py on clip_src.mp4 (pause cut, zoom,
hook, captions) exactly like a recorded reel.

Usage: reel_clip.py <long video> <workdir> <reel dir> [--reselect]
  Without --reselect an existing clip.json is reused (edit it by hand to move ranges).
  reel dir holds clip_request.json {focus, cropx, maxlen} and gets
  clip.json, skript.md, caption.txt, notizen.md, status.json.
"""
import studio_profil
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VAULT = studio_profil.VAULT
MODEL = os.environ.get("REEL_WHISPER_MODEL", "medium")
LEAD_IN, TAIL_OUT = 0.15, 0.25
# files of the previous clip that must not survive a new clip_src.mp4
STALE = ("audio16k.wav", "audio48k.wav", "pause_map.json", "source_9x16.mp4", "edit_intra_main.mp4",
         "cockpit_overrides.json", "captions_sf.json", "proxy.mp4", "reel.json", "sf_layout.json")


def log(msg):
    print(f"[clip] {msg}", flush=True)


def status(reel_dir, state, msg):
    p = Path(reel_dir) / "status.json"
    tmp = p.with_name("status.json.tmp")
    tmp.write_text(json.dumps({"state": state, "msg": msg, "updated": time.time()}, ensure_ascii=False),
                   encoding="utf-8")
    os.replace(tmp, p)
    log(f"{state}: {msg}")


def write_json(p, v):
    p = Path(p)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def run(cmd, label):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        sys.stderr.write((r.stderr or "")[-3000:])
        raise SystemExit(f"[clip] {label} failed (rc={r.returncode})")
    return r


def fmt(t):
    return f"{int(t // 60):02d}:{t % 60:04.1f}"


# --- 1 transcript -------------------------------------------------------------
def transcribe(src, wd):
    out = wd / "long_words.json"
    if out.exists():
        return json.loads(out.read_text(encoding="utf-8"))
    wav = wd / "long16k.wav"
    if not wav.exists():
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-af", "aresample=async=1:first_pts=0",
             "-ac", "1", "-ar", "16000",
             "-c:a", "pcm_s16le", wav], "extract audio")
    import soundfile as sf
    from faster_whisper import WhisperModel
    x, sr = sf.read(str(wav), dtype="float32", always_2d=True)
    total = len(x) / sr
    log(f"faster-whisper {MODEL} (lokal) auf {total / 60:.1f} min Audio ...")
    model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 8)
    segs, _ = model.transcribe(x.mean(axis=1), language="de", beam_size=5, word_timestamps=True,
                               vad_filter=True, condition_on_previous_text=False)
    words, segments, last = [], [], 0.0
    for s in segs:
        seg_words = [w for w in (s.words or []) if w.word.strip()]
        for w in seg_words:
            words.append({"id": f"w{len(words)}", "text": w.word.strip(), "start": round(w.start, 3),
                          "end": round(max(w.end, w.start + 0.02), 3), "conf": round(w.probability, 2)})
        if seg_words:
            segments.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
        if s.end - last > 120:
            last = s.end
            log(f"  {fmt(s.end)} / {fmt(total)}")
    if not words:
        raise SystemExit("[clip] keine Sprache im Video gefunden")
    write_json(wd / "long_segments.json", segments)
    write_json(out, words)
    wav.unlink(missing_ok=True)
    log(f"{len(words)} Wörter transkribiert")
    return words


def transcript_text(wd):
    segs = json.loads((wd / "long_segments.json").read_text(encoding="utf-8"))
    lines = [f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segs]
    p = wd / "long_transcript.txt"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# --- 2 selection --------------------------------------------------------------
PROMPT = """AUTO-MODUS aus dem REEL-Tab. §NAME§ wartet nicht im Chat: keine Rückfragen, du entscheidest selbst.

Aufgabe: Aus einem langen Video (z. B. Interview mit einem Klienten, Podcast, Vortrag) ein Instagram-Reel schneiden.
Transkript mit Zeitstempeln in Sekunden: {transcript}
(Eine Zeile pro Abschnitt: [start-ende] Text. Sprecher sind NICHT markiert: erkenne Fragen des Interviewers am Inhalt.)

Fokus von §NAME§: {focus}
Ziellänge: {minlen} bis {maxlen} Sekunden gesprochener Inhalt.

1. Lies das ganze Transkript. Finde die EINE Passage mit der stärksten Wirkung für §NAME§s Zielgruppe
   (§ZIELGRUPPE§): konkretes Ergebnis, Vorher/Nachher, ein Aha-Moment,
   eine ehrliche Aussage, die stoppt. Der erste Satz muss allein schon fesseln.
2. Wähle 1 bis 6 Zeitbereiche (ranges), außer §NAME§s Fokus verlangt etwas anderes. Mehrere nur, wenn sie zusammen eine klare Mini-Story ergeben
   (z. B. Problem -> Wendepunkt -> Ergebnis). Interviewer-Fragen raus, außer sie sind nötig fürs Verständnis.
   Jeder Bereich beginnt am Anfang und endet am Ende eines vollständigen Satzes. Nimm die Zeitstempel aus dem Transkript.
   Reihenfolge der ranges = Reihenfolge im Reel.
3. Schreib in der Stimme aus stimme.md: 3 unterschiedliche "Text im Bild"-Hooks (je max. 8 Wörter, verschiedene Hook-Typen,
   der Hook steht das ganze Reel über dem Video), deinen Favoriten als hook, eine CTA (Standard "§CTA§")
   und eine fertige Caption. Keine Namen oder Gesundheitsdetails des Klienten in Hook oder Caption, die nicht im Clip selbst gesagt werden.
4. Schreib GENAU EINE Datei: {out}
   Inhalt (gültiges JSON, UTF-8):
   {{"title": "...", "hooks": ["...", "...", "..."], "hook": "...", "cta": "...", "caption": "...",
     "ranges": [{{"start": 12.3, "end": 41.0, "warum": "..."}}],
     "notizen": "Warum diese Stelle, schwächste Stelle, Wegklick-Risiko, 1-2 Alternativ-Stellen mit Zeitstempel"}}
5. Keine anderen Dateien schreiben. Antworte am Ende nur mit "FERTIG: <Titel>".
"""
PROMPT = studio_profil.fill(PROMPT)


def claude_exe():
    for c in (shutil.which("claude"), *(str(Path.home() / ".local" / "bin" / n) for n in ("claude.exe", "claude")),
              "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if c and Path(c).exists():
            return c
    raise SystemExit("[clip] claude CLI nicht gefunden")


def select(wd, reel_dir, req, words):
    out = reel_dir / "clip.json"
    if out.exists():
        return json.loads(out.read_text(encoding="utf-8"))
    tp = transcript_text(wd)
    maxlen = int(req.get("maxlen") or 60)
    prompt = PROMPT.format(transcript=tp, out=out, focus=req.get("focus") or "(keiner, finde selbst die stärkste Stelle)",
                           minlen=max(15, maxlen // 2), maxlen=maxlen)
    log("reel-skripter wählt die stärkste Stelle ...")
    with open(reel_dir / "agent.log", "w", encoding="utf-8") as lf:
        r = subprocess.run([claude_exe(), "-p", "--agent", "reel-skripter",
                            "--allowedTools", "Read,Write,Skill",
                            "--add-dir", str(VAULT), str(wd)],
                           input=prompt, text=True, encoding="utf-8", cwd=str(VAULT),
                           stdout=lf, stderr=subprocess.STDOUT, timeout=1800,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not out.exists():
        tail = (reel_dir / "agent.log").read_text(encoding="utf-8", errors="replace").strip()[-300:]
        raise SystemExit(f"[clip] kein clip.json (rc={r.returncode}): {tail}")
    clip = json.loads(out.read_text(encoding="utf-8"))
    validate(clip, words, maxlen)
    return clip


def validate(clip, words, maxlen):
    end = float(words[-1]["end"])
    rs = clip.get("ranges") or []
    if not rs:
        raise SystemExit("[clip] clip.json ohne ranges")
    for r in rs:
        a, b = float(r["start"]), float(r["end"])
        if not (0 <= a < b <= end + 1):
            raise SystemExit(f"[clip] ungültiger Bereich {a}-{b} (Video {end:.0f}s)")
    total = sum(float(r["end"]) - float(r["start"]) for r in rs)
    if total > maxlen * 1.6:
        raise SystemExit(f"[clip] Auswahl {total:.0f}s ist viel länger als {maxlen}s")


# --- 3 cut ----------------------------------------------------------------------
def snap(words, a, b):
    """Range -> (t0, t1, word slice) on word boundaries, cut inside the silence."""
    idx = [k for k, w in enumerate(words) if w["start"] >= a - 0.12 and w["end"] <= b + 0.12]
    if not idx:
        raise SystemExit(f"[clip] keine Wörter in {a:.1f}-{b:.1f}")
    i, j = idx[0], idx[-1] + 1
    t0 = words[i]["start"] - LEAD_IN
    t1 = words[j - 1]["end"] + TAIL_OUT
    if i > 0:
        t0 = max(t0, words[i - 1]["end"] + 0.03)
    if j < len(words):
        t1 = min(t1, words[j]["start"] - 0.03)
    return max(0.0, t0), t1, words[i:j]


def content_box(src, at):
    """Picture area without black bars (cropdetect) -> (w, h, x, y)."""
    r = subprocess.run(["ffmpeg", "-ss", f"{at:.1f}", "-i", src, "-frames:v", "12",
                        "-vf", "cropdetect=limit=24:round=2", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    import re
    m = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
    return tuple(int(v) for v in m[-1]) if m else None


def split_filter(src, at):
    """Video call side by side (Zoom, Riverside): left tile on top, right tile
    below, each cropped to 9:8 -> 1080x1920."""
    box = content_box(src, at)
    if not box:
        raise SystemExit("[clip] Split: Bildbereich nicht erkannt")
    cw, ch, cx, cy = box
    tw = cw // 2
    sw = min(tw, int(ch * 9 / 8)) // 2 * 2
    off = (tw - sw) // 2
    log(f"Split: Bildbereich {cw}x{ch}+{cx}+{cy}, Kacheln je {sw}x{ch} -> oben links, unten rechts")
    # "@" is replaced by the input index, filter labels must be unique per input
    return (f"split[t@][b@];[t@]crop={sw}:{ch}:{cx + off}:{cy},scale=1080:960[t2@];"
            f"[b@]crop={sw}:{ch}:{cx + tw + off}:{cy},scale=1080:960[b2@];[t2@][b2@]vstack")


def cut(src, wd, clip, words, cropx):
    out = wd / "clip_src.mp4"
    spans = [snap(words, float(r["start"]), float(r["end"])) for r in clip["ranges"]]
    w, h = (int(v) for v in platform_compat.display_size(src))
    vf = ""
    ow, oh = w, h
    if cropx == "split" and w > h:
        vf = split_filter(src, spans[0][0] + 1) + ","
        ow, oh = 1080, 1920
    elif w > h:
        cropx = float(cropx)
        cw = int(h * 9 / 16) // 2 * 2
        x = int(min(max(cropx * w - cw / 2, 0), w - cw)) // 2 * 2
        vf = f"crop={cw}:{h}:{x}:0,"
        ow = cw
        log(f"Querformat {w}x{h} -> 9:16 Ausschnitt {cw}x{h} bei x={x}")
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for t0, t1, _ in spans:
        cmd += ["-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}", "-i", src]
    fc = "".join(f"[{k}:v:0]{vf.replace('@', str(k))}setpts=PTS-STARTPTS,setsar=1[v{k}];[{k}:a:0]asetpts=PTS-STARTPTS,"
                 f"aresample=48000[a{k}];" for k in range(len(spans)))
    fc += "".join(f"[v{k}][a{k}]" for k in range(len(spans))) + f"concat=n={len(spans)}:v=1:a=1[v][a]"
    enc = platform_compat.pick_video_encoder("hevc_final", ow, oh)
    cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", *enc,
            "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-movflags", "+faststart", out]
    run(cmd, "cut clip")

    # word timeline of the clip -> reel_build reuses it instead of transcribing
    clip_words, off = [], 0.0
    for t0, t1, ws in spans:
        for x in ws:
            clip_words.append({"id": f"w{len(clip_words)}", "text": x["text"],
                               "start": round(x["start"] - t0 + off, 3), "end": round(x["end"] - t0 + off, 3),
                               "conf": x.get("conf", 1)})
        off += t1 - t0
    write_json(wd / "words_aai.json", clip_words)
    log(f"{len(spans)} Bereich(e), Clip {off:.1f}s")
    return out, spans


def write_reel_files(reel_dir, clip, spans):
    hooks = [h.replace("||", "|").strip() for h in clip.get("hooks") or [] if h.strip()]
    hook = (clip.get("hook") or (hooks[0] if hooks else "")).strip()
    fm = [f"title: {clip.get('title') or 'Reel aus Video'}", "mode: clip"]
    fm += [f"hook: {hook}"] if hook else []
    fm += [f"hooks: {' || '.join(hooks)}"] if hooks else []
    fm += [f"cta: {clip['cta']}"] if clip.get("cta") else []
    body = [" ".join(w["text"] for w in ws) for _, _, ws in spans]
    (reel_dir / "skript.md").write_text("---\n" + "\n".join(fm) + "\n---\n\n" + "\n".join(body) + "\n",
                                        encoding="utf-8")
    if clip.get("caption"):
        (reel_dir / "caption.txt").write_text(clip["caption"].strip() + "\n", encoding="utf-8")
    ranges = "\n".join(f"- {fmt(t0)} bis {fmt(t1)}: {r.get('warum', '')}"
                       for (t0, t1, _), r in zip(spans, clip["ranges"]))
    (reel_dir / "notizen.md").write_text(f"STELLEN IM ORIGINAL\n{ranges}\n\n{clip.get('notizen', '')}".strip() + "\n",
                                         encoding="utf-8")
    return hook, clip.get("cta", "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("workdir")
    ap.add_argument("reel_dir")
    ap.add_argument("--reselect", action="store_true", help="let the agent pick a new passage")
    a = ap.parse_args()
    src = os.path.abspath(a.video)
    wd, rd = Path(a.workdir).resolve(), Path(a.reel_dir).resolve()
    wd.mkdir(parents=True, exist_ok=True)
    req = json.loads((rd / "clip_request.json").read_text(encoding="utf-8"))

    # a new upload invalidates transcript and selection
    stamp = {"video": src, "size": os.path.getsize(src)}
    if json.loads((wd / "long_source.json").read_text(encoding="utf-8")
                  if (wd / "long_source.json").exists() else "{}") != stamp:
        for f in ("long_words.json", "long_segments.json", "long16k.wav", "clip_src.mp4"):
            (wd / f).unlink(missing_ok=True)
        (rd / "clip.json").unlink(missing_ok=True)
        write_json(wd / "long_source.json", stamp)
    if a.reselect:
        (rd / "clip.json").unlink(missing_ok=True)

    status(rd, "transkribiert", "lokal mit Whisper, bei langen Videos einige Minuten")
    words = transcribe(src, wd)
    if not (rd / "clip.json").exists():
        status(rd, "wählt aus", "reel-skripter sucht die stärkste Stelle + Hooks")
    clip = select(wd, rd, req, words)
    validate(clip, words, int(req.get("maxlen") or 60))

    status(rd, "schneidet", "Clip wird aus dem Original geschnitten")
    for f in STALE:
        (wd / f).unlink(missing_ok=True)
    out, spans = cut(src, wd, clip, words, req.get("cropx", 0.5))
    hook, cta = write_reel_files(rd, clip, spans)
    bounds, acc = [], 0.0
    for t0, t1, _ in spans[:-1]:
        acc += t1 - t0
        bounds.append(round(acc, 3))
    write_json(wd / "clip_result.json", {"clip_src": str(out), "hook": hook, "cta": cta,
                                         "splits": bounds,
                                         "layout": "split" if req.get("cropx") == "split" else ""})
    log(f"fertig: {out}")


if __name__ == "__main__":
    main()
