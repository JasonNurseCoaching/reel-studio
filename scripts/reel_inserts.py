#!/usr/bin/env python3
"""Inserts for a reel (03.12.2026): training clips and before/after photos from the phone upload.

the creator uploads them next to the recording and gives each one a keyword. This script finds the
sentence where he says it (local fuzzy match on the transcript, no API), builds the card and
places it in the cut project:

  picture or landscape video  card in the top half (1080x960, CI ground, rounded media, optional
                              gold pill), the creator moves down below it, captions between card and head
  upright video               full-screen cutaway over the creator, his voice keeps running
  two pictures, same keyword  one card, side by side in upload order (before left, after right)

Insert audio is never used. Idempotent: every run first undoes what the previous run placed
(marked with auto_insert / _ins_prev), so it can run after reel_build, after hand-made
post-processing and after cockpit edits.

Inputs:  <reel_dir>/einblendungen.json  {"items": [{id, file, name, kind, kw, label, at}]}
         <workdir> cut project (words_aai.json, cockpit_overrides.json, captions_sf.json, sf_layout.json)
Output:  <workdir>/inserts_result.json   where each insert landed (or why not)

Usage: reel_inserts.py <reel_dir> <workdir>
"""
import copy
import studio_profil
import hashlib
import json
import os
import re
import subprocess
import sys
from difflib import SequenceMatcher
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONT = str(HERE.parent / "assets" / "fonts" / "Inter-ExtraBold.ttf")

CARD_OY = 42.0              # % of the height: the creator's head moves below the 960-px card (no face found)
# Shift per recording from the face box (03.12.): the chin lands where it sat in the approved
# 21-kg reel (face 0.28-0.51 + oy 42 = 0.93); the eyes always stay below the card and captions.
TARGET_CHIN = 0.93
EYES_MIN = 0.55
OY_MAX = 45.0
FACE_PS1 = HERE / "face_detect_win.ps1"
CARD_CAP_Y = 0.5390625      # captions between card edge and head (approved 25.11.)
CAP_OUTLINE = {"stroke": 4, "stroke_color": [0, 0, 0], "shadow": 0}
FULL_GEO = {"x": 0.5, "y": 0.5, "w": 1.0}
# the creator's hook standard (23.11., lowered 11.12.): black text on a white box in the upper third,
# over the head, the whole reel. y=300 survives the 4:5 and 3:4 preview crops of Instagram.
HOOK_STD = {"size": 54, "line_h": 82, "y": 300, "anchor": "top", "max_w": 1000, "fill": [0, 0, 0],
            "stroke": 0, "shadow": 0, "box": {"bg": [255, 255, 255], "pad_x": 26, "pad_y": 12, "radius": 16},
            "show_s": 100000}
ACCEPT = 0.7                # a keyword word must clearly appear in the sentence
MIN_IMAGE_S = 3.0           # seconds in the finished reel: shorter cannot be read (the creator, 19.12.)
MAX_IMAGE_CLIPS = 4
MAX_VIDEO_CLIPS = 4
# Focus layout (the creator, 19.12.): the picture is the main thing, as large as it gets and never cropped,
# the caption sits below it and the creator runs on small at the bottom.
FOCUS_BOTTOM, FOCUS_CAP_Y = 1402, 1456 / 1920
PIP = {"x": 377, "y": 1510, "w": 326, "h": 384, "r": 34}
SOLO_BOTTOM, SOLO_CAP_Y = 1560, 1622 / 1920     # `solo`: the picture alone, without the creator
CARD_W, CARD_H = 1080, 960
# dark ground since 18.12. (quality look): light grey next to the graded picture looked cheap
BG, GLOW, EDGE, INK, GOLD = (13, 13, 13), (37, 37, 37), (66, 65, 63), (24, 24, 24), tuple(studio_profil.accent())
FPS = 30

STOP = set("""
der die das den dem des ein eine einen einem einer eines und oder aber mit ohne im in am an auf aus
bei beim zum zur von vom zu fuer ueber unter vor nach hier da dann so wie was wer ist sind war bin
bist hat habe haben ich du er sie es wir ihr mein meine dein deine sein seine mal noch nur auch
nicht kein keine ja nein jetzt schon sehr ganz mehr man dir mir mich dich uns euch ab bis als
""".split())


# --- keyword search ------------------------------------------------------------------

def norm(text):
    s = str(text or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def keyword_tokens(kw):
    return [t for t in norm(kw).split() if t not in STOP and len(t) > 1]


def word_score(t, w):
    if t == w:
        return 1.0
    if len(t) >= 4 and len(w) >= 4 and (w.startswith(t) or t.startswith(w)):
        return 0.9          # Kniebeuge / Kniebeugen
    if len(t) >= 5 and t in w:
        return 0.8          # Training in Personaltraining
    if len(w) >= 5 and w in t:
        return 0.7
    if len(t) >= 4:
        r = SequenceMatcher(None, t, w).ratio()
        if r >= 0.8:
            return r * 0.85  # typo
    return 0.0


def clip_score(tokens, text):
    words = norm(text).split()
    best = [max((word_score(t, w) for w in words), default=0.0) for t in tokens]
    return sum(best), max(best, default=0.0)


def rank_clips(kw, texts):
    """Sentences that clearly contain the keyword, best first (more keyword words, then earlier)."""
    tokens = keyword_tokens(kw)
    if not tokens:
        return []
    scored = []
    for k, text in enumerate(texts):
        total, top = clip_score(tokens, text)
        if top >= ACCEPT:
            scored.append((total, k))
    return [k for total, k in sorted(scored, key=lambda x: (-x[0], x[1]))]


def match_clip(kw, texts):
    ranked = rank_clips(kw, texts)
    if not ranked:
        return None, 0.0
    return ranked[0], clip_score(keyword_tokens(kw), texts[ranked[0]])[0]


# --- placement -----------------------------------------------------------------------

def insert_mode(item):
    """focus (standard since 19.12.), card or full. `mode` in einblendungen.json wins (03.12.: the creator
    wanted an upright clip as a card above his head)."""
    if item.get("mode") in ("focus", "card", "full"):
        return item["mode"]
    if item.get("kind") == "video" and (item.get("h") or 0) > (item.get("w") or 0):
        return "full"
    return "focus"


def crop_px(w, h, crop):
    """`crop` = [x, y, w, h] as fractions of the upright frame -> even pixels inside the frame."""
    if not crop:
        return 0, 0, w, h
    fx, fy, fw, fh = (min(max(float(v), 0.0), 1.0) for v in crop)
    ev = lambda v: int(round(v / 2)) * 2
    x, y = min(ev(fx * w), w - 2), min(ev(fy * h), h - 2)
    return x, y, max(2, min(ev(fw * w), (w - x) // 2 * 2)), max(2, min(ev(fh * h), (h - y) // 2 * 2))


def media_size(it):
    """Upright size of what is shown of an insert (after its crop)."""
    return crop_px(it["w"], it["h"], it.get("crop"))[2:]


def crop_filter(it):
    if not it.get("crop"):
        return ""
    x, y, w, h = crop_px(it["w"], it["h"], it["crop"])
    return f"crop={w}:{h}:{x}:{y},"


def window_times(p, times):
    """(start, end) of a placement on the cut timeline. `after` (seconds, from einblendungen.json)
    starts it later in its sentence, frame-exact, with at least one second left."""
    ks = p["clips"]
    t0, t1 = times[ks[0]][0], times[ks[-1]][1]
    after = max(0.0, float(p.get("after") or 0))
    if after:
        t0 = round(min(t0 + after, max(t0, t1 - 1.0)) * FPS) / FPS
    return t0, t1


def groups(inserts):
    """Pictures with the same keyword share one card; every video stands alone."""
    out, by_kw = [], {}
    for it in inserts:
        key = norm(it.get("kw"))
        if it.get("kind") == "image" and key in by_kw:
            by_kw[key].append(it)
            continue
        g = [it]
        out.append(g)
        if it.get("kind") == "image":
            by_kw[key] = g
    return out


def plan_placements(inserts, texts, durs, speed=1.0):
    """durs = clip lengths on the cut timeline; speed = playback speed of the finished reel."""
    taken, out = set(), []
    for g in groups(inserts):
        head = g[0]
        p = {"ids": [it["id"] for it in g], "kw": head.get("kw", ""), "kind": head.get("kind"),
             "mode": insert_mode(head), "items": g, "clips": None, "why": "",
             "after": max(0.0, float(head.get("after") or 0))}
        out.append(p)
        ranked = rank_clips(head.get("kw"), texts)
        if not ranked:
            p["why"] = f"Stichwort „{head.get('kw', '')}“ nicht gefunden"
            continue
        free = [k for k in ranked if k not in taken]
        if not free:
            p["why"] = f"Stelle zu „{head.get('kw', '')}“ ist schon belegt"
            continue
        k = free[0]
        win = [k]
        if head.get("kind") == "video":
            target = float(head.get("duration") or 0)
            while (len(win) < MAX_VIDEO_CLIPS and win[-1] + 1 < len(durs) and win[-1] + 1 not in taken):
                now = sum(durs[i] for i in win)
                nxt = now + durs[win[-1] + 1]
                if abs(nxt - target) >= abs(now - target):
                    break
                win.append(win[-1] + 1)
        else:
            while (sum(durs[i] for i in win) - p["after"] < MIN_IMAGE_S * speed and win[-1] + 1 < len(durs)
                   and win[-1] + 1 not in taken and len(win) < MAX_IMAGE_CLIPS):
                win.append(win[-1] + 1)
        taken.update(win)
        p["clips"] = win
    return out


# --- project edits (pure, idempotent) ---------------------------------------------------

def _restore(obj, keys):
    prev = obj.pop("_ins_prev", None)
    if prev is None:
        return
    for key in keys:
        if prev.get(key) is None:
            obj.pop(key, None)
        else:
            obj[key] = prev[key]


def _remember(obj, keys):
    if "_ins_prev" not in obj:
        obj["_ins_prev"] = {key: copy.deepcopy(obj.get(key)) for key in keys}


def merge_splits(clips):
    """Undo the clip splits of a previous run (a card that started later in its sentence)."""
    out = []
    for c in clips:
        prev = out[-1] if out else None
        if c.get("_ins_split_of") and prev and prev.get("id") == c["_ins_split_of"] and "_ins_split" in prev:
            info = prev.pop("_ins_split")
            prev["out"] = c["out"]
            if info.get("fade_out") is None:
                prev.pop("fade_out", None)
            else:
                prev["fade_out"] = info["fade_out"]
            continue
        out.append(c)
    return out


def split_clip(clips, times, k, t):
    """Split clip k at cut time t (inside it). The halves touch in the source, so the voice runs on;
    no fade at the seam. Returns nothing, edits clips and times in place."""
    a = clips[k]
    cs, ce = times[k]
    src = round(float(a["in"]) + (t - cs), 4)
    b = copy.deepcopy(a)
    b.update({"id": f"{a['id']}~ins", "in": src, "fade_in": 0, "_ins_split_of": a["id"]})
    a["_ins_split"] = {"fade_out": a.get("fade_out")}
    a.update({"out": src, "fade_out": 0})
    clips.insert(k + 1, b)
    times[k:k + 1] = [(cs, t), (t, ce)]


CAP_SPLIT_MIN = 0.08        # a caption must reach this far over a card edge to be split there


def split_captions(caps, t):
    """Captions running over cut time t become two at t (same text), so each half takes the place
    of its side of a card edge: below the chin before the card, below the card after it."""
    out = []
    for c in caps:
        a, b = float(c.get("start", 0)), float(c.get("end", 0))
        if a + CAP_SPLIT_MIN <= t <= b - CAP_SPLIT_MIN:
            first, second = copy.deepcopy(c), copy.deepcopy(c)
            first["end"], first["_ins_cap_split"] = round(t, 3), True
            second["start"], second["_ins_cap_part"] = round(t, 3), True
            second.pop("_ins_cap_split", None)
            out += [first, second]
        else:
            out.append(c)
    return out


def merge_captions(caps):
    """Undo split_captions of a previous run (after the halves got their own y/style back)."""
    out = []
    for c in caps:
        prev = out[-1] if out else None
        if c.get("_ins_cap_part") and prev and prev.get("_ins_cap_split"):
            prev["end"] = c["end"]
            if c.get("_ins_cap_split"):
                prev["_ins_cap_split"] = True       # the caption ran over a second edge
            else:
                prev.pop("_ins_cap_split")
            continue
        out.append(c)
    return out


def reset_project(ov, caps, lay):
    ov, caps, lay = copy.deepcopy(ov), copy.deepcopy(caps), copy.deepcopy(lay)
    if ov.get("timeline_clips"):
        ov["timeline_clips"] = merge_splits(ov["timeline_clips"])
    state = ov.pop("_ins_state", None)
    if "broll" in ov:
        ov["broll"] = [b for b in ov["broll"] if not b.get("auto_insert")]
        if state and not state.get("had_broll") and not ov["broll"]:
            ov.pop("broll")
    for c in ov.get("timeline_clips", []):
        _restore(c, ("oy", "zoom"))
    for c in caps:
        _restore(c, ("y", "style"))
    caps = merge_captions(caps)
    title = lay.get("title") or {}
    if "_ins_prev" in title:
        lay["title"] = title["_ins_prev"]
    return ov, caps, lay


def clean_clips(ov):
    """The cut as it is without the inserts of a previous run (splits merged, shifts undone).
    Keyword search and timing must work on this list: apply_project resets to it too."""
    return reset_project(ov, [], {})[0].get("timeline_clips") or []


def is_solo(p):
    return any(it.get("solo") for it in p.get("items") or [])


def hook_over_head(title):
    return title.get("anchor") == "top" and float(title.get("y", 9999)) < 700


def shift_for_face(face):
    """Shift (% of the height) that moves the creator below a card. face = (top, bottom) of the face
    box as fractions of the frame height, None when no face was found."""
    if not face:
        return CARD_OY
    top, bottom = face
    eyes = top + 0.4 * (bottom - top)
    s = max(TARGET_CHIN - bottom, EYES_MIN - eyes)
    return round(min(max(s, 0.0), OY_MAX / 100) * 100, 1)


def pip_crop(face):
    """[x, y, w, h] (fractions of the frame at zoom 1) of the part that shows the creator in the small window:
    head, shoulders and a little air. face = (left, top, right, bottom) or None."""
    l, t, r, b = face or (0.25, 0.28, 0.75, 0.62)
    cx, ratio = (l + r) / 2, PIP["h"] / PIP["w"] * 1080 / 1920      # height per width, in fractions
    w = min(1.0, 2 * min(cx, 1 - cx), max((r - l) * 1.7, (b - t) * 1.62 / ratio))
    h = min(1.0, w * ratio)
    y = min(max(t - 0.30 * (b - t), 0.0), 1.0 - h)
    return [round(v, 4) for v in (cx - w / 2, y, w, h)]


def apply_project(ov, caps, lay, placements, times, card_oy=CARD_OY, face=None):
    """Undo the previous run, then place `placements` (clip indices into timeline_clips;
    times = (cut_start, cut_end) per clip on the cut timeline)."""
    ov, caps, lay = reset_project(ov, caps, lay)
    placed = [p for p in placements if p.get("clips")]
    if not placed:
        return ov, caps, lay
    ov["_ins_state"] = {"had_broll": "broll" in ov}
    ov.setdefault("broll", [])
    clips = ov["timeline_clips"]
    times = list(times)
    # [placement, start, end, clip indices]; a late start drops the clips that end before it
    wins = []
    for p in placed:
        t0, t1 = window_times(p, times)
        wins.append([p, t0, t1, [k for k in p["clips"] if times[k][1] > t0 + 1e-6]])
    # a card that starts inside a clip: split there, so the creator only moves down when the card comes
    for w in sorted(wins, key=lambda w: -w[3][0]):
        k = w[3][0]
        if w[0]["mode"] == "full" or w[1] <= times[k][0] + 1e-6:
            continue
        split_clip(clips, times, k, w[1])
        for other in wins:
            other[3] = [i + 1 if i > k else i for i in other[3]]
        w[3][0] = k + 1
    for p, t0, t1, _ in wins:
        if p["mode"] != "full":
            caps = split_captions(split_captions(caps, t0), t1)
    for p, t0, t1, ks in wins:
        name = "ins-" + "-".join(p["ids"])
        base = {"file": p["file"], "name": name, "auto_insert": True}
        solo = p["mode"] == "focus" and is_solo(p)
        if p["mode"] != "card":
            base["geo"] = dict(FULL_GEO)
        if p["mode"] == "focus" and not solo:
            base["pip"] = dict(PIP, crop=pip_crop(face))
        aligned = abs(times[ks[0]][0] - t0) < 1e-6      # starts with its clip
        if p.get("still") and aligned:
            for k in ks:        # same picture on each sentence: stays put when a clip is trimmed
                ov["broll"].append(dict(base, clip_id=clips[k]["id"]))
        else:
            extra = {} if p.get("still") else {"src_in": p.get("src_in") or 0.0}
            if p.get("speed"):
                extra["speed"] = p["speed"]
            if len(ks) == 1 and aligned:
                ov["broll"].append(dict(base, clip_id=clips[ks[0]]["id"], **extra))
            else:
                ov["broll"].append(dict(base, start=round(t0, 3), end=round(t1, 3), **extra))
        if p["mode"] == "card":
            for k in ks:
                _remember(clips[k], ("oy", "zoom"))
                clips[k]["oy"] = card_oy
                clips[k]["zoom"] = 1.0      # under a card the punch-in only shifts the face
        elif p["mode"] == "focus":
            for k in ks:
                _remember(clips[k], ("oy", "zoom"))
                clips[k]["zoom"] = 1.0      # the small window has its own crop
        for c in caps:
            mid = (float(c.get("start", 0)) + float(c.get("end", 0))) / 2
            if t0 <= mid < t1:
                _remember(c, ("y", "style"))
                c["style"] = dict(c.get("style") or {}, **CAP_OUTLINE)
                if p["mode"] == "card":
                    c["y"] = CARD_CAP_Y
                elif p["mode"] == "focus":
                    c["y"] = SOLO_CAP_Y if solo else FOCUS_CAP_Y
    title = lay.get("title") or {}
    if any(p["mode"] != "full" for p in placed) and title and not hook_over_head(title):
        prev = copy.deepcopy(title)
        lay["title"] = dict(title, **copy.deepcopy(HOOK_STD))
        lay["title"]["_ins_prev"] = prev
    return ov, caps, lay


# --- media ---------------------------------------------------------------------------

def run(cmd):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{Path(str(cmd[0])).name} fehlgeschlagen: {(r.stderr or '')[-600:]}")
    return r


def open_image(path):
    """Upright RGB picture. iPhone HEIC goes through ffmpeg when Pillow cannot read it."""
    from PIL import Image, ImageOps
    try:
        with Image.open(path) as im:
            return ImageOps.exif_transpose(im).convert("RGB")
    except (OSError, ValueError):
        tmp = Path(path).with_name(Path(path).stem + ".decoded.png")
        try:
            run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-frames:v", "1", tmp])
        except RuntimeError:
            raise RuntimeError(f"{Path(path).name}: Bild nicht lesbar, bitte als JPEG senden")
        with Image.open(tmp) as im:
            return im.convert("RGB")


def probe(path, kind):
    """{w, h, duration, hdr} of an insert (upright size)."""
    if kind == "image":
        im = open_image(path)
        return {"w": im.width, "h": im.height, "duration": 0.0, "hdr": False}
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,color_transfer:stream_side_data=rotation:stream_tags=rotate:format=duration",
             "-of", "json", path])
    j = json.loads(r.stdout or "{}")
    s = (j.get("streams") or [{}])[0]
    rot = s.get("tags", {}).get("rotate") or next(
        (sd.get("rotation") for sd in s.get("side_data_list", []) if "rotation" in sd), 0)
    w, h = int(s.get("width") or 0), int(s.get("height") or 0)
    if int(float(rot or 0)) % 180:
        w, h = h, w
    return {"w": w, "h": h, "duration": float(j.get("format", {}).get("duration") or 0),
            "hdr": s.get("color_transfer") in ("arib-std-b67", "smpte2084")}


def hook_bottom(lay):
    """Lowest pixel of the hook artwork, so the card's media starts below it."""
    title = lay.get("title") or {}
    if not title.get("lines") or not hook_over_head(title):
        return 0
    from sf_project import text_bitmap
    box = text_bitmap("title", title, lay).getbbox()
    return box[3] if box and box[3] < CARD_H - 300 else 0


def media_box(lay, mode="card", solo=False):
    top = hook_bottom(lay)
    if mode == "focus":
        return (20, top + 24 if top else 60, CARD_W - 20, SOLO_BOTTOM if solo else FOCUS_BOTTOM)
    return (40, top + 25 if top else 40, CARD_W - 40, CARD_H - 15)


def side_by_side(images, gap=14):
    from PIL import Image
    h = min(im.height for im in images)
    images = [im.resize((round(im.width * h / im.height), h), Image.LANCZOS) for im in images]
    out = Image.new("RGB", (sum(im.width for im in images) + gap * (len(images) - 1), h), BG)
    x = 0
    for im in images:
        out.paste(im, (x, 0))
        x += im.width + gap
    return out


def fit_into(w, h, box):
    bw, bh = box[2] - box[0], box[3] - box[1]
    s = min(bw / w, bh / h)
    pw, ph = int(w * s) // 2 * 2, int(h * s) // 2 * 2
    return box[0] + (bw - pw) // 2, box[1] + (bh - ph) // 2, pw, ph


PILL_H, PILL_PAD, PILL_GAP = 54, 22, 16


def pill_width(label):
    from PIL import ImageFont
    return int(ImageFont.truetype(FONT, 30).getlength(label) + PILL_PAD * 2 + 28) if label else 0


def layout_media(w, h, box, pill_w):
    """(x0, y0, pw, ph, pill_x, pill_bottom) of the media in the card. A wide picture carries the
    pill on its lower left corner (approved look); on an upright one that corner holds its own text
    (e.g. a before/after graphic), so the pill goes centred below it."""
    x0, y0, pw, ph = fit_into(w, h, box)
    if not pill_w:
        return x0, y0, pw, ph, None, None
    if pw >= 0.6 * (box[2] - box[0]):
        return x0, y0, pw, ph, x0 + 22, y0 + ph - 22
    x0, y0, pw, ph = fit_into(w, h, (box[0], box[1], box[2], box[3] - PILL_H - PILL_GAP))
    return x0, y0, pw, ph, x0 + (pw - pill_w) // 2, y0 + ph + PILL_GAP + PILL_H


def draw_pill(img, label, x, y_bottom):
    from PIL import ImageDraw, ImageFont
    f = ImageFont.truetype(FONT, 30)
    d = ImageDraw.Draw(img)
    ph, pad = PILL_H, PILL_PAD
    pw = pill_width(label)
    py = y_bottom - ph
    d.rounded_rectangle([x, py, x + pw, py + ph], radius=ph // 2, fill=INK)
    cx, cy = x + pad + 6, py + ph // 2
    d.polygon([(cx, cy - 8), (cx + 8, cy), (cx, cy + 8), (cx - 8, cy)], fill=GOLD)
    d.text((x + pad + 24, cy), label, font=f, fill=(255, 255, 255), anchor="lm")


def ground(w, h, cx, cy, reach):
    """Dark ground with a soft glow around (cx, cy); a little noise keeps the gradient free of bands."""
    import numpy as np
    from PIL import Image
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    g = np.clip(1 - np.hypot((x - cx) / reach, (y - cy) / reach), 0, 1)
    g = (g * g * (3 - 2 * g))[..., None]
    a = np.array(BG, np.float32) * (1 - g) + np.array(GLOW, np.float32) * g
    a += np.random.default_rng(7).uniform(-.5, .5, (h, w, 1))
    return Image.fromarray(np.clip(a + .5, 0, 255).astype(np.uint8))


def card_layers(x0, y0, pw, ph, height=CARD_H, pip=False):
    """Dark ground with a glow behind the media and a fine edge, and the rounded mask of the media."""
    from PIL import Image, ImageDraw
    card = ground(CARD_W, height, x0 + pw / 2, y0 + ph / 2, 760 if height == CARD_H else 1100)
    d = ImageDraw.Draw(card)
    d.rounded_rectangle([x0 - 2, y0 - 2, x0 + pw + 1, y0 + ph + 1], radius=30, fill=EDGE)
    if pip:                                         # edge of the creator's window, the renderer fills it
        x, y, r = PIP["x"], PIP["y"], PIP["r"]
        d.rounded_rectangle([x - 3, y - 3, x + PIP["w"] + 2, y + PIP["h"] + 2], radius=r + 3, fill=EDGE)
    mask = Image.new("L", (pw, ph), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, pw - 1, ph - 1], radius=28, fill=255)
    return card, mask


def label_of(group):
    return next((str(it.get("label")).strip().upper() for it in group if str(it.get("label") or "").strip()), "")


def tonemap(hdr):
    return ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p," if hdr else "")


def build_media(p, reel_dir, out_dir, lay):
    """Card artwork of one placement; returns (file, still). Cached by content."""
    from PIL import Image
    items = p["items"]
    srcs = [reel_dir / it["file"] for it in items]
    focus, solo = p["mode"] == "focus", is_solo(p)
    box = media_box(lay, p["mode"], solo)
    height, pip = (1920, not solo) if focus else (CARD_H, False)
    label = label_of(items)
    key = hashlib.sha1(json.dumps([[str(s), s.stat().st_size, s.stat().st_mtime] for s in srcs]
                                  + [p["mode"], box, label, 5, [it.get("crop") for it in items]]
                                  + ([solo, PIP] if focus else []),
                                  default=str).encode()).hexdigest()[:12]
    out_dir.mkdir(parents=True, exist_ok=True)
    if p["kind"] == "image":
        out = out_dir / f"{key}.png"
        if not out.exists():
            ims = [open_image(s) for s in srcs]
            im = ims[0] if len(ims) == 1 else side_by_side(ims)
            x0, y0, pw, ph, px, pyb = layout_media(im.width, im.height, box, pill_width(label))
            card, mask = card_layers(x0, y0, pw, ph, height, pip)
            card.paste(im.resize((pw, ph), Image.LANCZOS), (x0, y0), mask)
            if label:
                draw_pill(card, label, px, pyb)
            card.save(out.with_suffix(".tmp.png"))
            os.replace(out.with_suffix(".tmp.png"), out)
        return out, True
    it = items[0]
    out = out_dir / f"{key}.mp4"
    if out.exists():
        return out, False
    tmp = out.with_name(out.stem + ".tmp.mp4")
    if p["mode"] == "full":
        vf = (tonemap(it.get("hdr")) + crop_filter(it) + "scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
              "crop=1080:1920,setsar=1,fps=30")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", srcs[0]]
        if label:
            pill = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
            draw_pill(pill, label, 60, 1500)
            pill_png = out_dir / f"{key}_pill.png"
            pill.save(pill_png)
            cmd += ["-loop", "1", "-i", pill_png, "-filter_complex",
                    f"[0:v]{vf}[v];[v][1:v]overlay=0:0:shortest=1,format=yuv420p[o]", "-map", "[o]"]
        else:
            cmd += ["-vf", vf + ",format=yuv420p"]
    else:
        x0, y0, pw, ph, px, pyb = layout_media(*media_size(it), box, pill_width(label))
        card, mask = card_layers(x0, y0, pw, ph, height, pip)
        top = Image.new("RGBA", (CARD_W, height), (0, 0, 0, 0))
        if label:
            draw_pill(top, label, px, pyb)
        base_png, mask_png, top_png = (out_dir / f"{key}_{n}.png" for n in ("base", "mask", "top"))
        card.save(base_png)
        mask.save(mask_png)
        top.save(top_png)
        vf = (f"[0:v]{tonemap(it.get('hdr'))}{crop_filter(it)}scale={pw}:{ph}:force_original_aspect_ratio=increase:flags=lanczos,"
              f"crop={pw}:{ph},setsar=1,fps=30,format=rgba[m];[2:v]format=gray[a];[m][a]alphamerge[r];"
              f"[1:v][r]overlay={x0}:{y0}:shortest=1[c];[c][3:v]overlay=0:0,format=yuv420p[o]")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", srcs[0], "-loop", "1", "-i", base_png,
               "-loop", "1", "-i", mask_png, "-loop", "1", "-i", top_png,
               "-filter_complex", vf, "-map", "[o]"]
    run(cmd + ["-an", "-t", f"{max(0.1, it['duration']):.3f}", "-c:v", "libx264", "-crf", "16",
               "-preset", "fast", "-pix_fmt", "yuv420p", "-r", "30", tmp])
    os.replace(tmp, out)
    return out, False


def face_box_from_lines(lines):
    """(left, top, right, bottom) of the face as fractions of the frame: median over the frames, biggest
    face per frame. None unless at least two frames show a face."""
    boxes = []
    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        faces, h = j.get("faces") or [], float(j.get("h") or 0)
        if not faces or not h:
            continue
        x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
        w = float(j.get("w") or h * 9 / 16)
        boxes.append((x / w, y / h, (x + fw) / w, (y + fh) / h))
    if len(boxes) < 2:
        return None
    mid = lambda v: sorted(v)[len(v) // 2] if len(v) % 2 else sum(sorted(v)[len(v) // 2 - 1:len(v) // 2 + 1]) / 2
    return tuple(mid([b[k] for b in boxes]) for k in range(4))


def face_span_from_lines(lines):
    """(top, bottom) of the face box."""
    box = face_box_from_lines(lines)
    return (box[1], box[3]) if box else None


def face_span(src, workdir):
    box = face_box(src, workdir)
    return (box[1], box[3]) if box else None


def face_in_frame(box, w, h):
    """The face box of a w x h recording in the 9:16 frame (wide recordings lose their sides)."""
    if not box or not w or not h:
        return box
    k = max(1.0, (w / h) / (1080 / 1920))
    return (min(max((box[0] - .5) * k + .5, 0.0), 1.0), box[1], min(max((box[2] - .5) * k + .5, 0.0), 1.0), box[3])


def face_box(src, workdir):
    """Where the creator's face sits in the recording, from the face detector built into Windows
    (no extra package). Cached per source file; None when unknown (then the approved fixed shift)."""
    src = Path(src) if src else None
    if not src or not src.exists():
        return None
    st = src.stat()
    sig = [str(src), st.st_size, int(st.st_mtime)]
    cache = workdir / "face.json"
    old = load(cache, {})
    if old.get("sig") == sig and "box" in old:
        return tuple(old["box"]) if old["box"] else None
    dur = float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src]).stdout
                or 0)
    fdir = workdir / "inserts" / "face"
    fdir.mkdir(parents=True, exist_ok=True)
    frames = []
    for k in range(5):
        out = fdir / f"f{k}.jpg"
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * (0.15 + 0.175 * k):.2f}", "-i", src,
             "-frames:v", "1", "-vf", "scale=540:-2", out])
        frames.append(str(out))
    try:
        if os.name != "nt":
            raise OSError("no built-in face detector")
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(FACE_PS1), *frames],
                           capture_output=True, text=True, timeout=180)
        box = face_box_from_lines(r.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired):
        box = None
    if not box:
        import face_yunet
        box = face_box_from_lines(face_yunet.lines(frames))
    save(cache, {"sig": sig, "box": list(box) if box else None})
    return box


def video_timing(p, window):
    """Start point and speed of a video insert for a window of `window` seconds."""
    vlen = float(p["items"][0].get("duration") or 0)
    if vlen < window - 0.05:
        return 0.0, "fit"           # a short clip runs a little slower instead of freezing
    if vlen > window + 1.0:
        return round((vlen - window) / 2, 3), None   # a long clip shows its middle part
    return 0.0, None


# --- main ----------------------------------------------------------------------------

def load(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8-sig"))   # a BOM from PowerShell is fine
    except FileNotFoundError:
        return default


def save(p, v):
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def clip_texts(words, clips):
    out = []
    for c in clips:
        ws = [w["text"] for w in words if c["in"] - 0.01 <= float(w["start"]) < c["out"]]
        out.append(" ".join(ws))
    return out


def place(reel_dir, workdir):
    reel_dir, workdir = Path(reel_dir), Path(workdir)
    sys.path.insert(0, str(HERE))
    from sf_audio import timing_plan
    import rerender as rr
    from sf_project import project_lock

    items = (load(reel_dir / "einblendungen.json", {}) or {}).get("items", [])
    words = load(workdir / "words_aai.json", [])
    result = []
    with project_lock(workdir):
        ov = load(workdir / "cockpit_overrides.json", {})
        caps = load(workdir / "captions_sf.json", [])
        lay = load(workdir / "sf_layout.json", {})
        clips = clean_clips(ov)
        if not clips:
            raise SystemExit("[inserts] kein Schnitt im Workdir")
        plan = timing_plan(clips, FPS, rr.load_pause_map(str(workdir)))
        times = [(c["cut_start"], c["cut_end"]) for c in plan]
        durs = [b - a for a, b in times]
        texts = clip_texts(words, clips)
        ready = []
        for it in items:
            try:
                it = dict(it, **probe(reel_dir / it["file"], it["kind"]))
                ready.append(it)
            except (RuntimeError, OSError) as e:
                result.append({"ids": [it["id"]], "kw": it.get("kw", ""), "placed": False, "why": str(e)})
        placements = plan_placements(ready, texts, durs, float(ov.get("speed") or 1.0))
        oy, face = CARD_OY, None
        if any(p["clips"] and p["mode"] == "focus" for p in placements):
            src = load(workdir / "reel.json", {}).get("source")
            face = face_box(src, workdir)
            if face:
                size = probe(src, "video")
                face = face_in_frame(face, size["w"], size["h"])
        if any(p["clips"] and p["mode"] == "card" for p in placements):
            span = face_span(load(workdir / "reel.json", {}).get("source"), workdir)
            oy = shift_for_face(span)
            print(f"[inserts] Kopf {span[0]:.2f}-{span[1]:.2f} der Bildhöhe -> unter Karten {oy:.0f} % nach unten"
                  if span else f"[inserts] kein Gesicht erkannt -> unter Karten {oy:.0f} % nach unten", flush=True)
        # the hook position decides where the card's media starts, so settle it first
        _, _, lay_final = apply_project(ov, caps, lay, [dict(p, file="", still=True) for p in placements], times,
                                        card_oy=oy, face=face)
        for p in placements:
            if not p["clips"]:
                continue
            try:
                f, still = build_media(p, reel_dir, workdir / "inserts", lay_final)
            except (RuntimeError, OSError) as e:
                p["clips"], p["why"] = None, f"Einblendung nicht baubar: {e}"
                continue
            p["file"], p["still"] = str(f), still
            if not still:
                t0, t1 = window_times(p, times)
                p["src_in"], p["speed"] = video_timing(p, t1 - t0)
        ov, caps, lay = apply_project(ov, caps, lay, placements, times, card_oy=oy, face=face)
        save(workdir / "cockpit_overrides.json", ov)
        save(workdir / "captions_sf.json", caps)
        save(workdir / "sf_layout.json", lay)
    for p in placements:
        ks = p["clips"]
        t0, t1 = window_times(p, times) if ks else (None, None)
        result.append({"ids": p["ids"], "kw": p["kw"], "mode": p["mode"], "placed": bool(ks), "why": p["why"],
                       "sentence": texts[ks[0]][:120] if ks else "",
                       "at": round(t0, 2) if ks else None,
                       "until": round(t1, 2) if ks else None})
    save(workdir / "inserts_result.json", result)
    for r in result:
        where = f"{r['at']:.1f}-{r['until']:.1f} s „{r['sentence'][:50]}“" if r["placed"] else r["why"]
        print(f"[inserts] {'+'.join(r['ids'])} ({r['kw']}): {where}", flush=True)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    place(sys.argv[1], sys.argv[2])
