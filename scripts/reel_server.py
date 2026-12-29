#!/usr/bin/env python3
"""Reel studio server (2026-11-10): REEL tab UI, phone upload (QR), reel jobs.

  http://127.0.0.1:8770/        studio (embedded in the Agentic OS REEL tab)
  http://<LAN-IP>:8770/m?k=...  phone upload page (opened via QR code)

Reels live in <vault>/content/reels/<id>/:
  skript.md      frontmatter (title, hook, cta) + one teleprompter line per sentence
  raw/<video>    recording (webcam upload or phone upload)
  status.json    {state, msg, updated}
  final.mp4      exported reel
  musik.json     chosen background track, final_musik.mp4 = export with music (reel_music.py)
Working files go to <repo>/work/reel-<id>/ (cockpit project in shortform mode).

LAN requests need the token from ~/.reel-server-token and may only use the
phone page, the reel list, the active reel, the raw upload and a dictated idea
(/api/ideas/quick). Everything else is localhost only.

Usage: reel_server.py [--port 8770] [--vault <data folder>]
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import reel_progress as rprog
import studio_profil
import reel_music
import reel_studio_extra as extra
import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
UI = HERE / "reel_ui"
PY = sys.executable
COCKPIT_PORT = 8766
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}
INSERT_DIR = "einblendungen"        # inserts (training clip, before/after photo) of a reel
INSERT_FILE = "einblendungen.json"  # {"items": [{id, file, name, kind, kw, label, at, slot}]}

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8770)
ap.add_argument("--vault", default=str(studio_profil.VAULT))
ap.add_argument("--detach", action="store_true",
                help="start the server as an independent, windowless background process and exit")
ARGS = ap.parse_args()


def detach_and_exit():
    """Relaunch this server as its own background process and return at once.

    Obsidian used to spawn the server with DETACHED_PROCESS. The venv launcher then had no
    console, so Windows gave the real interpreter a NEW console, and Windows 11 shows that as a
    Windows Terminal window. Closing that window killed the server ("Failed to fetch" in the
    REEL tab). CREATE_NO_WINDOW gives the server a console without a window instead; ffmpeg and
    the other child tools share it, so no window ever appears. The venv launcher's job allows
    silent breakaway, so the server outlives this short-lived starter and Obsidian.
    """
    try:
        socket.create_connection(("127.0.0.1", ARGS.port), 0.5).close()
        print(f"port {ARGS.port} already serves, nothing to start")
        sys.exit(0)
    except OSError:
        pass
    argv = [a for a in sys.argv[1:] if a != "--detach"]
    logf = ROOT / "work" / "reel_server.log"
    logf.parent.mkdir(parents=True, exist_ok=True)
    kw = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    with open(logf, "ab") as lf:     # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([sys.executable, str(Path(__file__).resolve())] + argv, cwd=str(ROOT),
                         stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                         env=dict(os.environ, PYTHONUTF8="1"), **kw)
    sys.exit(0)


if ARGS.detach:
    detach_and_exit()
VAULT = Path(ARGS.vault)
os.environ["REEL_VAULT"] = str(VAULT)
REELS = VAULT / "content" / "reels"
REELS.mkdir(parents=True, exist_ok=True)
TOKEN_FILE = Path.home() / ".reel-server-token"
if not TOKEN_FILE.exists():
    TOKEN_FILE.write_text(secrets.token_urlsafe(18), encoding="utf-8")
TOKEN = TOKEN_FILE.read_text(encoding="utf-8").strip()
# up to 3 heavy jobs (cut/render) at once, the rest wait in arrival order (03.12.: was one at a time)
PARALLEL = max(1, int(os.environ.get("REEL_PARALLEL") or 3))
SLOTS = rprog.Slots(PARALLEL)
STATS = rprog.Stats(REELS / ".job_stats.json")   # real step durations, for the remaining time
# a render takes ~1.3 GB RAM + 2 GB commit (measured 03.12.); the next one waits until that is free
GATE = rprog.RamGate(need_gb=float(os.environ.get("REEL_RAM_GB") or 1.3))
PROG = {}                          # reel id -> rprog.Job of its running job
RUNNING = {}                       # reel id -> job name


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))     # no packet is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def slug(text):
    s = text.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40] or "reel"


def safe_id(rid):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", rid or ""):
        raise ValueError("bad reel id")
    return rid


def rdir(rid):
    if is_yt(rid):
        return yt_dir(rid)
    return REELS / safe_id(rid)


# --- YouTube projects (28.11.) ---------------------------------------------------
# The phone page also uploads longform recordings (YouTube, interviews). They are not cut here:
# each clip lands untouched in <YT_ROOT>/<YYYY-MM-DD_Titel>/01_Rohmaterial/ for DaVinci Resolve.
# API ids are "yt-" + slug(folder name); the folder name itself keeps umlauts and capitals.
YT_ROOT = Path(os.environ.get("REEL_YT_ROOT", str(Path.home() / "Videos" / "YouTube")))
YT_SUBDIRS = ("01_Rohmaterial", "02_Projekt", "03_Export", "04_Thumbnail")
YT_RAW = YT_SUBDIRS[0]
YT_STATUS = ".upload-status.json"


def is_yt(rid):
    return str(rid or "").startswith("yt-")


def yt_id(folder_name):
    return "yt-" + slug(folder_name)


def yt_dir(rid):
    """Folder of a YouTube project id; a path that does not exist when there is none."""
    safe_id(rid)
    if YT_ROOT.is_dir():
        for p in YT_ROOT.iterdir():
            if p.is_dir() and yt_id(p.name) == rid:
                return p
    return YT_ROOT / ("~fehlt-" + rid)


def raw_dir(rid):
    return rdir(rid) / (YT_RAW if is_yt(rid) else "raw")


def status_file(rid):
    return rdir(rid) / (YT_STATUS if is_yt(rid) else "status.json")


def new_yt_project(title, day=None):
    """<YT_ROOT>/<YYYY-MM-DD>_<Titel>/ with the four standard subfolders. Reuses an existing one."""
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", (title or "").strip()).strip(" .")
    title = re.sub(r"\s+", "-", title)[:60] or "Aufnahme"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
        day = time.strftime("%Y-%m-%d")
    name = f"{day}_{title}"
    d = YT_ROOT / name
    for sub in YT_SUBDIRS:
        (d / sub).mkdir(parents=True, exist_ok=True)
    return yt_id(name)


def yt_info(rid):
    d = rdir(rid)
    raw = raw_dir(rid)
    clips = sorted((p for p in raw.iterdir() if p.suffix.lower() in VIDEO_EXT and not p.name.startswith(".")),
                   key=lambda p: p.stat().st_mtime) if raw.is_dir() else []
    st = read_json(status_file(rid), {})
    state, msg = st.get("state") or ("hochgeladen" if clips else "leer"), st.get("msg", "")
    paused = state == "lädt hoch" and st.get("part") and time.time() - st.get("updated", 0) > 30
    if paused:
        state, msg = ("hochgeladen" if clips else "leer"), "Upload pausiert bei " + msg
    return {"id": rid, "mode": "youtube", "title": d.name, "folder": str(d), "state": state, "msg": msg,
            "paused": bool(paused), "updated": st.get("updated", d.stat().st_mtime if d.exists() else 0),
            "clips": [p.name for p in clips], "raw": clips[-1].name if clips else None,
            "gb": round(sum(p.stat().st_size for p in clips) / 1e9, 2)}


def list_yt():
    if not YT_ROOT.is_dir():
        return []
    out = [yt_info(yt_id(p.name)) for p in YT_ROOT.iterdir()
           if p.is_dir() and not p.name.startswith((".", "~")) and slug(p.name) != "reel"]
    return sorted(out, key=lambda r: r.get("updated") or 0, reverse=True)


def notify(title, text):
    """Small Windows tray message on the laptop ("Video angekommen"). Never blocks or fails the upload."""
    if os.name != "nt" or os.environ.get("REEL_NO_NOTIFY"):
        return
    ps = ("Add-Type -AssemblyName System.Windows.Forms;$n=New-Object System.Windows.Forms.NotifyIcon;"
          "$n.Icon=[System.Drawing.SystemIcons]::Information;$n.Visible=$true;"
          "$n.ShowBalloonTip(8000,$env:N_T,$env:N_X,'Info');Start-Sleep 9;$n.Dispose()")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                         env=dict(os.environ, N_T=title, N_X=text), creationflags=0x08000000,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def wdir(rid):
    return ROOT / "work" / ("reel-" + safe_id(rid))


def read_json(p, d):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return d


def write_json(p, v):
    """Atomic write. On Windows the replace fails with "Zugriff verweigert" while another process
    (virus scanner, a reader) has the target open for a moment; that once killed a cut job silently
    after reel_build (27.11.). So retry for up to ~2 s before giving up."""
    p = Path(p)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(40):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def set_status(rid, state, msg=""):
    write_json(status_file(rid), {"state": state, "msg": msg, "updated": time.time()})
    log(f"[{rid}] {state} {msg}")


def parse_script(path):
    sys.path.insert(0, str(HERE))
    import reel_build
    return reel_build.parse_script(path)


def raw_video(rid):
    d = raw_dir(rid)
    if not d.is_dir():
        return None
    vids = sorted((p for p in d.iterdir() if p.suffix.lower() in VIDEO_EXT and not p.name.startswith(".")),
                  key=lambda p: p.stat().st_mtime)
    return vids[-1] if vids else None


# --- resumable phone upload ----------------------------------------------------
# iOS suspends Safari as soon as it leaves the foreground, which kills a single long PUT.
# The phone page therefore sends the video in chunks; after a pause it asks for the offset
# and continues where the laptop stopped receiving.
UPLOAD_LOCK = threading.Lock()
CHUNK_MAX = 64 << 20
DONE_TTL = 6 * 3600
PART_TTL = 24 * 3600    # an unfinished upload older than this is not coming back
MAX_CLIPS = 5           # one recording may arrive as several phone clips, joined before the cut
RAW_UPLOADS = set()     # reels with a single-request upload in progress (studio file picker)
INSERT_LOCK = threading.Lock()   # einblendungen.json: phone uploads and studio edits
PENDING_INSERTS = set()  # reels whose inserts changed while a job was running: place them after it


def uploadable(rid):
    """Only reels with a script or a clip request take recordings; hand-built folders never do."""
    d = rdir(rid)
    if is_yt(rid):
        return d.is_dir()
    return any((d / n).exists() for n in ("skript.md", "clip_request.json", GRID_FILE, FREE_FILE))


GRID_FILE = "collage.json"   # collage reel (reel_grid.py): several scenes side by side, no cut
GRID_DIR = "szenen"
FREE_FILE = "freie_aufnahme.json"   # ad-hoc take without a script: reel_build keeps everything that was said


def is_grid(rid):
    return not is_yt(rid) and (rdir(rid) / GRID_FILE).exists()


def scenes(rid):
    d = rdir(rid) / GRID_DIR
    return sorted(p.name for p in d.iterdir() if p.suffix.lower() in VIDEO_EXT) if d.is_dir() else []


def finish_scene(rid, src, name, last, auto=True):
    """One scene of a collage reel: kept as it is; the last one of a selection starts the render."""
    d = rdir(rid) / GRID_DIR
    d.mkdir(exist_ok=True)
    n = max([int(s[:3]) for s in scenes(rid) if s[:3].isdigit()] + [0]) + 1
    target = d / (f"{n:03d}-" + re.sub(r"[^A-Za-z0-9._-]", "_", name))
    os.replace(src, target)
    info = probe_video(target)
    have = len(scenes(rid))
    set_status(rid, "hochgeladen", f"{have} Szene(n) da" + ("" if have >= 3 else ", mindestens 3 nötig"))
    if auto and last and have >= 3:
        job(rid, "grid")
    return {"ok": True, "done": True, "file": target.name, "video": info, "scenes": have}


def clip_params(q):
    """Multi-clip upload: batch id (from the phone, derived from the file list), clip number, clip count.
    None for a plain single-video upload."""
    batch = (q.get("batch") or [""])[0]
    try:
        idx, count = int((q.get("idx") or ["1"])[0]), int((q.get("count") or ["1"])[0])
    except ValueError:
        raise ValueError("idx und count müssen Zahlen sein")
    add = (q.get("add") or [""])[0]
    if add not in ("", "after", "before"):
        raise ValueError("add muss after oder before sein")
    if count <= 1 and not add:
        return None
    if not re.fullmatch(r"[a-z0-9]{6,32}", batch) or not 1 <= idx <= count or count > MAX_CLIPS:
        raise ValueError(f"ungültiger Clip ({idx}/{count}, max. {MAX_CLIPS})")
    if add:     # another part of the recording that is already there (own resume slot, own folder)
        return {"batch": f"{batch}-{add}", "idx": idx, "count": count, "add": add}
    return {"batch": batch, "idx": idx, "count": count}


class ReelBusy(Exception):
    """A part cannot be added while a job works on the recording."""


def upload_clip(rid, q):
    """clip_params() plus the checks for a part that is added to the existing recording."""
    clip = clip_params(q)
    if clip and clip.get("add"):
        if is_yt(rid) or is_grid(rid) or not raw_video(rid):
            raise ValueError("Hier gibt es noch keine Aufnahme, an die ein Teil passt")
        if RUNNING.get(rid):
            raise ReelBusy("Bei diesem Reel läuft noch etwas. Bitte warten, bis es fertig ist.")
    return clip


def insert_params(q):
    """Insert upload (role=insert): keyword where it shows up, optional label on the card.
    None for the recording itself."""
    if (q.get("role") or [""])[0] != "insert":
        return None
    kw = re.sub(r"\s+", " ", (q.get("kw") or [""])[0]).strip()
    label = re.sub(r"\s+", " ", (q.get("label") or [""])[0]).strip()
    if not kw:
        raise ValueError("Stichwort fehlt: an welcher Stelle soll die Einblendung kommen?")
    if len(kw) > 80 or len(label) > 40:
        raise ValueError("Stichwort max. 80, Beschriftung max. 40 Zeichen")
    return {"kw": kw, "label": label}


def upload_ext_ok(name, ins):
    ext = Path(name).suffix.lower()
    return ext in VIDEO_EXT or (ins is not None and ext in IMAGE_EXT)


def insert_items(rid):
    return (read_json(rdir(rid) / INSERT_FILE, {}) or {}).get("items", [])


def save_insert_items(rid, items):
    write_json(rdir(rid) / INSERT_FILE, {"items": items})


DICTATE_LOCK = threading.Lock()     # one speech recognition at a time, it takes all cores
DICTATE_MAX = 40 << 20              # about 40 minutes of browser audio


def dictate(rid, data, ctype):
    """Spoken correction -> text. Runs on this laptop in its own process (frees the memory again),
    the recording is deleted afterwards."""
    w = wdir(rid)
    w.mkdir(parents=True, exist_ok=True)
    ext = "mp4" if "mp4" in ctype else "ogg" if "ogg" in ctype else "wav" if "wav" in ctype else "webm"
    audio, out = w / f"diktat-{secrets.token_hex(4)}.{ext}", w / "diktat.txt"
    with DICTATE_LOCK:
        try:
            audio.write_bytes(data)
            out.unlink(missing_ok=True)
            r = subprocess.run([PY, str(HERE / "reel_fix.py"), "listen", str(audio), str(w), str(out)], cwd=ROOT,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                               env=dict(os.environ, PYTHONUTF8="1", HF_HUB_OFFLINE="1"),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode != 0 or not out.exists():
                tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["unbekannter Fehler"]
                raise RuntimeError(f"Spracherkennung: {tail[0][:200]}")
            return out.read_text(encoding="utf-8").strip()
        finally:
            audio.unlink(missing_ok=True)
            out.unlink(missing_ok=True)


def fix_view(rid):
    """Last correction of a reel for the studio: what was done, what was not, how many can be undone."""
    w = wdir(rid)
    res, items = read_json(w / "fix_result.json", None), (read_json(w / "fixes.json", {}) or {}).get("items", [])
    draft = w / "fix_text.txt"          # still there when a correction did not go through
    if not res and not items and not draft.exists():
        return None
    last = res or (items[-1] if items else {})
    return {"undo": len(items), "text": last.get("text", ""), "done": last.get("done", []), "open": last.get("open", []),
            "changed": bool(last.get("changed")), "before": last.get("before_s"), "after": last.get("after_s"),
            "draft": draft.read_text(encoding="utf-8")[:4000] if draft.exists() else ""}


def forget_fixes(rid):
    """A new cut starts from the recording: corrections of the old one cannot be undone any more."""
    for name in ("fixes.json", "fix_result.json", "fix_text.txt"):
        (wdir(rid) / name).unlink(missing_ok=True)


def has_cut(rid):
    reel = read_json(wdir(rid) / "reel.json", {})
    return bool(reel.get("source")) and (wdir(rid) / "cockpit_overrides.json").exists()


def insert_view(rid):
    """Inserts with where they landed, for the studio and the phone page."""
    items = insert_items(rid)
    if not items:
        return []
    res = {i: r for r in read_json(wdir(rid) / "inserts_result.json", []) for i in r.get("ids", [])}
    cut = has_cut(rid)
    out = []
    for it in items:
        r = res.get(it["id"])
        if not cut:
            where = "wartet auf die Aufnahme"
        elif r is None:
            where = "wird eingebaut"
        elif r.get("placed"):
            where = f"ab {r['at']:.1f} s: „{r.get('sentence', '')[:60]}“"
        else:
            where = r.get("why") or "nicht platziert"
        out.append({"id": it["id"], "name": it.get("name"), "kind": it.get("kind"), "kw": it.get("kw"),
                    "label": it.get("label", ""), "placed": bool(r and r.get("placed")),
                    "mode": (r or {}).get("mode"), "where": where})
    return out


def upload_paths(rid, name, size, clip=None, ins=None):
    """Resume slot of one file: each clip of a batch has its own, so they never overwrite each other.
    An insert has its own slot too (the keyword is not part of it, a corrected keyword resumes)."""
    import hashlib
    key = hashlib.sha1(f"{(clip or {}).get('batch', '')}|{(clip or {}).get('idx', '')}|{name}|{size}"
                       f"{'|insert' if ins else ''}".encode("utf-8")).hexdigest()[:16]
    d = raw_dir(rid)
    return d / f".upload-{key}.part", d / f".upload-{key}.json"


def upload_state(rid, name, size, clip=None, ins=None):
    """(bytes already received for this file, finish record or None)."""
    part, meta = upload_paths(rid, name, size, clip, ins)
    m = read_json(meta, None) or {}
    if m.get("size") != size:
        return 0, None
    if m.get("done"):
        return (size, m) if time.time() - m.get("at", 0) < DONE_TTL else (0, None)
    return (min(part.stat().st_size, size) if part.exists() else 0), None


def drop_stale_uploads(rid):
    """Unfinished parts from abandoned uploads can be gigabytes; drop them after a day."""
    d = raw_dir(rid)
    for p in list(d.glob(".upload-*.part")) + list(d.glob(".upload-*.json")):
        try:
            if time.time() - p.stat().st_mtime > PART_TTL:
                p.unlink()
        except OSError:
            pass


# Whole-file stream upload. On the iPhone, reading a 32-MB slice of a 2.8-GB video took ~19 s
# (measured 27.11.: 2 s on the WLAN, then 19 s idle per slice), while sending the File itself runs
# at WLAN speed. So the phone always sends the whole file: the laptop appends as it reads and
# skips the bytes it already has, which means a resumed upload re-sends the start instead of slicing.
STREAMS = {}        # part path -> generation of the newest stream; older ones stop at their next read
STREAM_LOCKS = {}   # part path -> lock held by the stream that is writing it
STREAM_IDLE = 20    # s without data = the phone went to sleep; frees the slot for the next stream
                    # (socket.shutdown from another thread does not wake a blocked recv on Windows)


def stream_claim(part):
    """Make this request the newest writer of `part`; it gets the lock once the older one is gone."""
    with UPLOAD_LOCK:
        gen = STREAMS.get(str(part), 0) + 1
        STREAMS[str(part)] = gen
        lk = STREAM_LOCKS.setdefault(str(part), threading.Lock())
    return gen, lk


def stream_current(part, gen):
    return STREAMS.get(str(part), 0) == gen


def stream_busy(part):
    lk = STREAM_LOCKS.get(str(part))
    return bool(lk and lk.locked())


def finish_insert(rid, src, name, ins, auto=True):
    """An insert lands in <reel>/einblendungen/ and in the manifest. With a cut already there it is
    placed right away; otherwise the cut places it once the recording arrives."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    d = rdir(rid) / INSERT_DIR
    d.mkdir(exist_ok=True)
    with INSERT_LOCK:
        items = insert_items(rid)
        n = max([int(it["id"][1:]) for it in items if re.fullmatch(r"e\d+", it.get("id", ""))] + [0]) + 1
        target = d / f"{n:02d}-{safe}"
        size = src.stat().st_size
        os.replace(src, target)
        kind = "image" if target.suffix.lower() in IMAGE_EXT else "video"
        item = {"id": f"e{n}", "file": f"{INSERT_DIR}/{target.name}", "name": name, "kind": kind,
                "kw": ins["kw"], "label": ins["label"], "at": time.time(),
                "slot": upload_paths(rid, name, size, None, ins)[1].name}
        items.append(item)
        save_insert_items(rid, items)
    info = probe_video(target) if kind == "video" else None
    log(f"[{rid}] Einblendung {item['id']} ({kind}) „{ins['kw']}“: {target.name}")
    placing = bool(auto and has_cut(rid))
    if placing:
        job(rid, "inserts")         # a running job places it when it is done
    elif not RUNNING.get(rid):      # a running cut reads the manifest itself
        raw = raw_video(rid)
        st = read_json(status_file(rid), {})
        if st.get("state") == "fehler":
            # a failed cut stays visible (03.12.: the insert upload hid "no usable takes")
            msg = re.sub(r" · \d+ Einblendung\(en\) warten$", "", st.get("msg") or "")
            set_status(rid, "fehler", f"{msg} · {len(items)} Einblendung(en) warten")
        else:
            set_status(rid, "hochgeladen" if raw else "skript",
                       f"{len(items)} Einblendung(en) da" + ("" if raw else ", wartet auf die Aufnahme"))
    return {"ok": True, "done": True, "file": target.name, "video": info, "insert": item["id"],
            "placing": placing}


def update_insert(rid, iid, kw=None, label=None, delete=False):
    with INSERT_LOCK:
        items = insert_items(rid)
        it = next((x for x in items if x["id"] == iid), None)
        if not it:
            raise KeyError(iid)
        before = dict(it)
        if delete:
            items.remove(it)
            (rdir(rid) / it["file"]).unlink(missing_ok=True)
            if it.get("slot"):      # the same file may be uploaded again later
                (raw_dir(rid) / it["slot"]).unlink(missing_ok=True)
        else:
            if kw is not None and kw.strip():
                it["kw"] = re.sub(r"\s+", " ", kw).strip()[:80]
            if label is not None:
                it["label"] = re.sub(r"\s+", " ", label).strip()[:40]
            if it == before:
                return False
        save_insert_items(rid, items)
        return True


ADD_MAX_S, ADD_SHARE = 15, 0.2      # shorter than this and than a fifth of the recording: a sentence said again


def is_addendum(rid, clips):
    """A few seconds uploaded to a finished cut are a sentence the creator recorded again, not a new
    recording (19.12.: a 4 s clip replaced the whole cut of a 6 min recording)."""
    main = read_json(wdir(rid) / "reel.json", {}).get("source")
    if not has_cut(rid) or not main or not Path(main).exists():
        return False
    new_s, old_s = [media_duration(c) for c in clips], media_duration(main)
    return all(new_s) and sum(new_s) <= min(ADD_MAX_S, ADD_SHARE * old_s)


def put_aside(rid, clips):
    """Keep the short clips next to the reel ({upload: file name}) and leave the cut alone."""
    folder = rdir(rid) / "nachtrag"
    folder.mkdir(exist_ok=True)
    moved = []
    for src, name in clips.items():
        target = folder / (time.strftime("%H%M%S-") + name)
        os.replace(src, target)
        moved.append(target)
    if rid not in RUNNING:
        final, proxy = mtime(rdir(rid) / "final.mp4"), mtime(wdir(rid) / "proxy.mp4")
        what = "Kurzer Clip liegt" if len(moved) == 1 else f"{len(moved)} kurze Clips liegen"
        set_status(rid, "final" if final and final >= proxy else "fertig",
                   f"{what} im Ordner „nachtrag“, dein Schnitt ist unverändert")
    return moved


def finish_upload(rid, src, name, auto=True, clip=None, ins=None, last=True):
    """Move a complete upload into raw/, probe it and start the cut.
    A clip of a multi-clip batch waits in raw/.batch-<id>/ until all clips are there; then the
    job joins them into one recording before cutting."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    if ins is not None and not is_yt(rid):
        return finish_insert(rid, src, name, ins, auto)
    if is_grid(rid):
        return finish_scene(rid, src, name, last, auto)
    if is_yt(rid):
        # longform: keep the camera's own file name (A001_..._C001.mov), never join or cut
        target = src.parent / safe
        n = 2
        while target.exists():
            target = src.parent / f"{Path(safe).stem}_{n}{Path(safe).suffix}"
            n += 1
        os.replace(src, target)
        info = probe_video(target)
        clips = yt_info(rid)["clips"]
        set_status(rid, "hochgeladen", f"{target.name} angekommen · {len(clips)} Clip(s) im Ordner")
        notify("Video angekommen", f"{target.name} liegt in {rdir(rid).name}\\{YT_RAW}")
        return {"ok": True, "done": True, "file": target.name, "video": info, "folder": rdir(rid).name}
    if not clip and is_addendum(rid, [src]):
        target = put_aside(rid, {src: safe})[0]
        return {"ok": True, "done": True, "file": target.name, "video": probe_video(target)}
    if not clip:
        target = src.parent / (time.strftime("%H%M%S-") + safe)
        os.replace(src, target)
        info = probe_video(target)
        set_status(rid, "hochgeladen", target.name + (
            f" · {info['width']}×{info['height']} · {info['fps']} fps" if info else ""))
        if auto:
            job(rid, "build")
        return {"ok": True, "done": True, "file": target.name, "video": info}
    bdir = src.parent / f".batch-{clip['batch']}"
    bdir.mkdir(exist_ok=True)
    target = bdir / f"{clip['idx']:02d}-{safe}"
    os.replace(src, target)
    info = probe_video(target)
    b = read_json(bdir / "batch.json", {})
    b["count"] = clip["count"]
    b.setdefault("files", {})[str(clip["idx"])] = {"file": target.name, "name": name, "video": info}
    write_json(bdir / "batch.json", b)
    have = len(b["files"])
    res = {"ok": True, "done": True, "file": target.name, "video": info,
           "clip": clip["idx"], "count": clip["count"], "clipsDone": have}
    if have < clip["count"]:
        write_json(status_file(rid), {
            "state": "lädt hoch", "part": True, "updated": time.time(),
            "msg": f"Clip {have} von {clip['count']} angekommen"})
        return res
    parts = {bdir / f["file"]: f["file"] for f in b["files"].values()}
    if not clip.get("add") and is_addendum(rid, list(parts)):
        put_aside(rid, parts)
        shutil.rmtree(bdir)         # only batch.json is left in it
        return res
    req = {"batch": clip["batch"], "at": time.time()}
    if clip.get("add"):
        req.update(add=clip["add"], main=raw_video(rid).name)
    write_json(raw_dir(rid) / ".join.json", req)
    set_status(rid, "fügt zusammen", "Neuer Teil angekommen, wird mit deiner Aufnahme verbunden" if clip.get("add")
               else f"{clip['count']} Clips angekommen, werden verbunden")
    job(rid, "build" if auto else "join")
    return dict(res, joining=True)


def clip_meta(path):
    """Stream parameters that must match for a lossless join, plus duration and recording time."""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,sample_rate,channels"
                        ":stream_side_data=rotation:stream_tags=rotate:format=duration:format_tags",
                        "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    j = json.loads(r.stdout or "{}")
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in j.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v:
        raise RuntimeError(f"{path.name}: kein Videobild gefunden")
    rot = v.get("tags", {}).get("rotate") or next(
        (sd.get("rotation") for sd in v.get("side_data_list", []) if "rotation" in sd), 0)
    tags = j.get("format", {}).get("tags", {})
    created = None
    for k in ("com.apple.quicktime.creationdate", "creation_time"):
        try:
            created = datetime.fromisoformat(tags[k].replace("Z", "+00:00")).timestamp()
            break
        except (KeyError, ValueError):
            pass
    sig = (v.get("codec_name"), v.get("width"), v.get("height"), v.get("pix_fmt"), v.get("r_frame_rate"),
           int(float(rot or 0)), (a or {}).get("codec_name"), (a or {}).get("sample_rate"), (a or {}).get("channels"))
    return {"sig": sig, "audio": a is not None, "created": created,
            "duration": float(j.get("format", {}).get("duration") or 0)}


def media_duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def join_clips(rid, logfile):
    """Join the clips of the finished batch into one recording in raw/ (recording order).
    Same format (one phone, same settings): lossless stream copy, the clips are removed after.
    Different formats: re-encoded to the first clip's upright size and frame rate; the clips stay."""
    raw = raw_dir(rid)
    req = read_json(raw / ".join.json", {})
    bdir = raw / f".batch-{req.get('batch', '')}"
    b = read_json(bdir / "batch.json", {})
    files = [bdir / b["files"][str(i)]["file"] for i in range(1, int(b.get("count", 0)) + 1)
             if str(i) in b.get("files", {})]
    main = raw / req["main"] if req.get("add") else None
    if len(files) < (1 if main else 2) or not all(f.exists() for f in files + ([main] if main else [])):
        raise RuntimeError("Clips unvollständig, bitte nochmal hochladen")
    metas = [clip_meta(f) for f in files]
    for f, m in zip(files, metas):
        if not m["audio"]:
            raise RuntimeError(f"{f.name}: kein Ton")
    order = list(range(len(files)))
    if all(m["created"] for m in metas):      # recording time beats the order of selection
        order.sort(key=lambda i: metas[i]["created"])
    files, metas = [files[i] for i in order], [metas[i] for i in order]
    if main:        # the creator said where the part belongs; parts trimmed from one video share their recording time
        at = 0 if req["add"] == "after" else len(files)
        files.insert(at, main)
        metas.insert(at, clip_meta(main))
        if not metas[at]["audio"]:
            raise RuntimeError(f"{main.name}: kein Ton")
    same = len({m["sig"] for m in metas}) == 1
    out = raw / (time.strftime("%H%M%S-") + f"{len(files)}-clips" + (files[0].suffix.lower() if same else ".mp4"))
    tmp = raw / (".joining-" + out.name)       # hidden from raw_video() until it is complete
    if same:
        lst = bdir / "concat.txt"
        lst.write_text("".join("file '" + f.resolve().as_posix().replace("'", "'\\''") + "'\n" for f in files),
                       encoding="utf-8")
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
               "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-movflags", "+faststart", tmp]
    else:
        first = probe_video(files[0]) or {}
        W, H = (first.get("width") or 1080) // 2 * 2, (first.get("height") or 1920) // 2 * 2
        fps = first.get("fps") or 30
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        for f in files:
            cmd += ["-i", f]
        parts = []
        for i in range(len(files)):
            parts.append(f"[{i}:v:0]scale={W}:{H}:force_original_aspect_ratio=decrease,"
                         f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p[v{i}];"
                         f"[{i}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
        graph = ";".join(parts) + ";" + "".join(f"[v{i}][a{i}]" for i in range(len(files))) + \
            f"concat=n={len(files)}:v=1:a=1[v][a]"
        cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "medium",
                "-crf", "14", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", tmp]
    run_step(rid, cmd, logfile)
    want, got = sum(m["duration"] for m in metas), media_duration(tmp)
    if abs(got - want) > 1.0 + 0.005 * want:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Zusammenfügen unvollständig ({got:.1f} s statt {want:.1f} s)")
    os.replace(tmp, out)
    (raw / ".join.json").unlink(missing_ok=True)
    if same:
        shutil.rmtree(bdir, ignore_errors=True)
    return out, same


def reel_info(rid):
    d = rdir(rid)
    meta, sentences = ({}, [])
    if (d / "skript.md").exists():
        try:
            meta, sentences = parse_script(d / "skript.md")
        except Exception as e:      # a broken script must not hide the reel
            meta = {"title": f"(skript.md unlesbar: {e})"}
    st = read_json(d / "status.json", {})
    raw = raw_video(rid)
    w = wdir(rid)
    reel = read_json(w / "reel.json", {})
    state = st.get("state") or ("hochgeladen" if raw else "skript")
    # reel_clip.py reports its own phases in status.json while the job runs
    if RUNNING.get(rid) and not (RUNNING[rid] == "transkribiert" and state in ("wählt aus", "schneidet")):
        state = RUNNING[rid]
    msg = st.get("msg", "")
    if state in JOB_STATES and not RUNNING.get(rid):
        # the server died mid-job (e.g. its window was closed): without this the reel stayed
        # "busy" forever and every button in the studio was disabled
        if state == "schreibt" and (d / "skript.md").exists():
            state, msg = "skript", "Entwurf: Hook wählen, Skript prüfen, dann aufnehmen"
        else:
            state, msg = "fehler", f"Abgebrochen bei „{state}“, der Reel-Server war weg. Bitte nochmal starten."
    # a chunked upload without news for a while means the phone left the page: paused, not busy
    paused = state == "lädt hoch" and st.get("part") and time.time() - st.get("updated", 0) > 30
    if paused:
        state, msg = ("hochgeladen" if raw else "skript"), "Upload pausiert bei " + msg
    elif state == "lädt hoch" and not st.get("part") and rid not in RAW_UPLOADS:
        # a single-request upload that died with the connection or a server restart
        state, msg = ("hochgeladen" if raw else "skript"), "Upload abgebrochen, bitte nochmal hochladen"
    clip_req = read_json(d / "clip_request.json", None)
    grid = read_json(d / GRID_FILE, None)
    free = read_json(d / FREE_FILE, None)
    return {
        "id": rid,
        "mode": ("grid" if grid is not None else "clip" if clip_req is not None
                 else "free" if free is not None and not sentences else "script"),
        "scenes": len(scenes(rid)) if grid is not None else 0,
        "title": (meta.get("title") or meta.get("hook") or (clip_req or {}).get("title") or
                  (free or {}).get("title") or (grid or {}).get("name") or rid),
        "hook": meta.get("hook") or (free or {}).get("hook") or reel.get("hook", ""),
        "hooks": [h.strip() for h in meta.get("hooks", "").split("||") if h.strip()],
        "notes": (d / "notizen.md").read_text(encoding="utf-8")[:4000] if (d / "notizen.md").exists() else "",
        "cta": meta.get("cta", "") or (free or {}).get("cta", ""),
        "sentences": sentences,
        "state": state, "msg": msg, "paused": bool(paused), "updated": st.get("updated", d.stat().st_mtime),
        "raw": raw.name if raw else None,
        "canAdd": bool(raw) and grid is None,       # the pages offer "another part" only if this server knows it
        "hasProxy": (w / "proxy.mp4").exists(),
        "proxyAt": mtime(w / "proxy.mp4"),
        # the cut was changed after the export: the studio must not show or post the old video unnoticed
        "finalOld": 0 < mtime(d / "final.mp4") < mtime(w / "proxy.mp4"),
        "hasFinal": (d / "final.mp4").exists(),
        "music": music_view(rid),
        "duration": reel.get("duration"),
        "missing": reel.get("missing_sentences", []),
        "buffer": read_json(d / "buffer.json", None),
        "inserts": insert_view(rid),
        "fix": fix_view(rid),
        "progress": progress_view(rid),
    }


def music_view(rid):
    """Chosen background music; on = the version with music belongs to the current export."""
    pick = read_json(rdir(rid) / reel_music.CHOICE, None)
    if not pick:
        return None
    t = reel_music.track(pick.get("track")) or {}
    return {"track": pick.get("track"), "title": t.get("title", "?"), "level": pick.get("level", "mittel"),
            "on": bool(reel_music.current(rdir(rid))), "at": mtime(rdir(rid) / reel_music.OUT)}


def music_suggestion(rid):
    d = rdir(rid)
    words = [rid] + [(d / n).read_text(encoding="utf-8", errors="replace") for n in ("skript.md", "caption.txt") if (d / n).exists()]
    return reel_music.suggest(" ".join(words), rid)


def mix_music(rid, logfile):
    """Lay the chosen music under final.mp4. -> text for the status line, "" without music"""
    pick = music_view(rid)
    if not pick:
        return ""
    prog_step(rid, "music")
    RUNNING[rid] = "mischt"
    set_status(rid, "mischt", f"Musik „{pick['title']}“ kommt drunter")
    run_step(rid, [PY, HERE / "reel_music.py", "mix", rdir(rid)], logfile)
    return f" · mit Musik „{pick['title']}“"


def mtime(p):
    try:
        return round(p.stat().st_mtime)
    except OSError:
        return 0


def list_reels():
    out = []
    for p in REELS.iterdir():
        if p.is_dir() and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", p.name):
            try:
                out.append(reel_info(p.name))
            except Exception as e:
                out.append({"id": p.name, "title": p.name, "state": "fehler", "msg": str(e)})
    return sorted(out, key=lambda r: r.get("updated") or 0, reverse=True)


# --- jobs --------------------------------------------------------------------
def run_step(rid, cmd, logfile):
    with open(logfile, "a", encoding="utf-8") as lf:
        lf.write(f"\n$ {' '.join(map(str, cmd))}\n")
        lf.flush()
        env = dict(os.environ, PYTHONUTF8="1", REEL_NO_REVEAL="1")
        r = subprocess.run([str(c) for c in cmd], cwd=ROOT, stdout=lf, stderr=subprocess.STDOUT, env=env)
    if r.returncode != 0:
        tail = Path(logfile).read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
        raise RuntimeError(" | ".join(tail)[-300:])


JOB_STATES = ("wartet", "fügt zusammen", "transkribiert", "wählt aus", "schneidet", "rendert",
              "exportiert", "mischt", "postet", "schreibt")    # only valid while this server process runs the job
ACTIVE_FILE = REELS / ".active.json"   # reel open in the teleprompter (phone page preselects it)
ACTIVE_TTL = 6 * 3600


def set_active(rid):
    write_json(ACTIVE_FILE, {"id": rid, "t": time.time()})


def get_active():
    a = read_json(ACTIVE_FILE, {})
    rid = a.get("id")
    if rid and time.time() - (a.get("t") or 0) < ACTIVE_TTL and rdir(rid).is_dir():
        return rid
    return None


def probe_video(src):
    """Upright size + fps of an upload, so the phone can show whether iOS kept full quality."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,avg_frame_rate:stream_tags=rotate:stream_side_data=rotation",
                            "-of", "json", str(src)], capture_output=True, text=True, timeout=30)
        s = json.loads(r.stdout or "{}").get("streams", [{}])[0]
        w, h = int(s.get("width") or 0), int(s.get("height") or 0)
        rot = s.get("tags", {}).get("rotate") or next(
            (sd.get("rotation") for sd in s.get("side_data_list", []) if "rotation" in sd), 0)
        if abs(int(float(rot or 0))) % 180 == 90:
            w, h = h, w
        a, _, b = (s.get("avg_frame_rate") or "0/1").partition("/")
        fps = round(float(a) / float(b or 1)) if float(b or 1) else 0
        return {"width": w, "height": h, "fps": fps, "lowres": min(w, h) < 1080}
    except Exception:
        return None


# --- iPhone preview ------------------------------------------------------------
# Blackmagic Camera records 4K on the phone and streams a small RTMP copy to the
# laptop. ffmpeg listens, turns it into JPEG frames, /preview.mjpg serves them to
# the teleprompter so the creator sees the real back-camera framing next to his text.
PREVIEW_PORT = 1935
PREVIEW_KEY = "reel"


class Preview:
    def __init__(self):
        self.cv = threading.Condition()
        self.frame, self.seq, self.t = None, 0, 0.0
        self.want, self.proc, self.thread = False, None, None
        self.err, self.size, self.fps, self.since = "", None, 0.0, 0.0

    def start(self):
        with self.cv:
            self.want = True
            self.err = ""
            if self.thread and self.thread.is_alive():
                return
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

    def stop(self):
        with self.cv:
            self.want = False
            self.frame = None
            self.cv.notify_all()
        p = self.proc
        if p and p.poll() is None:
            p.kill()

    def status(self):
        live = self.frame is not None and time.time() - self.t < 2.5
        return {"want": self.want, "listening": bool(self.proc and self.proc.poll() is None),
                "live": live, "width": (self.size or [0, 0])[0] if live else 0,
                "height": (self.size or [0, 0])[1] if live else 0, "fps": round(self.fps, 1) if live else 0,
                "err": self.err, "url": f"rtmp://{lan_ip()}:{PREVIEW_PORT}/live", "key": PREVIEW_KEY}

    def _loop(self):
        while self.want:
            # no -fflags nobuffer: with it, streams without audio decoded 0 frames (tested 24.11.)
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-probesize", "1000000", "-analyzeduration", "1000000",
                   "-listen", "1", "-i", f"rtmp://0.0.0.0:{PREVIEW_PORT}/live/{PREVIEW_KEY}",
                   "-an", "-vf", "fps=15,scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuvj420p",
                   "-q:v", "6", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             creationflags=0x08000000 if os.name == "nt" else 0)
            except Exception as e:
                self.err = f"ffmpeg startet nicht: {e}"
                return
            errs = []
            et = threading.Thread(target=lambda p=self.proc: errs.extend(
                p.stderr.read().decode("utf-8", "replace").splitlines()[-3:]), daemon=True)
            et.start()
            buf, n, t0 = b"", 0, 0.0
            while True:
                chunk = self.proc.stdout.read1(1 << 16) if hasattr(self.proc.stdout, "read1") else self.proc.stdout.read(1 << 16)
                if not chunk:
                    break
                buf += chunk
                while True:
                    a = buf.find(b"\xff\xd8")
                    b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                    if b < 0:
                        break
                    jpg, buf = buf[a:b + 2], buf[b + 2:]
                    now = time.time()
                    if self.frame is None or now - self.t > 2.5:
                        self.since, n, t0 = now, 0, now
                        self.size = jpeg_size(jpg)
                    n += 1
                    if now - t0 >= 2:
                        self.fps, n, t0 = n / (now - t0), 0, now
                    with self.cv:
                        self.frame, self.t = jpg, now
                        self.seq += 1
                        self.cv.notify_all()
            self.proc.wait()
            et.join(2)
            if not self.want:
                break
            msg = " ".join(errs)[-300:]
            if re.search(r"bind|address already in use|Address in use|10048", msg, re.I):
                self.err = f"Port {PREVIEW_PORT} ist belegt (läuft OBS oder ein zweites Studio?)."
                self.want = False      # stop retrying, show the error
                break
            self.err = msg if self.proc.returncode else ""
            time.sleep(0.5)            # phone stopped streaming: listen again

    def frames(self, last):
        with self.cv:
            self.cv.wait_for(lambda: self.seq != last or not self.want, timeout=5)
            return self.seq, self.frame


def jpeg_size(jpg):
    """Width/height from the SOF marker of a baseline JPEG (ffmpeg's mjpeg output)."""
    i = 2
    while i + 9 < len(jpg):
        if jpg[i] != 0xFF:
            i += 1
            continue
        m = jpg[i + 1]
        if m in (0xC0, 0xC1, 0xC2):
            return [int.from_bytes(jpg[i + 7:i + 9], "big"), int.from_bytes(jpg[i + 5:i + 7], "big")]
        i += 2 + int.from_bytes(jpg[i + 2:i + 4], "big")
    return None


PREVIEW = Preview()


def blackmagic_xml():
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<streaming>
  <service>
    <name>Reel Studio Vorschau</name>
    <servers>
      <server>
        <name>Laptop</name>
        <url>rtmp://{lan_ip()}:{PREVIEW_PORT}/live</url>
      </server>
    </servers>
    <profiles>
      <profile>
        <name>Vorschau 720p</name>
        <config resolution="720p">
          <bitrate>2500000</bitrate>
          <audio-bitrate>128000</audio-bitrate>
          <keyframe-interval>1</keyframe-interval>
        </config>
      </profile>
      <profile>
        <name>Vorschau HD</name>
        <config resolution="HD">
          <bitrate>4500000</bitrate>
          <audio-bitrate>128000</audio-bitrate>
          <keyframe-interval>1</keyframe-interval>
        </config>
      </profile>
    </profiles>
  </service>
</streaming>
"""


THUMB_LOCK = threading.Lock()


def thumb(rid):
    """Small JPEG of the reel for the overview. The overview used to embed every reel as a
    <video>; each one held a connection open, and Chromium allows only 6 per server, so the
    studio's own API calls queued behind them and the tab seemed to hang."""
    src = rdir(rid) / "final.mp4"
    if not src.exists():
        src = wdir(rid) / "proxy.mp4"
    if not src.exists():
        return None
    out = wdir(rid) / "thumb.jpg"
    with THUMB_LOCK:
        if not out.exists() or out.stat().st_mtime < src.stat().st_mtime:
            tmp = out.with_name("thumb.tmp.jpg")
            subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "1", "-i", str(src),
                            "-frames:v", "1", "-vf", "scale=270:-2", "-q:v", "4", str(tmp)],
                           capture_output=True, timeout=60)
            if tmp.exists():
                os.replace(tmp, out)
    return out if out.exists() else None


def source_fps(src):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=avg_frame_rate", "-of", "csv=p=0", str(src)],
                           capture_output=True, text=True)
        a, b = r.stdout.strip().split("/")
        fps = float(a) / float(b)
        return 60 if fps > 45 else 30
    except Exception:
        return 30


def place_inserts(rid, w, logfile):
    """Training clips / photos from the phone into the fresh cut (before the render).
    Returns a short note for the status line, "" without inserts."""
    if not insert_items(rid):
        return ""
    PENDING_INSERTS.discard(rid)       # this run reads the newest manifest
    set_status(rid, "rendert", "Einblendungen werden eingebaut")
    run_step(rid, [PY, HERE / "reel_inserts.py", rdir(rid), w], logfile)
    res = read_json(w / "inserts_result.json", [])
    ok = sum(1 for r in res if r.get("placed"))
    miss = [r.get("kw", "") for r in res if not r.get("placed")]
    return f" · Einblendungen {ok}/{len(res)}" + (f", nicht gefunden: {', '.join(miss)}" if miss else "")


def log_size(rid):
    log = wdir(rid) / "reel.log"
    return log.stat().st_size if log.exists() else 0


def prog_begin(rid, kind, steps, lens):
    """lens: seconds of video each step works on (key -> s, "*" for the rest)."""
    PROG[rid] = rprog.Job(kind, steps, lens, STATS)


def prog_step(rid, key, total=None):
    """The job enters step `key`; the step before it is done (its time teaches STATS)."""
    j = PROG.get(rid)
    if j:
        prev = j.step(key, off=log_size(rid), total=total)
        if prev:
            STATS.record(prev[0], prev[1], j.length(prev[0]))


def prog_end(rid, ok):
    j = PROG.pop(rid, None)
    cur = j.current() if j else None
    if ok and cur:
        STATS.record(cur[0], cur[1], j.length(cur[0]))


def heavy(rid, key, fn, total=None):
    """A render step: starts only when the laptop has memory for it (GATE), then runs fn()."""
    prog_step(rid, key, total=total)
    j = PROG.get(rid)
    if j:
        j.wait_ram()
    with GATE.take(rid):
        if j:
            j.resume(log_size(rid))
        return fn()


def progress_view(rid):
    """How far the running job of a reel is, for the overview: None when nothing runs."""
    if not RUNNING.get(rid):
        return None
    base = {"slots": PARALLEL, "busy": SLOTS.busy(), "renders": GATE.running()}
    q = SLOTS.queue_pos(rid)
    j = PROG.get(rid)
    if q or not j:
        return dict(base, pct=0, queue=q or 0, step=0, steps=len(j.steps) if j else 0,
                    label="wartet auf einen freien Platz" if q else "startet", detail=None, eta=None)
    text = ""
    log = wdir(rid) / "reel.log"
    if j.kind != "write" and j.i >= 0 and not j.wait and log.exists():
        try:
            with open(log, "rb") as f:
                f.seek(max(j.off, log.stat().st_size - 400_000))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            pass
    return dict(base, queue=0, write=j.kind == "write", **j.view(text))


def job(rid, kind):
    def work():
        if RUNNING.get(rid):
            if kind == "inserts":      # the running job is not done yet: place them after it
                PENDING_INSERTS.add(rid)
            return
        RUNNING[rid] = "wartet"
        ok = False
        try:
            with SLOTS.take(rid):
                w = wdir(rid)
                w.mkdir(parents=True, exist_ok=True)
                logfile = w / "reel.log"
                if kind == "grid":
                    RUNNING[rid] = "rendert"
                    set_status(rid, "rendert", "Collage wird gebaut")
                    heavy(rid, "render", lambda: run_step(rid, [PY, HERE / "reel_grid.py", rdir(rid), w], logfile))
                    note = mix_music(rid, logfile)
                    set_status(rid, "final", "final.mp4 fertig" + (note or " · Musik fehlt noch, Knopf „Musik“"))
                    ok = True
                    return
                joining = kind in ("build", "join") and (raw_dir(rid) / ".join.json").exists()
                clip_mode = kind in ("build", "reselect") and (rdir(rid) / "clip_request.json").exists()
                raw0 = raw_video(rid)
                src = raw0
                if kind in ("inserts", "export", "fix", "unfix"):
                    s = read_json(w / "reel.json", {}).get("source")
                    src = Path(s) if s and Path(s).exists() else raw0
                src_s = media_duration(src) if src else 0.0
                reel0 = read_json(w / "reel.json", {})
                proxy = clip_mode or (kind == "build" and (reel0.get("video") != str(raw0) or
                                                           not (w / "edit_intra_main.mp4").exists()))
                # a long video: the search works on all of it, the cut only on the picked passage
                lens = {"clip": src_s, "*": 90.0} if clip_mode else {"*": src_s}
                prog_begin(rid, kind, rprog.plan_steps(kind, join=joining, clip=clip_mode,
                                                       inserts=bool(insert_items(rid)), proxy=proxy) +
                           (["music"] if kind == "export" and music_view(rid) else []), lens)
                if kind in ("build", "reselect"):
                    forget_fixes(rid)
                if joining:
                    # the recording came as several phone clips: one file first, then the usual cut
                    RUNNING[rid] = "fügt zusammen"
                    set_status(rid, "fügt zusammen", "Clips werden in Aufnahme-Reihenfolge verbunden")
                    out, lossless = heavy(rid, "join", lambda: join_clips(rid, logfile))
                    src_s = media_duration(out)
                    if rid in PROG:
                        PROG[rid].lens["*"] = src_s
                    info = probe_video(out)
                    set_status(rid, "hochgeladen", out.name + (
                        f" · {info['width']}×{info['height']} · {info['fps']} fps" if info else "") +
                        ("" if lossless else " · neu kodiert, Original-Clips liegen in raw/.batch-*"))
                    if kind == "join":
                        ok = True
                        return
                if clip_mode:
                    # reel from a long video: transcribe, agent picks the passage, cut clip
                    raw = raw_video(rid)
                    if not raw:
                        raise RuntimeError("kein Video in raw/")
                    prog_step(rid, "clip")
                    RUNNING[rid] = "transkribiert"
                    cmd = [PY, HERE / "reel_clip.py", raw, w, rdir(rid)]
                    if kind == "reselect":
                        cmd += ["--reselect"]
                    run_step(rid, cmd, logfile)
                    res = read_json(w / "clip_result.json", {})
                    clip_s = media_duration(res["clip_src"])
                    if rid in PROG:
                        PROG[rid].lens["*"] = clip_s
                    prog_step(rid, "cut")
                    RUNNING[rid] = "schneidet"
                    set_status(rid, "schneidet", "Pausen, Zooms, Untertitel")
                    run_step(rid, [PY, HERE / "reel_build.py", res["clip_src"], w,
                                   "--hook", res.get("hook") or " ", "--cta", res.get("cta") or "",
                                   "--layout", res.get("layout") or "single",
                                   "--splits", ",".join(str(x) for x in res.get("splits") or [])], logfile)
                    RUNNING[rid] = "rendert"
                    prog_step(rid, "inserts")
                    note = place_inserts(rid, w, logfile)
                    set_status(rid, "rendert", "Vorschau wird gerendert")
                    heavy(rid, "render", lambda: run_step(
                        rid, [PY, HERE / "rebuild_sf.py", w, read_json(w / "reel.json", {})["source"]], logfile))
                    set_status(rid, "rendert", "Playback-Proxy fürs Cockpit")
                    heavy(rid, "proxy", lambda: run_step(
                        rid, [PY, HERE / "build_playback_proxy.py", w, "--only", "main"], logfile), total=clip_s)
                    set_status(rid, "fertig", "bereit zum Prüfen: Hook wählen, im Cockpit feinschneiden" + note)
                elif kind == "build":
                    raw = raw_video(rid)
                    if not raw:
                        raise RuntimeError("keine Aufnahme in raw/")
                    prog_step(rid, "cut")
                    RUNNING[rid] = "schneidet"
                    set_status(rid, "schneidet", "Transkript, Takes, Untertitel")
                    cmd = [PY, HERE / "reel_build.py", raw, w]
                    free = read_json(rdir(rid) / FREE_FILE, None)
                    if (rdir(rid) / "skript.md").exists():
                        cmd += ["--script", rdir(rid) / "skript.md"]
                        script = (rdir(rid) / "skript.md").read_text(encoding="utf-8")
                        for key in ("hook", "cta"):     # taken out by a correction: no default text
                            if re.search(rf"^{key}:[ \t]*$", script, re.M):
                                cmd += [f"--{key}", ""]
                    elif free is not None:
                        # ad-hoc take: no script to match, keep everything that was said, only pauses and repeats go
                        cmd += ["--tight", "--cta", free.get("cta") or ""]
                        if free.get("no_hook"):    # taken out by a correction
                            cmd += ["--hook", ""]
                        elif free.get("hook"):     # without one the first spoken sentence is the hook
                            cmd += ["--hook", free["hook"]]
                    new_take = read_json(w / "reel.json", {}).get("video") != str(raw)
                    if new_take:
                        # new recording: transcript, pauses and proxies of the old one are invalid
                        cmd += ["--force"]
                        for stale in ("edit_intra_main.mp4", "cockpit_overrides.json", "captions_sf.json"):
                            (w / stale).unlink(missing_ok=True)
                    run_step(rid, cmd, logfile)
                    RUNNING[rid] = "rendert"
                    prog_step(rid, "inserts")
                    note = place_inserts(rid, w, logfile)
                    set_status(rid, "rendert", "Vorschau wird gerendert")
                    heavy(rid, "render", lambda: run_step(
                        rid, [PY, HERE / "rebuild_sf.py", w, read_json(w / "reel.json", {})["source"]], logfile))
                    if not (w / "edit_intra_main.mp4").exists():
                        set_status(rid, "rendert", "Playback-Proxy fürs Cockpit")
                        heavy(rid, "proxy", lambda: run_step(
                            rid, [PY, HERE / "build_playback_proxy.py", w, "--only", "main"], logfile), total=src_s)
                    warn = read_json(w / "reel.json", {}).get("warning")
                    set_status(rid, "fertig", "bereit zum Prüfen" + note + (f" · {warn}" if warn else ""))
                elif kind == "inserts":
                    # an insert arrived or changed after the cut: place again, render, no new cut
                    if not has_cut(rid):
                        return
                    RUNNING[rid] = "rendert"
                    prog_step(rid, "inserts")
                    note = place_inserts(rid, w, logfile)
                    set_status(rid, "rendert", "Vorschau mit Einblendungen wird gerendert")
                    heavy(rid, "render", lambda: run_step(
                        rid, [PY, HERE / "rebuild_sf.py", w, read_json(w / "reel.json", {})["source"]], logfile))
                    set_status(rid, "fertig", "bereit zum Prüfen" + (note or " · keine Einblendungen mehr") +
                               (" · final.mp4 ist älter, neu exportieren" if (rdir(rid) / "final.mp4").exists() else ""))
                elif kind in ("fix", "unfix"):
                    # spoken correction: only the named spots change, the rest of the cut stays
                    before = read_json(status_file(rid), {})
                    RUNNING[rid] = "schneidet"
                    draft = w / "fix_text.txt"
                    note = ""
                    if kind == "fix":
                        prog_step(rid, "fix")
                        set_status(rid, "schneidet", "Deine Korrektur wird umgesetzt")
                        try:
                            run_step(rid, [PY, HERE / "reel_fix.py", "run", rdir(rid), w, draft], logfile)
                        except RuntimeError as e:
                            why = str(e).split(" | ")[-1].replace("[fix] ", "")
                            raise RuntimeError(f"Korrektur nicht umgesetzt, dein Text ist noch da. {why}") from None
                        draft.unlink(missing_ok=True)
                        res = read_json(w / "fix_result.json", {})
                        if not res.get("changed"):
                            final = (rdir(rid) / "final.mp4").exists() and before.get("state") in ("final", "entwurf")
                            set_status(rid, before["state"] if final else "fertig", "Nichts geändert, siehe Korrektur")
                            ok = True
                            return
                        if res.get("place"):
                            prog_step(rid, "inserts")
                            note = place_inserts(rid, w, logfile)
                    else:
                        run_step(rid, [PY, HERE / "reel_fix.py", "undo", rdir(rid), w], logfile)
                        note = " · letzte Korrektur zurückgenommen"
                    RUNNING[rid] = "rendert"
                    set_status(rid, "rendert", "Vorschau wird gerendert")
                    heavy(rid, "render", lambda: run_step(
                        rid, [PY, HERE / "rebuild_sf.py", w, read_json(w / "reel.json", {})["source"]], logfile))
                    set_status(rid, "fertig", ("Korrektur ist drin" if kind == "fix" else "bereit zum Prüfen") + note +
                               (" · final.mp4 ist älter, neu exportieren" if (rdir(rid) / "final.mp4").exists() else ""))
                elif kind == "export":
                    reel = read_json(w / "reel.json", {})
                    RUNNING[rid] = "exportiert"
                    set_status(rid, "exportiert", "finales Video wird gerendert")
                    heavy(rid, "export", lambda: run_step(
                        rid, [PY, HERE / "rebuild_sf.py", w, reel["source"], "--export",
                              "--fps", str(source_fps(reel["source"])), "--out", rdir(rid) / "final.mp4"], logfile))
                    note = mix_music(rid, logfile)
                    set_status(rid, "final", "final.mp4 fertig" + note)
                elif kind == "music":
                    before = read_json(status_file(rid), {})
                    note = mix_music(rid, logfile)
                    # a cut that was changed after the export still waits for its export
                    keep = before.get("state") if before.get("state") in ("fertig", "entwurf", "gepostet") else "final"
                    set_status(rid, keep, (before.get("msg", "").split(" · mit Musik")[0] or "final.mp4 fertig") + note
                               if keep != "final" else "final.mp4 fertig" + note)
                elif kind == "post":
                    RUNNING[rid] = "postet"
                    prog_step(rid, "post")
                    set_status(rid, "postet", "Upload R2 + Buffer-Entwurf")
                    run_step(rid, [PY, HERE / "post_reel.py", rdir(rid)], logfile)
                    set_status(rid, "entwurf", "Buffer-Entwurf angelegt")
                ok = True
        except Exception as e:
            set_status(rid, "fehler", str(e))
        finally:
            prog_end(rid, ok)
            RUNNING.pop(rid, None)
            if rid in PENDING_INSERTS and has_cut(rid):
                PENDING_INSERTS.discard(rid)
                job(rid, "inserts")
    threading.Thread(target=work, daemon=True).start()


AGENT_PROMPT = """AUTO-MODUS aus dem Reel Studio. §NAME§ wartet nicht im Chat: keine Rückfragen, keine Optionen zur Auswahl, du entscheidest selbst.

Thema: {topic}
{brief}

1. {topic_step}
2. Schreib das Skript in der Stimme aus stimme.md und lies es selbst gegen.
3. Lege das Ergebnis NUR in diesem Ordner ab (existiert schon): {folder}
   - skript.md in deinem Format, mit der Frontmatter-Zeile
     hooks: [Vorschlag 1] || [Vorschlag 2] || [Vorschlag 3]
     (drei unterschiedliche "Text im Bild"-Hooks, je max. 8 Wörter, verschiedene Hook-Typen; "hook:" = dein Favorit daraus)
   - caption.txt (fertige Caption)
   - notizen.md: Belege mit Quelle, schwächste Stelle, Wegklick-Risiko und eine Zeile "Warum dieses Thema".
4. Schreib keine anderen Dateien. Antworte am Ende nur mit "FERTIG: <Titel>".
"""


def claude_exe():
    for c in (shutil.which("claude"), *(str(Path.home() / ".local" / "bin" / n) for n in ("claude.exe", "claude")),
              "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if c and Path(c).exists():
            return c
    raise RuntimeError("claude CLI nicht gefunden")


def generate_script(topic, brief="", fmt=None):
    """Runs the reel-skripter headless; the result appears in the REEL tab."""
    base = time.strftime("%Y-%m-%d-%H%M-") + (slug(topic) if topic else "neues-skript")
    rid, n = base, 2
    while rdir(rid).exists():       # two ideas in the same minute must not share a folder
        rid, n = f"{base}-{n}", n + 1
    d = rdir(rid)
    (d / "raw").mkdir(parents=True, exist_ok=True)
    if fmt:                         # 10K course: the format decides the weekly mix type (zeig/lern/arbeit)
        extra.write_format(d, fmt)
    set_status(rid, "schreibt", "reel-skripter schreibt Skript + Hooks" + (f": {topic}" if topic else " (sucht selbst ein Thema)"))
    RUNNING[rid] = "schreibt"
    prog_begin(rid, "write", ["write"], {"*": 0.0})
    prog_step(rid, "write")

    def work():
        ok = False
        try:
            prompt = studio_profil.fill(AGENT_PROMPT).format(
                topic=topic or "(keins vorgegeben)", folder=str(d), brief="\n" + brief if brief else "",
                topic_step=("Nimm genau dieses Thema." if topic else
                            "Such selbst drei Themen, die zu stimme.md und zur Zielgruppe §ZIELGRUPPE§ passen, und nimm das stärkste."))
            with open(d / "agent.log", "w", encoding="utf-8") as lf:
                # prompt via stdin: --allowedTools/--add-dir are variadic and
                # would swallow a trailing positional prompt
                r = subprocess.run([claude_exe(), "-p", "--agent", "reel-skripter",
                                    "--allowedTools", "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,Skill",
                                    "--add-dir", str(VAULT)],
                                   input=studio_profil.fill(prompt), text=True, encoding="utf-8",
                                   cwd=str(VAULT), stdout=lf, stderr=subprocess.STDOUT, timeout=1800,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if not (d / "skript.md").exists():
                tail = (d / "agent.log").read_text(encoding="utf-8", errors="replace").strip()[-300:]
                raise RuntimeError(f"kein skript.md (rc={r.returncode}): {tail}")
            meta, sentences = parse_script(d / "skript.md")
            if not sentences:
                raise RuntimeError("skript.md ohne Sätze")
            set_status(rid, "skript", "Entwurf: Hook wählen, Skript prüfen, dann aufnehmen")
            ok = True
        except Exception as e:
            set_status(rid, "fehler", f"Skript: {e}")
        finally:
            prog_end(rid, ok)
            RUNNING.pop(rid, None)
    threading.Thread(target=work, daemon=True).start()
    return rid


def set_hook(rid, hook):
    """Write the chosen hook into skript.md (and the cut project, if it exists)."""
    hook = re.sub(r"[\r\n]+", " ", hook).strip()
    p = rdir(rid) / "skript.md"
    free = read_json(rdir(rid) / FREE_FILE, None)
    if free is not None and not p.exists():
        write_json(rdir(rid) / FREE_FILE, dict(free, hook=hook, no_hook=False))
        text = None
    else:
        text = p.read_text(encoding="utf-8")
    m = text and re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if text is not None and not m:
        text = f"---\nhook: {hook}\n---\n\n" + text
    elif text is not None:
        fm = m.group(1)
        if re.search(r"^hook:", fm, re.M):
            fm = re.sub(r"^hook:.*$", lambda _: f"hook: {hook}", fm, flags=re.M)
        else:
            fm += f"\nhook: {hook}"
        text = "---\n" + fm + "\n---\n" + text[m.end():]
    if text is not None:
        p.write_text(text, encoding="utf-8")
    lay_p = wdir(rid) / "sf_layout.json"
    if lay_p.exists():
        lay = read_json(lay_p, {})
        lay.setdefault("title", {})["lines"] = [hook] if hook else []
        write_json(lay_p, lay)


def start_cockpit(rid):
    w = wdir(rid)
    reel = read_json(w / "reel.json", {})
    if not reel.get("source"):
        raise RuntimeError("Reel ist noch nicht geschnitten")
    subprocess.run([PY, HERE / "port_tool.py", "kill", str(COCKPIT_PORT)], capture_output=True)
    write_json(w / "cockpit.json", {"src_video": reel["source"], "segments": "segments_v5_repaired.json",
                                    "qa": "qa_stage_a.json", "port": COCKPIT_PORT})
    lf = open(w / "cockpit.log", "a", encoding="utf-8")
    # CREATE_NO_WINDOW only: with DETACHED_PROCESS the venv launcher has no console, the real
    # interpreter gets a new one and Windows 11 opens a terminal window (closing it kills the cockpit)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen([PY, HERE / "cockpit_server.py", w, w / "segments_v5_repaired.json",
                      w / "qa_stage_a.json", str(COCKPIT_PORT), reel["source"]],
                     cwd=ROOT, stdout=lf, stderr=subprocess.STDOUT, creationflags=flags,
                     env=dict(os.environ, PYTHONUTF8="1"))
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", COCKPIT_PORT), 0.5).close()
            return f"http://127.0.0.1:{COCKPIT_PORT}/"
        except OSError:
            time.sleep(0.5)
    raise RuntimeError("Cockpit startet nicht, siehe cockpit.log")


def new_reel(title, text, hook="", cta=""):
    rid = time.strftime("%Y-%m-%d-") + slug(title)
    d = rdir(rid)
    n = 2
    while d.exists():
        rid = time.strftime("%Y-%m-%d-") + slug(title) + f"-{n}"
        d, n = rdir(rid), n + 1
    (d / "raw").mkdir(parents=True)
    fm = [f"title: {title}"] + ([f"hook: {hook}"] if hook else []) + ([f"cta: {cta}"] if cta else [])
    (d / "skript.md").write_text("---\n" + "\n".join(fm) + "\n---\n\n" + text.strip() + "\n", encoding="utf-8")
    set_status(rid, "skript", "bereit zum Aufnehmen")
    return rid


def new_free_reel(title, hook="", cta=""):
    """Reel for a take that was spoken freely: folder + marker, the upload then starts the cut without a script."""
    title = (title or "").strip() or "Freie Aufnahme"
    base = time.strftime("%Y-%m-%d-") + slug(title)
    rid, n = base, 2
    while rdir(rid).exists():
        rid, n = f"{base}-{n}", n + 1
    raw_dir(rid).mkdir(parents=True)
    write_json(rdir(rid) / FREE_FILE, {"title": title, "hook": (hook or "").strip(),
                                       "cta": (cta or "").strip()})
    set_status(rid, "skript", "wartet auf die Aufnahme (ohne Skript)")
    return rid


CROPX = {"links": 0.33, "mitte": 0.5, "rechts": 0.67, "split": "split"}


def new_clip_reel(title, focus, crop, maxlen):
    """Reel from a long video: folder + request, the upload then starts the job."""
    title = (title or "").strip() or "Reel aus Video"
    base = time.strftime("%Y-%m-%d-%H%M-") + slug(title)
    rid, n = base, 2
    while rdir(rid).exists():
        rid, n = f"{base}-{n}", n + 1
    (raw_dir(rid)).mkdir(parents=True)
    write_json(rdir(rid) / "clip_request.json", {
        "title": title, "focus": (focus or "").strip()[:500],
        "cropx": CROPX.get(crop, 0.5), "maxlen": max(15, min(int(maxlen or 60), 90))})
    set_status(rid, "hochgeladen", "wartet auf das lange Video")
    return rid


# --- http --------------------------------------------------------------------
class H(BaseHTTPRequestHandler):
    server_version = "ReelStudio/1"

    def log_message(self, fmt, *a):
        pass

    def local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def q(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def authed(self):
        return self.local() or (self.q().get("k") or [""])[0] == TOKEN

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, ensure_ascii=False).encode() if not isinstance(body, str) else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def file(self, path, ctype):
        if path.suffix == ".html":
            return self.send(200, studio_profil.fill_html(path.read_text(encoding="utf-8")), ctype)
        size = path.stat().st_size
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else end
                else:
                    start = max(0, size - int(m.group(2)))
        end = min(end, size - 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", ctype)
        if ctype.startswith("text/html"):     # Safari must never keep an old upload page
            self.send_header("Cache-Control", "no-store")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

    def mjpeg(self):
        """Live iPhone preview as multipart JPEG, one connection per open teleprompter."""
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last = -1
        try:
            while PREVIEW.want:
                last, jpg = PREVIEW.frames(last)
                if jpg is None or time.time() - PREVIEW.t > 2.5:
                    continue
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                self.wfile.flush()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def route(self):
        p = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        m = re.fullmatch(r"/api/reels/([a-z0-9-]+)(/[a-z-]+)?", p)
        return p, (m.group(1) if m else None), ((m.group(2) or "")[1:] if m else None)

    def do_GET(self):
        p, rid, act = self.route()
        try:
            if p == "/m":
                return self.file(UI / "phone.html", "text/html; charset=utf-8") if self.authed() else self.send(403, "Token fehlt", "text/plain")
            if p == "/m/spick":     # camera cheat sheet (presets + checklist), linked from the phone page
                return self.file(UI / "spickzettel.html", "text/html; charset=utf-8") if self.authed() else self.send(403, "Token fehlt", "text/plain")
            if p == "/m/blackmagic.xml" and self.authed():
                data = blackmagic_xml().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="reel-studio-vorschau.xml"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            if p == "/preview.mjpg" and self.local():
                return self.mjpeg()
            if p == "/api/preview" and self.local():
                return self.send(200, PREVIEW.status())
            if not self.authed():
                return self.send(403, {"error": "forbidden"})
            if p == "/api/ping":            # cheap liveness check for the REEL tab watchdog
                return self.send(200, {"ok": True, "pid": os.getpid()})
            if p == "/" and self.local():
                return self.file(UI / "studio.html", "text/html; charset=utf-8")
            if p.startswith("/ui/") and self.local():
                f = (UI / p[4:]).resolve()
                if UI.resolve() in f.parents and f.exists():
                    ctype = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}.get(f.suffix, "application/octet-stream")
                    return self.file(f, ctype)
            if p == "/api/info" and self.local():
                return self.send(200, {"lan": f"http://{lan_ip()}:{ARGS.port}", "token": TOKEN,
                                       "reels": str(REELS)})
            if p == "/api/reels":
                return self.send(200, list_reels())
            if p == "/api/active":
                return self.send(200, {"id": get_active()})
            if p == "/api/best" and self.local():
                items = [{k: v for k, v in t.items() if k != "text"} for t in extra.best_performers(VAULT)]
                return self.send(200, {"templates": items, "themes": extra.themes(VAULT)})
            if p == "/api/ideas" and self.local():
                return self.send(200, {"ideas": extra.ideas(VAULT), "fetch": extra.FETCH})
            if p == "/api/growth" and self.local():      # 10K card: numbers from the IG snapshot
                return self.send(200, extra.growth(VAULT))
            if rid and act == "check" and self.local():  # automatic pre-post check of one reel
                d = rdir(rid)
                if not d.is_dir():
                    return self.send(404, {"error": "not found"})
                meta, sentences = parse_script(d / "skript.md") if (d / "skript.md").exists() else ({}, [])
                return self.send(200, extra.post_check(d, meta, sentences))
            if p == "/api/music" and self.local():       # free background music (CC0)
                return self.send(200, {"tracks": reel_music.library(), "levels": list(reel_music.LEVELS)})
            if rid and act == "music" and self.local():
                if not rdir(rid).is_dir():
                    return self.send(404, {"error": "not found"})
                return self.send(200, {"suggest": music_suggestion(rid), "music": music_view(rid)})
            mu = re.fullmatch(r"/media/music/([a-z0-9-]+)\.mp3", p)
            if mu and self.local() and reel_music.track(mu.group(1)):
                return self.file(reel_music.MUSIC / reel_music.track(mu.group(1))["file"], "audio/mpeg")
            if p == "/api/yt":
                return self.send(200, list_yt())
            if rid and not act and is_yt(rid):
                return self.send(200, yt_info(rid)) if rdir(rid).is_dir() else self.send(404, {"error": "not found"})
            if rid and not act:
                return self.send(200, reel_info(rid))
            if rid and act == "upload":
                if not rdir(rid).is_dir():
                    return self.send(404, {"error": "not found"})
                if not uploadable(rid):
                    return self.send(422, {"error": "Dieses Reel hat kein Skript. Am Laptop das richtige Skript öffnen."})
                if (self.q().get("v") or ["1"])[0] < "2":
                    return self.send(426, {"error": "Alte Upload-Seite. Bitte die Seite neu laden, dann dasselbe Video wählen."})
                q = self.q()
                try:
                    clip = upload_clip(rid, q)
                    ins = insert_params(q)
                except ReelBusy as e:
                    return self.send(423, {"error": str(e)})
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                name = os.path.basename((q.get("name") or ["aufnahme.mp4"])[0])
                if not upload_ext_ok(name, ins):
                    return self.send(400, {"error": f"Dateityp {Path(name).suffix} geht nicht"})
                have, fin = upload_state(rid, name, int((q.get("size") or ["0"])[0]), clip, ins)
                if fin and ins and fin.get("insert"):
                    # the same file again with a corrected keyword: keep the file, take the new words
                    try:
                        if update_insert(rid, fin["insert"], ins["kw"], ins["label"]) and has_cut(rid):
                            job(rid, "inserts")
                    except KeyError:
                        pass
                return self.send(200, {"offset": have, "done": bool(fin), "file": (fin or {}).get("done"),
                                       "video": (fin or {}).get("video")})
            mt = re.fullmatch(r"/media/([a-z0-9-]+)/thumb\.jpg", p)
            if mt and self.local():
                f = thumb(mt.group(1))
                if f:
                    return self.file(f, "image/jpeg")
            mm = re.fullmatch(r"/media/([a-z0-9-]+)/(proxy|final|musik)\.mp4", p)
            if mm and self.local():
                f = (wdir(mm.group(1)) / "proxy.mp4") if mm.group(2) == "proxy" else (
                    rdir(mm.group(1)) / (reel_music.OUT if mm.group(2) == "musik" else "final.mp4"))
                if f.exists():
                    return self.file(f, "video/mp4")
            if rid and act == "log" and self.local():
                f = wdir(rid) / "reel.log"
                txt = f.read_text(encoding="utf-8", errors="replace")[-6000:] if f.exists() else ""
                return self.send(200, txt, "text/plain; charset=utf-8")
            self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(500, {"error": str(e)})

    def do_PUT(self):
        p, rid, act = self.route()
        if not self.authed():
            return self.send(403, {"error": "forbidden"})
        if rid and act in ("upload", "raw") and rdir(rid).is_dir() and not uploadable(rid):
            return self.send(422, {"error": "Dieses Reel hat kein Skript. Am Laptop das richtige Skript öffnen."})
        if rid and act == "upload" and (self.q().get("v") or ["1"])[0] < "2":
            return self.send(426, {"error": "Alte Upload-Seite. Bitte die Seite neu laden, dann dasselbe Video wählen."})
        if rid and act == "upload" and rdir(rid).is_dir():
            try:
                if (self.q().get("stream") or ["0"])[0] == "1":
                    return self.put_stream(rid)
                return self.put_chunk(rid)
            except Exception as e:      # phone went away mid-chunk: it resumes from the offset later
                log(f"[{rid}] Upload-Abschnitt abgebrochen: {e}")
                try:
                    self.send(500, {"error": str(e)})
                except OSError:
                    pass
                return
        if not (rid and act == "raw"):
            return self.send(404, {"error": "not found"})
        try:
            name = os.path.basename((self.q().get("name") or ["aufnahme.mp4"])[0])
            ext = Path(name).suffix.lower()
            if ext not in VIDEO_EXT:
                return self.send(400, {"error": f"kein Video ({ext})"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self.send(411, {"error": "Content-Length fehlt"})
            d = raw_dir(rid)
            d.mkdir(parents=True, exist_ok=True)
            part = d / (time.strftime("%H%M%S-") + re.sub(r"[^A-Za-z0-9._-]", "_", name) + ".part")
            RAW_UPLOADS.add(rid)
            set_status(rid, "lädt hoch", f"{n / 1e6:.0f} MB")
            left = n
            with open(part, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(4 << 20, left))
                    if not chunk:
                        raise RuntimeError("Upload abgebrochen")
                    f.write(chunk)
                    left -= len(chunk)
            res = finish_upload(rid, part, name, (self.q().get("auto") or ["1"])[0] == "1")
            self.send(200, {"ok": True, "file": res["file"], "video": res["video"]})
        except Exception as e:
            set_status(rid, "fehler", f"Upload: {e}")
            self.send(500, {"error": str(e)})
        finally:
            RAW_UPLOADS.discard(rid)

    def put_chunk(self, rid):
        """One piece of a resumable upload. Only the piece that starts exactly at the
        received offset is written, so late or repeated pieces cannot corrupt the file."""
        q = self.q()
        name = os.path.basename((q.get("name") or ["aufnahme.mp4"])[0])
        try:
            size, off = int(q["size"][0]), int(q["offset"][0])
        except (KeyError, ValueError):
            return self.send(400, {"error": "size und offset nötig"})
        try:
            clip = upload_clip(rid, q)
            ins = insert_params(q)
        except ReelBusy as e:
            return self.send(423, {"error": str(e)})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        if not upload_ext_ok(name, ins):
            return self.send(400, {"error": f"Dateityp {Path(name).suffix} geht nicht"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:      # WebKit bug: empty body for disk-backed files, the page then sends from memory
            return self.send(411, {"error": "leerer Abschnitt"})
        if size <= 0 or off < 0 or n > CHUNK_MAX or off + n > size:
            return self.send(400, {"error": "ungültiger Abschnitt"})
        self.connection.settimeout(60)      # a phone that went to sleep must not hold this thread forever
        data = bytearray()
        while len(data) < n:
            b = self.rfile.read(min(1 << 20, n - len(data)))
            if not b:
                raise ConnectionError("Verbindung weg")
            data += b
        part, meta = upload_paths(rid, name, size, clip, ins)
        with UPLOAD_LOCK:
            have, fin = upload_state(rid, name, size, clip, ins)
            if fin:
                return self.send(200, {"ok": True, "done": True, "offset": size,
                                       "file": fin.get("done"), "video": fin.get("video")})
            if off != have or stream_busy(part):     # never interleave with a running stream
                return self.send(409, {"offset": have})
            part.parent.mkdir(parents=True, exist_ok=True)
            if off == 0:
                drop_stale_uploads(rid)
                write_json(meta, {"name": name, "size": size, "started": time.time()})
            with open(part, "wb" if off == 0 else "ab") as f:
                f.write(data)
            done = off + n
            if done < size:
                pre = "Einblendung · " if ins else (f"Clip {clip['idx']} von {clip['count']} · " if clip else "")
                write_json(status_file(rid), {
                    "state": "lädt hoch", "part": True, "updated": time.time(),
                    "msg": f"{pre}{100 * done // size} % · {done / 1e6:.0f} von {size / 1e6:.0f} MB"})
                return self.send(200, {"offset": done})
            res = finish_upload(rid, part, name, (q.get("auto") or ["1"])[0] == "1", clip, ins,
                                (q.get("last") or ["1"])[0] == "1")
            write_json(meta, {"name": name, "size": size, "done": res["file"], "video": res["video"],
                              "insert": res.get("insert"), "at": time.time()})
        self.send(200, dict(res, offset=size))

    def put_stream(self, rid):
        """The whole video in one request. Bytes the laptop already has are read and dropped,
        the rest is appended as it arrives, so a broken stream always leaves a valid prefix."""
        q = self.q()
        name = os.path.basename((q.get("name") or ["aufnahme.mp4"])[0])
        try:
            size = int(q["size"][0])
            clip = upload_clip(rid, q)
            ins = insert_params(q)
        except KeyError:
            return self.send(400, {"error": "size nötig"})
        except ReelBusy as e:
            return self.send(423, {"error": str(e)})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        if not upload_ext_ok(name, ins):
            return self.send(400, {"error": f"Dateityp {Path(name).suffix} geht nicht"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return self.send(411, {"error": "leerer Upload"})
        if size <= 0 or n != size:
            return self.send(400, {"error": "Stream muss die ganze Datei enthalten"})
        part, meta = upload_paths(rid, name, size, clip, ins)
        self.connection.settimeout(STREAM_IDLE)
        gen, lk = stream_claim(part)
        if not lk.acquire(timeout=STREAM_IDLE + 10):
            return self.send(409, {"offset": upload_state(rid, name, size, clip, ins)[0]})
        try:
            if not stream_current(part, gen):
                return self.send(409, {"offset": upload_state(rid, name, size, clip, ins)[0]})
            with UPLOAD_LOCK:
                have, fin = upload_state(rid, name, size, clip, ins)
                if fin:
                    return self.send(200, {"ok": True, "done": True, "offset": size,
                                           "file": fin.get("done"), "video": fin.get("video")})
                part.parent.mkdir(parents=True, exist_ok=True)
                if have == 0:
                    drop_stale_uploads(rid)
                    write_json(meta, {"name": name, "size": size, "started": time.time()})

            t0, got = time.time(), [0]

            def read(k):
                b = self.rfile.read(k)
                if not b:
                    raise ConnectionError("Verbindung weg")
                if not stream_current(part, gen):
                    raise ConnectionError("ein neuerer Upload übernimmt")
                got[0] += len(b)
                return b

            def rate():     # WLAN speed of this request, skipped part included
                return got[0] / 1e6 / max(time.time() - t0, 0.001)

            left = n
            skip = have
            try:
                while skip > 0:
                    b = read(min(4 << 20, skip))
                    skip -= len(b)
                    left -= len(b)
                done, last = have, 0.0
                pre = "Einblendung · " if ins else (f"Clip {clip['idx']} von {clip['count']} · " if clip else "")
                with open(part, "ab" if have else "wb") as f:
                    while left > 0:
                        b = read(min(1 << 20, left))
                        f.write(b)
                        left -= len(b)
                        done += len(b)
                        if time.time() - last > 1:
                            f.flush()
                            last = time.time()
                            write_json(status_file(rid), {
                                "state": "lädt hoch", "part": True, "updated": last,
                                "msg": f"{pre}{100 * done // size} % · {done / 1e6:.0f} von {size / 1e6:.0f} MB"
                                       f" · {rate():.0f} MB/s"})
            finally:
                log(f"[{rid}] Stream {name}: {got[0] / 1e6:.0f} MB in {time.time() - t0:.0f} s"
                    f" = {rate():.1f} MB/s" + (f", {have / 1e6:.0f} MB übersprungen" if have else "")
                    + ("" if left == 0 else f", abgebrochen bei {100 * (n - left) // n} %"))
            with UPLOAD_LOCK:
                res = finish_upload(rid, part, name, (q.get("auto") or ["1"])[0] == "1", clip, ins,
                                    (q.get("last") or ["1"])[0] == "1")
                write_json(meta, {"name": name, "size": size, "done": res["file"], "video": res["video"],
                                  "insert": res.get("insert"), "at": time.time()})
            self.send(200, dict(res, offset=size))
        finally:
            lk.release()

    def do_POST(self):
        p, rid, act = self.route()
        if p == "/api/yt" and self.authed():     # the phone may create a YouTube project (token needed)
            try:
                b = self.body_json()
                rid = new_yt_project(b.get("title"), b.get("day"))
                log(f"[{rid}] YouTube-Projekt angelegt: {rdir(rid)}")
                return self.send(200, yt_info(rid))
            except Exception as e:
                return self.send(500, {"error": str(e)})
        if p == "/api/free" and self.authed():   # the phone may open a reel without script (token needed)
            try:
                b = self.body_json()
                new_id = new_free_reel(b.get("title"), b.get("hook", ""), b.get("cta", ""))
                set_active(new_id)
                return self.send(200, {"id": new_id})
            except Exception as e:
                return self.send(500, {"error": str(e)})
        if p == "/api/ideas/quick" and self.authed():   # idea dictated on the phone (token needed)
            try:
                text = str(self.body_json().get("text") or "").strip()[:3000]
                if len(text) < 10:
                    return self.send(400, {"error": "Die Idee ist zu kurz"})
                title = " ".join(text.split()[:6])
                return self.send(200, {"id": generate_script(title, extra.idea_brief(text))})
            except Exception as e:
                return self.send(500, {"error": str(e)})
        if not self.local():
            return self.send(403, {"error": "forbidden"})
        try:
            if rid and act == "trash":
                if is_yt(rid):
                    return self.send(400, {"error": "YouTube-Rohmaterial wird hier nicht gelöscht"})
                if RUNNING.get(rid):
                    return self.send(409, {"error": "Bei diesem Reel läuft noch etwas. Bitte kurz warten."})
                if not rdir(rid).is_dir():
                    return self.send(404, {"error": "not found"})
                if get_active() == rid:
                    ACTIVE_FILE.unlink(missing_ok=True)
                try:
                    target = extra.trash_reel(REELS, rid, rdir(rid), wdir(rid))
                except PermissionError:
                    return self.send(409, {"error": "Eine Datei ist noch offen (Video oder Cockpit). "
                                                    "Schließen und nochmal versuchen."})
                log(f"[{rid}] in den Papierkorb: {target}")
                return self.send(200, {"ok": True})
            if p == "/api/best/generate":
                b = self.body_json()
                template = next((t for t in extra.best_performers(VAULT) if t["id"] == b.get("id")), None)
                if not template:
                    return self.send(404, {"error": "Diese Vorlage gibt es nicht mehr"})
                theme = str(b.get("theme") or "").strip()[:200]
                title = template["name"] + (f" {theme}" if theme else "")
                return self.send(200, {"id": generate_script(title, extra.template_brief(template, theme))})
            if p == "/api/ideas/generate":
                name = str(self.body_json().get("name") or "")
                idea = next((i for i in extra.ideas(VAULT) if i["name"] == name), None)
                if not idea:
                    return self.send(404, {"error": "Diese Idee gibt es nicht mehr"})
                new_id = generate_script(idea["title"], extra.idea_brief(idea["text"]))
                extra.mark_idea(VAULT, name, new_id)
                return self.send(200, {"id": new_id})
            if p == "/api/ideas/fetch":
                extra.fetch_ideas(VAULT, os.environ.get("REEL_IDEAS_SOURCE"))
                return self.send(200, extra.FETCH)
            if rid and act == "folder" and is_yt(rid):
                platform_compat.open_path(str(rdir(rid)))
                return self.send(200, {"ok": True})
            if p == "/api/reels":
                b = self.body_json()
                if not (b.get("title") and b.get("text")):
                    return self.send(400, {"error": "title und text nötig"})
                return self.send(200, {"id": new_reel(b["title"], b["text"], b.get("hook", ""), b.get("cta", ""))})
            if p == "/api/clips":
                b = self.body_json()
                return self.send(200, {"id": new_clip_reel(b.get("title"), b.get("focus"),
                                                           b.get("crop", "mitte"), b.get("maxlen", 60))})
            if p == "/api/preview/start":
                PREVIEW.start()
                return self.send(200, PREVIEW.status())
            if p == "/api/preview/stop":
                PREVIEW.stop()
                return self.send(200, {"ok": True})
            if p == "/api/generate":
                b = self.body_json()
                topic, fmt = (b.get("topic") or "").strip(), b.get("format") or None
                if fmt and fmt not in extra.FORMATS:
                    return self.send(400, {"error": "Unbekanntes Format"})
                if fmt and extra.FORMATS[fmt].get("needs_topic") and not topic:
                    return self.send(400, {"error": "Für dieses Format brauchst du ein Thema, z. B. die Frage aus der Story."})
                return self.send(200, {"id": generate_script(topic, extra.format_brief(fmt), fmt)})
            if rid and act == "hook":
                set_hook(rid, self.body_json().get("hook") or "")
                return self.send(200, {"ok": True})
            if rid and act == "active":
                if not rdir(rid).is_dir():
                    return self.send(404, {"error": "not found"})
                set_active(rid)
                return self.send(200, {"ok": True})
            if rid and act == "script":
                platform_compat.open_path(str(rdir(rid) / "skript.md"))
                return self.send(200, {"ok": True})
            if rid and act in ("build", "export", "post", "reselect", "grid"):
                job(rid, act)
                return self.send(200, {"ok": True})
            if rid and act == "music":       # {track: id | "auto" | "", level}: lay music under the export or take it out
                b = self.body_json()
                if RUNNING.get(rid):
                    return self.send(409, {"error": "Bei diesem Reel läuft noch etwas. Bitte kurz warten."})
                if not (rdir(rid) / "final.mp4").exists():
                    return self.send(409, {"error": "Erst „Final exportieren“, dann kommt die Musik drunter."})
                tid = b.get("track") or ""
                if not tid:
                    try:
                        (rdir(rid) / reel_music.OUT).unlink(missing_ok=True)
                    except PermissionError:
                        return self.send(409, {"error": "Das Video ist noch offen. Kurz warten, dann nochmal."})
                    (rdir(rid) / reel_music.CHOICE).unlink(missing_ok=True)
                    st = read_json(status_file(rid), {})
                    set_status(rid, st.get("state") or "final", st.get("msg", "").split(" · mit Musik")[0])
                    return self.send(200, {"ok": True})
                if tid == "auto":
                    tid = music_suggestion(rid)
                level = b.get("level") or "mittel"
                if not reel_music.track(tid) or level not in reel_music.LEVELS:
                    return self.send(400, {"error": "Diesen Musiktitel gibt es nicht"})
                write_json(rdir(rid) / reel_music.CHOICE, {"track": tid, "level": level})
                job(rid, "music")
                return self.send(200, {"ok": True, "track": tid})
            if rid and act == "dictate":     # spoken correction, only turned into text here
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= DICTATE_MAX:
                    return self.send(413, {"error": "Aufnahme ist leer oder zu lang"})
                data = self.rfile.read(n)
                if not rdir(rid).is_dir():
                    return self.send(404, {"error": "not found"})
                text = dictate(rid, data, (self.headers.get("Content-Type") or "").lower())
                return self.send(200, {"text": text})
            if rid and act in ("fix", "unfix"):
                if RUNNING.get(rid):
                    return self.send(409, {"error": "Bei diesem Reel läuft noch etwas. Bitte kurz warten."})
                if not has_cut(rid):
                    return self.send(409, {"error": "Das Reel ist noch nicht geschnitten."})
                if act == "fix":
                    text = str(self.body_json().get("text") or "").strip()[:8000]
                    if len(text) < 4:
                        return self.send(400, {"error": "Sag oder schreib zuerst, was geändert werden soll."})
                    (wdir(rid) / "fix_text.txt").write_text(text, encoding="utf-8")
                elif not (fix_view(rid) or {}).get("undo"):
                    return self.send(409, {"error": "Es gibt keine Korrektur zum Zurücknehmen."})
                job(rid, act)
                return self.send(200, {"ok": True})
            if rid and act == "inserts":     # studio: change a keyword, delete an insert or place again
                b = self.body_json()
                try:
                    if b.get("id"):
                        update_insert(rid, b["id"], b.get("kw"), b.get("label"), bool(b.get("delete")))
                except KeyError:
                    return self.send(404, {"error": "Einblendung gibt es nicht mehr"})
                if has_cut(rid):
                    job(rid, "inserts")
                return self.send(200, {"ok": True, "inserts": insert_view(rid)})
            if rid and act == "cockpit":
                return self.send(200, {"url": start_cockpit(rid)})
            if rid and act == "folder":
                platform_compat.open_path(str(rdir(rid)))
                return self.send(200, {"ok": True})
            self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(500, {"error": str(e)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = not platform_compat.IS_WIN


if __name__ == "__main__":
    srv = Server(("0.0.0.0", ARGS.port), H)
    log(f"Reel studio on http://127.0.0.1:{ARGS.port}/  phone: http://{lan_ip()}:{ARGS.port}/m  reels: {REELS}")
    srv.serve_forever()
