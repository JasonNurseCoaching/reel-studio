#!/usr/bin/env python3
"""Baut die All-Intra-Playback-Proxys fuer ein Workdir — portabel (Mac/Win/Linux).

Ersetzt den Shell-Weg (build_intra_all.sh, Pfad-verdrahtet + stiller Skip bei
abweichendem B-Roll-Dateinamen) durch eine robuste, ueberall lauffaehige
Fassung. Warum es die Proxys braucht: Das Cockpit spielt sonst die Long-GOP-
Quelle, wo jeder Naht-Seek 250-3000 ms kostet -> Playhead stockt an jedem
Schnitt (genau das "Stocken", das mehrfach 'zurueckkam', weil neue Projekte
den Proxy nie bekamen).

Regeln (aus teuren Fehlschlaegen destilliert, siehe Kommentare):
- g=1 all-intra, -r 30 PFLICHT (VFR-Quellen melden 60/1 -> doppelte Datei)
- .part-Namen waehrend des Encodes (der Cockpit-Server mappt sonst die
  halbfertige Datei)
- TON/BILD-VERSATZ: wird am Tonsignal gemessen und nur bei echtem Versatz per
  Remux behoben. Nicht an start_time festmachen: das Feld enthaelt auch den
  AAC-Vorlauf (Blackmagic: 16 ms) und hat am 18.12. falschen Alarm ausgeloest
- Dauer-Gate am Ende

Usage:  python scripts/build_playback_proxy.py work/<name> [--only main|broll]
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import argparse
import json
import os
import subprocess
import sys

import numpy as np

RATE = 48000
MAX_OFFSET = 2.0     # seconds searched for a sound offset


def probe_timing(f):
    """(end of the picture on the presentation axis or None, has sound). ffmpeg and browsers
    move the earliest stream to 0, so the container start is taken off."""
    doc = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=start_time:stream=codec_type,start_time,duration",
         "-of", "json", f], text=True))
    base = float(doc.get("format", {}).get("start_time") or 0)
    end, sound = None, False
    for s in doc.get("streams", []):
        sound = sound or s.get("codec_type") == "audio"
        if s.get("codec_type") == "video" and end is None and s.get("duration"):
            end = float(s.get("start_time") or 0) + float(s["duration"]) - base
    return end, sound


def sound_on_axis(f, seconds):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", f, "-vn", "-af", f"aresample={RATE}:async=1:first_pts=0",
                          "-ac", "1", "-t", str(seconds), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def av_error(src, dst):
    """Seconds the sound of dst runs late (+) or early (-) against its picture, compared with src.

    Measured in the signal. The start_time fields do not tell: the priming of the AAC track shows
    up there (Blackmagic Camera: 16 ms) although the sound sits where it belongs.
    None = not measurable (no sound or silence)."""
    (end_s, sound_s), (end_d, sound_d) = probe_timing(src), probe_timing(dst)
    if not (sound_s and sound_d):
        return None
    for seconds in (60, 600):      # a recording may begin with silence
        a, b = sound_on_axis(src, seconds), sound_on_axis(dst, seconds)
        n = min(len(a), len(b))
        a, b = a[:n], b[:n]
        power = float(np.sqrt(np.sum(a ** 2) * np.sum(b ** 2)))
        if n and power / n > 1e-8:
            break
    else:
        return None
    size = 1 << int(np.ceil(np.log2(2 * n)))
    cc = np.fft.irfft(np.fft.rfft(b, size) * np.conj(np.fft.rfft(a, size)), size)
    reach = min(n - 1, int(MAX_OFFSET * RATE))
    near = np.concatenate([cc[-reach:], cc[:reach + 1]])       # lags -reach .. +reach
    k = int(np.argmax(near))
    if near[k] / power < 0.3:
        return None
    late = (k - reach) / RATE
    # cfr encoding moves the last frame by less than 1.5 frames; more than that is a lost start offset
    shift = end_d - end_s if end_s is not None and end_d is not None else 0.0
    return late - (shift if abs(shift) > 0.05 else 0.0)


def probe_dur(f):
    try:
        return float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", f], text=True).strip().splitlines()[0])
    except Exception:
        return None


def videotoolbox_filters(src, max_side):
    """Scale before rotating, then download small frames for unchanged x264 output."""
    doc = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_streams", "-of", "json", src], text=True))
    stream = doc["streams"][0]
    width, height = int(stream["width"]), int(stream["height"])
    rotation = float(next((s["rotation"] for s in stream.get("side_data_list", [])
                           if "rotation" in s), 0))
    if abs(rotation / 90 - round(rotation / 90)) > 0.001:
        raise ValueError("Videotoolbox preview requires orthogonal source rotation")
    if stream.get("pix_fmt") not in ("yuv420p", "nv12"):
        raise ValueError("Videotoolbox preview currently supports verified 8-bit sources only")
    if max_side is not None:
        factor = min(max_side / width, max_side / height)
        width = max(2, int(width * factor) // 2 * 2)
        height = max(2, int(height * factor) // 2 * 2)
    filters = [f"scale_vt=w={width}:h={height}"]
    # Display-matrix angles are counter-clockwise; neutralize metadata at input.
    direction = {90: "cclock", 180: "reversal", 270: "clock"}.get(round(rotation) % 360)
    if direction:
        filters.append("transpose_vt=dir=" + direction)
    filters.extend(["hwdownload", "format=nv12"])
    return ",".join(filters)


def look_filters(wd):
    """The colours of the quality look, so the cockpit shows what the export will look like (the light
    around the face follows the cut geometry and is only in the rendered reel)."""
    import reel_look
    try:
        with open(os.path.join(wd, "sf_layout.json"), encoding="utf-8") as f:
            look = reel_look.active(json.load(f), wd)
        with open(os.path.join(wd, "cockpit_overrides.json"), encoding="utf-8") as f:
            clips = json.load(f).get("timeline_clips") or []
    except (OSError, ValueError):
        return None
    if not look:
        return None
    plain = "+".join(f"between(t,{c['in']},{c['out']})" for c in clips if c.get("look") is False)
    lut = reel_look.lut_filter(look, wd) + (f":enable='not({plain})'" if plain else "")
    return f"{lut},{reel_look.TO_YUV.format('yuv420p')}"


def encode(src, dst, gop, extra_audio, max_side=None, hwaccel=None, crf=23, look=None):
    part = dst + ".part.mp4"
    if max_side is not None and (max_side < 240 or max_side % 2):
        raise ValueError("max_side must be an even integer >= 240")
    if not 0 <= crf <= 51:
        raise ValueError("crf must be between 0 and 51")
    input_args = []
    if hwaccel == "videotoolbox":
        input_args = ["-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld",
                      "-display_rotation:v:0", "0", "-noautorotate"]
    cmd = ["ffmpeg", "-hide_banner", "-y"] + input_args + ["-i", src,
           "-c:v", "libx264", "-g", str(gop), "-bf", "0",
           "-crf", str(crf), "-preset", "veryfast", "-tune", "fastdecode",
           "-r", "30", "-fps_mode", "cfr"] + extra_audio + \
          ["-movflags", "+faststart", "-f", "mp4", part]
    if hwaccel == "videotoolbox":
        cmd[cmd.index("-c:v"):cmd.index("-c:v")] = ["-vf", videotoolbox_filters(src, max_side)]
    elif max_side is not None:
        cmd[cmd.index("-c:v"):cmd.index("-c:v")] = [
            "-vf", f"scale={max_side}:{max_side}:force_original_aspect_ratio=decrease:force_divisible_by=2"]
    elif look:
        cmd[cmd.index("-c:v"):cmd.index("-c:v")] = ["-vf", look]
    print("[proxy] encode:", os.path.basename(src), "->", os.path.basename(dst), flush=True)
    subprocess.run(cmd, check=True)
    os.replace(part, dst)


def fix_start_relation(src, dst):
    """Ton und Bild im Proxy muessen so zueinander liegen wie in der Quelle (Remux, bitgleich)."""
    err = av_error(src, dst)
    if err is None:
        print("[proxy] Ton/Bild: kein messbarer Ton, nichts zu pruefen", flush=True)
        return
    print(f"[proxy] Ton/Bild-Versatz gemessen {err*1000:+.1f} ms", flush=True)
    if abs(err) <= 0.005:
        return
    # always delay the stream that is early: ffmpeg silently drops a negative offset
    video, audio = (["-itsoffset", f"{err:.6f}"], []) if err > 0 else ([], ["-itsoffset", f"{-err:.6f}"])
    tmp = dst + ".fix.mp4"
    subprocess.run(["ffmpeg", "-v", "error", *video, "-i", dst, *audio, "-i", dst,
                    "-map", "0:v", "-map", "1:a", "-c", "copy",
                    "-movflags", "+faststart", "-f", "mp4", "-y", tmp], check=True)
    os.replace(tmp, dst)
    err = av_error(src, dst)
    print(f"[proxy] nach Korrektur-Remux: {err*1000:+.1f} ms", flush=True)
    if abs(err) > 0.005:
        raise SystemExit("Ton/Bild-Versatz liess sich nicht beheben!")


def duration_gate(src, dst, tol=0.30):
    o, p = probe_dur(src), probe_dur(dst)
    if o is None or p is None:
        raise SystemExit("Dauer nicht messbar — Gate FAIL")
    print(f"[proxy] Dauer orig {o:.3f}s proxy {p:.3f}s diff {abs(o-p)*1000:.0f} ms", flush=True)
    if abs(o - p) > tol:
        raise SystemExit("Proxy-Dauer weicht zu stark ab — Gate FAIL")


def broll_sources(wd):
    """B-Roll-Quellen aus broll_sync.json (nicht nur der eine Standardname —
    der exakte-Dateiname-Skip hat frueher still 'FERTIG' gemeldet)."""
    doc = {}
    p = os.path.join(wd, "broll_sync.json")
    if os.path.exists(p):
        try:
            doc = json.load(open(p)) or {}
        except Exception:
            doc = {}
    srcs = doc.get("sources") or ([doc] if doc.get("file") else [])
    out = []
    for i, q in enumerate(srcs):
        f = q.get("file")
        if f and os.path.exists(f):
            out.append((f, os.path.join(
                wd, "edit_intra_broll.mp4" if i == 0 else "edit_intra_broll%d.mp4" % (i + 1))))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workdir")
    ap.add_argument("--only", choices=["main", "broll"], default=None)
    ap.add_argument("--max-side", type=int, default=None,
                    help="Optional preview-only size cap; original/export source is unchanged")
    ap.add_argument("--crf", type=int, default=23,
                    help="Playback encoding quality, lower is better (default: 23)")
    ap.add_argument("--hwaccel", choices=["videotoolbox"], default=None,
                    help="Opt-in hardware decode/scale for verified 8-bit playback sources")
    args = ap.parse_args()
    wd = os.path.abspath(args.workdir)

    src = None
    ck = os.path.join(wd, "cockpit.json")
    if os.path.exists(ck):
        try:
            src = (json.load(open(ck)) or {}).get("src_video")
        except Exception:
            pass
    if not src or not os.path.exists(src):
        kand = [f for f in os.listdir(wd) if f.startswith(".protect_main")]
        src = os.path.join(wd, kand[0]) if kand else None
    if args.only in (None, "main"):
        if not src or not os.path.exists(src):
            raise SystemExit("Quellvideo nicht gefunden (cockpit.json / .protect_main*)")
        dst = os.path.join(wd, "edit_intra_main.mp4")
        if os.path.exists(dst):
            print("[proxy] edit_intra_main.mp4 existiert — uebersprungen", flush=True)
        else:
            encode(src, dst, gop=1, extra_audio=["-c:a", "copy"], max_side=args.max_side,
                   hwaccel=args.hwaccel, crf=args.crf, look=look_filters(wd))
            fix_start_relation(src, dst)
            duration_gate(src, dst)

    if args.only in (None, "broll"):
        got = broll_sources(wd)
        if not got:
            print("[proxy] keine B-Roll-Quelle in broll_sync.json — ok", flush=True)
        for f, dst in got:
            if os.path.exists(dst):
                print(f"[proxy] {os.path.basename(dst)} existiert — uebersprungen", flush=True)
                continue
            encode(f, dst, gop=15, extra_audio=["-an"], crf=args.crf)
    print("[proxy] FERTIG", flush=True)


if __name__ == "__main__":
    main()
