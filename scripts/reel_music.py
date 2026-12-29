#!/usr/bin/env python3
"""Free background music for a finished reel.

  reel_music.py mix <reel folder>     reads musik.json, writes final_musik.mp4

The tracks in assets/music are CC0 (library.json names the source of each one): commercial use and
passing them on are allowed, no credit needed.

final.mp4 is never touched. The voice keeps its level, only the music moves: it is set relative to the
measured loudness of the reel and dips while somebody speaks. A reel without sound gets the music alone.
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

MUSIC = Path(__file__).resolve().parent.parent / "assets" / "music"
CHOICE = "musik.json"               # {"track": id, "level": "mittel"} in the reel folder
OUT = "final_musik.mp4"
LEVELS = {"leise": 17.0, "mittel": 12.0, "laut": 7.0}     # LU below the voice in a pause; about 8 more while speaking
ALONE = -16.0                       # LUFS of the music when the reel itself has no sound
SILENT = -50.0                      # quieter than this counts as "no sound"
# words in title, hook and script -> mood, the most hits win
MOODS = {
    "hart": ("ausrede", "bullshit", "hart", "kämpf", "disziplin", "aufhör", "niemals", "wahrheit", "dreckig", "fehler",
             "schluss", "respekt", "verlier", "müll", "lüge"),
    "motivierend": ("ziel", "erfolg", "transformation", "kilo", "stolz", "geschafft", "challenge", "start", "schaff", "ceo",
                    "unternehmer", "führungskraft", "training", "muskel", "kraft"),
    "locker": ("snack", "essen", "tipp", "urlaub", "sommer", "weihnacht", "kollegen", "lustig", "spaß", "party", "alltag"),
    "ruhig": ("stress", "schlaf", "erschöpf", "müde", "angst", "ruhe", "pause", "gefühl", "familie", "schmerz", "gesund",
              "rauch", "identität", "mental"),
}
DEFAULT_MOOD = "motivierend"


def library():
    try:
        return json.loads((MUSIC / "library.json").read_text(encoding="utf-8"))["tracks"]
    except (OSError, ValueError, KeyError):
        return []


def track(tid):
    return next((t for t in library() if t["id"] == tid), None)


def suggest(text, seed=""):
    """The track that fits the words of a reel. `seed` (the reel id) spreads reels of one mood over its tracks."""
    tracks = library()
    if not tracks:
        return None
    text = (text or "").lower()
    hits = {m: sum(text.count(w) for w in words) for m, words in MOODS.items()}
    mood = max(hits, key=hits.get) if any(hits.values()) else DEFAULT_MOOD
    fit = [t for t in tracks if t["mood"] == mood] or tracks
    return fit[sum(map(ord, seed)) % len(fit)]["id"]


def base_video(folder):
    """final_sound.mp4 (with sound effects) if it belongs to the current export, else final.mp4."""
    final, sound = Path(folder) / "final.mp4", Path(folder) / "final_sound.mp4"
    return sound if sound.exists() and sound.stat().st_mtime >= final.stat().st_mtime else final


def current(folder):
    """The version with music, if it was mixed from the current export."""
    folder = Path(folder)
    out = folder / OUT
    if not (out.exists() and (folder / "final.mp4").exists() and (folder / CHOICE).exists()):
        return None
    return out if out.stat().st_mtime >= base_video(folder).stat().st_mtime else None


def _run(cmd):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        raise RuntimeError((r.stderr or "ffmpeg").strip().splitlines()[-1][-300:])
    return r


def duration(path):
    """Length of the picture (the sound of an export may be a few frames longer) and the number of audio channels."""
    out = _run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration,channels:format=duration", "-of", "json", path])
    doc = json.loads(out.stdout)
    v = next((s for s in doc["streams"] if s["codec_type"] == "video" and s.get("duration")), None)
    return float(v["duration"] if v else doc["format"]["duration"]), next((s["channels"] for s in doc["streams"] if s["codec_type"] == "audio"), 0)


def loudness(path):
    """Integrated loudness (LUFS), silence is skipped by the gate of the measurement."""
    err = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0", "-af", "ebur128=dualmono=true", "-f", "null", "-"]).stderr
    m = re.findall(r"I:\s+(-?[\d.]+|-inf|nan) LUFS", err)
    return float(m[-1]) if m and m[-1] not in ("-inf", "nan") else -70.0


def mix(video, tid, out, level="mittel"):
    t = track(tid)
    if not t:
        raise RuntimeError(f"Musiktitel {tid} gibt es nicht")
    video, out = Path(video), Path(out)
    secs, channels = duration(video)
    voice = loudness(video) if channels else -70.0
    spoken = voice > SILENT
    gain = ((voice - LEVELS[level]) if spoken else ALONE) - float(t["lufs"])
    fade = min(1.5, secs / 4)
    fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    # ffmpeg turns mono into stereo 3 dB quieter: copy the channel instead, the voice keeps its level
    both = "pan=stereo|c0=c0|c1=c0," if channels == 1 else ""
    music = (f"[1:a]{fmt},atrim=0:{secs:.3f},volume={gain:.2f}dB,afade=t=in:d=0.3,"
             f"afade=t=out:st={secs - fade:.3f}:d={fade:.3f}")
    if spoken:
        # the key is lifted to one fixed level, so quiet and loud recordings dip the music alike
        graph = (f"[0:a:0]{both}{fmt},apad,atrim=0:{secs:.3f},asplit=2[voice][k];[k]volume={-16 - voice:.2f}dB[key];{music}[m];"
                 "[m][key]sidechaincompress=threshold=0.03:ratio=3:attack=60:release=500[bed];"
                 "[voice][bed]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.891:level=0:attack=5:release=60[a]")
    else:
        graph = music + ",alimiter=limit=0.891:level=0[a]"
    part = out.with_name(out.stem + ".part.mp4")
    try:
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", video, "-stream_loop", "-1", "-i", MUSIC / t["file"],
              "-filter_complex", graph, "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "256k",
              "-t", f"{secs:.3f}", "-movflags", "+faststart", part])
        for attempt in range(40):               # Windows: a player may still hold the old version for a moment
            try:
                os.replace(part, out)
                break
            except PermissionError:
                if attempt == 39:
                    raise RuntimeError("Das alte Video ist noch in einem anderen Programm offen") from None
                time.sleep(0.1)
    finally:
        part.unlink(missing_ok=True)
    return {"track": tid, "level": level, "voice_lufs": round(voice, 1), "gain_db": round(gain, 1), "alone": not spoken}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "mix":
        raise SystemExit(__doc__)
    reel = Path(sys.argv[2])
    pick = json.loads((reel / CHOICE).read_text(encoding="utf-8"))
    if not (reel / "final.mp4").exists():
        raise SystemExit("[musik] final.mp4 fehlt: erst exportieren")
    try:
        print("[musik] FERTIG", mix(base_video(reel), pick["track"], reel / OUT, pick.get("level", "mittel")))
    except RuntimeError as e:
        raise SystemExit(f"[musik] {e}")
