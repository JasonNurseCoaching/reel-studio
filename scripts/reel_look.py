#!/usr/bin/env python3
"""Quality look of a reel (18.12.2026): grading, light and framing for the creator's own footage.

the creator's reels looked orange, flat and small next to the creators he compares himself with. The camera
stays an iPhone 11 Pro, so the edit brings what it can:
  colour   white balance and exposure measured on his face -> one 3D LUT per recording
  light    the picture falls off around the face, so he stands out from the wall
  detail   light denoise before, sharpening after the scaling
  framing  the face fills the frame, the head stays below the hook, bigger hook and captions

Only the recording itself is treated. Pictures and clips of clients are never graded: a before/after
has to stay true. A cut clip with "look": false is left alone (e.g. an interview inside the source).

sf_layout.json: "look": {"v", "lut", "box", "falloff"}; rebuild_sf.py applies it per cut clip.

Usage: reel_look.py check <final.mp4>    contact sheet + numbers for the visual check after an export
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path

import os

import numpy as np

import studio_profil

VERSION = 1
W, H = 1080, 1920
# the creator's skin in the recordings with a correct white balance (24.11., 27.11., 09.12.):
# shares of linear R, G, B, and the lightness (L*) it is brought to
SKIN = np.array([.555, .275, .170])
SKIN_L = float(os.environ.get("REEL_SKIN_L") or studio_profil.P["haut_helligkeit"] or 0) or None
SKIN_RANGE = (40.0, 74.0)
WB = 0.9                    # part of the cast that goes; a rest of lamp light keeps it natural
WALL_WARM = 0.64            # the wall stays at least this warm (blue / red, linear): about 5000 K
GAIN = (0.6, 1.9)           # limits per channel / of the exposure
EXPOSURE = (0.75, 1.7)
CURVE = ([0, .10, .25, .5, .75, 1], [0, .070, .220, .520, .800, .985])     # a soft S
SATURATION = 1.05
FALLOFF = 0.66              # brightness left away from the face (display scale) ...
WALL_COLOUR = 0.68          # ... and colour left there: skin against a calm background
DENOISE, SHARPEN = "hqdn3d=1.2:1.2:4:4", "unsharp=5:5:0.55:5:5:0"

FACE_H, FACE_TIGHT = 0.33, 0.385    # height of the face box, wide and tight shot (was about 0.27)
MAX_ZOOM = 1.45
HOOK = {"size": 68, "line_h": 84, "y": 285, "anchor": "top", "max_w": 1000, "fill": [255, 255, 255],
        "stroke": 5, "stroke_fill": [0, 0, 0], "shadow": 12, "shadow_alpha": 150, "show_s": 100000}
CAPTION = {"size": 62, "stroke": 5, "stroke_color": [0, 0, 0], "shadow": 0}
SKULL = 0.16                # the head reaches this far (of the box height) above the face box
FACE_MAX = 0.52             # a selfie is close enough: hardly any punch-in
CAP_GAP, CAP_LOW, CAP_HIGH = 0.065, 0.64, 0.79
CTA_GAP, CTA_LOW = 108, 1600


# --- colour ------------------------------------------------------------------
def to_linear(x):
    x = np.asarray(x, np.float64)
    return np.where(x > .04045, ((x + .055) / 1.055) ** 2.4, x / 12.92)


def to_display(x):
    x = np.clip(x, 0, None)
    return np.where(x > .0031308, 1.055 * x ** (1 / 2.4) - .055, 12.92 * x)


def lightness(rgb):
    """L* of display RGB (0..1)."""
    y = to_linear(rgb) @ np.array([.2126, .7152, .0722])
    return 116 * np.where(y > .008856, np.cbrt(y), 7.787 * y + 16 / 116) - 16


def balance(skin, wall=None):
    """Gain per linear channel. Only an excess of warm light is taken out: a face that is already as
    neutral as the reference (or fairer than the creator's) keeps its colour. Close to a lamp the face is
    warmer than the room: then the correction stops before the wall turns blue."""
    share = np.asarray(skin, float) / max(1e-6, float(np.sum(skin)))
    if share[2] >= SKIN[2] or share[0] <= SKIN[0]:
        return np.ones(3)
    part = WB
    if wall is not None:
        room = math.log(max(WALL_WARM * wall[0] / max(wall[2], 1e-6), 1.0))
        part = min(WB, room / math.log((SKIN[2] / share[2]) / (SKIN[0] / share[0])))
    g = np.clip((SKIN / share) ** part, *GAIN)
    return g / float((g * share).sum() / share.sum())       # the exposure is a step of its own


def grade(rgb, gain, exposure):
    """Display RGB (0..1, last axis = channels) -> graded display RGB."""
    rgb = np.asarray(rgb, float)
    x = to_linear(rgb) * gain * exposure
    # a clipped lamp has no colour left: it stays white instead of taking on the opposite cast
    w = np.clip((rgb.min(-1, keepdims=True) - .72) / .25, 0, 1)
    w = w * w * (3 - 2 * w)
    x = x * (1 - w) + x.max(-1, keepdims=True) * w
    y = np.interp(np.clip(to_display(x), 0, 1), *CURVE)
    luma = y @ np.array([.2126, .7152, .0722])
    return np.clip(luma[..., None] + (y - luma[..., None]) * SATURATION, 0, 1)


def solve(skin_display, wall=None):
    """(gain, exposure) that bring the median skin to its natural colour and brightness."""
    skin_display = np.asarray(skin_display, float)
    gain = balance(to_linear(skin_display), wall)
    target = SKIN_L or float(np.clip(lightness(grade(skin_display, gain, 1.0)), *SKIN_RANGE))
    lo, hi = EXPOSURE
    for _ in range(30):
        mid = (lo + hi) / 2
        if lightness(grade(skin_display, gain, mid)) < target:
            lo = mid
        else:
            hi = mid
    return gain, (lo + hi) / 2


def write_lut(path, gain, exposure, size=33):
    axis = np.linspace(0, 1, size)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")          # red runs fastest
    out = grade(np.stack([r, g, b], -1).reshape(-1, 3), gain, exposure)
    path.write_text(f"LUT_3D_SIZE {size}\n" + "\n".join("%.6f %.6f %.6f" % tuple(v) for v in out) + "\n",
                    encoding="ascii")


# --- measuring ---------------------------------------------------------------
TO_RGB = "scale=in_color_matrix=bt709:in_range=tv:out_range=pc"


def probe(src):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_transfer",
                        "-of", "csv=p=0", str(src)], capture_output=True, text=True, check=True)
    return (*(int(v) for v in platform_compat.display_size(str(src))), r.stdout.strip().strip(","))


def frame_at(src, t, w, h):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1", "-vf",
                        f"{TO_RGB},scale={w}:{h},format=rgb24", "-f", "rawvideo", "-"], capture_output=True)
    if len(r.stdout) != w * h * 3:
        return None
    return np.frombuffer(r.stdout, np.uint8).reshape(h, w, 3) / 255


def skin_of(frame, box):
    """Median colour of forehead, cheeks and nose; beard, eyes and shadows stay out."""
    h, w = frame.shape[:2]
    l, t, r, b = box
    fw, fh = r - l, b - t
    s = frame[int((t + .12 * fh) * h):int((t + .62 * fh) * h), int((l + .2 * fw) * w):int((r - .2 * fw) * w)].reshape(-1, 3)
    if len(s) < 50:
        return None
    light = lightness(s)
    return np.median(s[light > np.percentile(light, 40)], 0)


def wall_of(frame, box):
    """Median linear colour of the room beside and above the head."""
    h, w = frame.shape[:2]
    l, t, r, b = box
    fw, fh = r - l, b - t
    keep = np.zeros((h, w), bool)
    keep[:int((t + .6 * fh) * h)] = True
    keep[int(max(0, t - .35 * fh) * h):, int(max(0, l - .15 * fw) * w):int((r + .15 * fw) * w)] = False
    s = frame[keep]
    light = lightness(s) if len(s) else s
    s = s[(light > 35) & (light < 94)] if len(s) else s
    return np.median(to_linear(s), 0) if len(s) > 500 else None


def create(src, clips, box, workdir):
    """Measure the recording and write the LUT -> the "look" entry of sf_layout.json, or None."""
    if not box:
        return None
    w, h, transfer = probe(src)
    if transfer in ("arib-std-b67", "smpte2084"):
        return None                                 # HDR: the numbers below are for Rec.709
    used = [c for c in clips if c.get("look") is not False]
    used = used[::max(1, math.ceil(len(used) / 8))]
    fw = 540
    frames = [frame_at(src, (c["in"] + c["out"]) / 2, fw, round(h * fw / w / 2) * 2) for c in used]
    frames = [f for f in frames if f is not None]
    skins = [s for s in (skin_of(f, box) for f in frames) if s is not None]
    walls = [s for s in (wall_of(f, box) for f in frames) if s is not None]
    if not skins:
        return None
    skin = np.median(skins, 0)
    gain, exposure = solve(skin, np.median(walls, 0) if walls else None)
    out = Path(workdir) / "look"
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "new.cube"
    write_lut(tmp, gain, exposure)
    name = hashlib.sha1(tmp.read_bytes()).hexdigest()[:12] + ".cube"
    tmp.replace(out / name)
    return {"v": VERSION, "lut": f"look/{name}", "box": [round(float(v), 4) for v in box], "falloff": FALLOFF,
            "skin": [round(float(v), 3) for v in skin], "gain": [round(float(v), 3) for v in gain],
            "exposure": round(float(exposure), 3)}


# --- light -------------------------------------------------------------------
def view(c, src_w, src_h):
    """(scale x, offset x, scale y, offset y): output pixel -> position in the source (0..1).
    The same geometry as rerender.build_geo_filter."""
    z = float(c.get("zoom") or 1)
    z = z if z > 1.001 else 1.0
    zw, zh = (int(round(W * z / 2) * 2), int(round(H * z / 2) * 2)) if z > 1 else (W, H)
    k = max(zw / src_w, zh / src_h)
    pw, ph = src_w * k, src_h * k
    if z > 1:
        x0 = int((zw - W) * max(0.0, min(1.0, float(c.get("zx", .5)))))
        y0 = int((zh - H) * max(0.0, min(1.0, float(c.get("zy", .4)))))
    else:
        x0, y0 = (pw - W) / 2, (ph - H) / 2
    x0 -= round(W * float(c.get("ox") or 0) / 100)
    y0 -= round(H * float(c.get("oy") or 0) / 100)
    return 1 / pw, x0 / pw, 1 / ph, y0 / ph


def light(look, c, src_w, src_h):
    """Weight of every output pixel: 1 = full light on the face, 0 = background. The light belongs to
    the room, so it moves and grows with the picture when a clip is zoomed or shifted."""
    l, t, r, b = look["box"]
    kx, ox, ky, oy = view(c, src_w, src_h)
    x = (np.arange(W) + .5) * kx + ox
    y = (np.arange(H) + .5) * ky + oy
    fw, fh = r - l, b - t
    d = np.hypot((x[None, :] - (l + r) / 2) / (1.22 * fw), (y[:, None] - (t + b) / 2 - .22 * fh) / (1.26 * fh))
    m = np.clip(1 - (d - .6) / .75, 0, 1)
    return m * m * (3 - 2 * m)


def light_png(look, c, src_w, src_h, workdir):
    import cv2
    a = (light(look, c, src_w, src_h) * 65535 + .5).astype(np.uint16)
    ok, data = cv2.imencode(".png", a)
    path = Path(workdir) / "look" / (hashlib.sha1(a.tobytes()).hexdigest()[:12] + ".png")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data.tobytes())
        tmp.replace(path)
    return path


def lut_filter(look, workdir):
    p = (Path(workdir) / look["lut"]).resolve().as_posix().replace(":", "\\:")
    return f"{TO_RGB},format=gbrp12le,lut3d=file='{p}':interp=tetrahedral"


TO_YUV = "scale=out_color_matrix=bt709:out_range=tv:sws_dither=ed,format={}," \
         "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"


def background(falloff, colour=None):
    """The same picture darker and with less colour, as a channel mixer."""
    colour = WALL_COLOUR if colour is None else float(colour)
    luma = np.array([.2126, .7152, .0722])
    m = falloff * (colour * np.eye(3) + (1 - colour) * np.tile(luma, (3, 1)))
    return "colorchannelmixer=" + ":".join(f"{o}{i}={m[r][k]:.5f}" for r, o in enumerate("rgb") for k, i in enumerate("rgb"))


def chain(look, c, geometry, clip_filters, src_w, src_h, workdir, fps):
    """(extra ffmpeg inputs, filter_complex with the output [o]) of one cut clip."""
    png = light_png(look, c, src_w, src_h, workdir)
    fc = (f"[0:v]{geometry},{DENOISE},{lut_filter(look, workdir)},split[v][w];"
          f"[w]{background(float(look.get('falloff', FALLOFF)), look.get('wall_colour'))}[bg];[1:v]format=gbrp12le[l];[bg][v][l]maskedmerge,"
          f"{TO_YUV.format('yuv420p10le')},{SHARPEN},{TO_YUV.format('yuv420p')}{clip_filters}[o]")
    return ["-loop", "1", "-framerate", str(fps), "-i", str(png)], fc


def active(lay, workdir):
    look = (lay or {}).get("look")
    return look if look and (Path(workdir) / str(look.get("lut"))).is_file() else None


# --- framing -----------------------------------------------------------------
def break_lines(text, measure, width):
    """One line, or two of similar length (a sentence end is the better break), else None."""
    words = text.split()
    if measure(text) <= width:
        return [text]
    best = None
    for k in range(1, len(words)):
        a, b = " ".join(words[:k]), " ".join(words[k:])
        m = max(measure(a), measure(b))
        if m <= width:
            cost = m * (.75 if a[-1] in ".!?:," else 1)
            if best is None or cost < best[0]:
                best = (cost, [a, b])
    return best[1] if best else None


def fit_hook(title, room=None):
    """Size, position and line breaks of the hook: as big as possible in at most two lines and, with
    `room`, ending above that pixel row. -> last pixel row of the text."""
    from PIL import ImageFont
    text = " ".join(title.get("lines") or []).strip()
    if not text:
        return HOOK["y"]
    options = []
    for size in (68, 62, 56, 52):
        font = ImageFont.truetype(title["font"], size) if title.get("font") else ImageFont.load_default(size)
        lines = break_lines(text, font.getlength, HOOK["max_w"])
        if lines:
            for y in (HOOK["y"], 240):              # 240: still inside Instagram's 3:4 preview
                options.append((size, y, lines, y + round(size * 1.235) * len(lines)))
    if not options:
        size, y, lines, end = 52, 240, [text], 240 + 64 * 3     # very long: wrapped by the renderer
    else:
        fits = [o for o in options if room is None or o[3] <= room]
        size, y, lines, end = fits[0] if fits else min(options, key=lambda o: o[3])
    title.update(size=size, line_h=round(size * 1.235), y=y, lines=lines)
    return end


def frame(lay, clips, box, src_w, punch):
    """Bigger hook and captions, the face fills the frame, and the head sits below the hook at the same
    height in the wide and the tight shot. Clips keep their rhythm of wide (1.0) and tight (punch).
    -> warning text or ""."""
    title = lay.get("title") or {}
    lay["title"] = dict(HOOK, **{k: title[k] for k in ("lines", "font") if k in title})
    cap = lay.setdefault("caption", {})
    cap.update(CAPTION)
    if title.get("font"):
        cap["font"] = title["font"]
    l, t, r, b = box
    fh, cx = b - t, (l + r) / 2
    base = min(max(FACE_H / fh, 1.0), MAX_ZOOM, max(1.0, src_w / W / punch))    # never blown up
    if base > 1:
        punch = min(punch, max(1.08, FACE_TIGHT / fh / base))
    else:
        punch = min(punch, max(1.08, FACE_MAX / fh))
        # the head cannot be moved down: the hook makes room instead
    free = fit_hook(lay["title"], None if base > 1 else (t - SKULL * fh * punch) * H) / H
    top = max(t, free + SKULL * fh * base * punch) if base > 1 else t
    warn = ""
    for c in clips:
        z = round(base * (punch if float(c.get("zoom") or 1) > 1.001 else 1.0), 4)
        c["zoom"] = z
        if z > 1.001:
            c["zx"] = round(min(max((cx * z - .5) / (z - 1), 0.0), 1.0), 4)
            c["zy"] = round(min(max((t * z - top) / (z - 1), 0.0), 1.0), 4)
            real = t * z - (z - 1) * c["zy"]
        else:
            real = t
        if real - SKULL * fh * z < free - .02:
            warn = "Hook liegt am Kopf an: beim nächsten Mal mehr Luft über dem Kopf lassen"
    chin = max(t * c["zoom"] - (c["zoom"] - 1) * c.get("zy", 0) + fh * c["zoom"] for c in clips)
    y = min(max(chin + CAP_GAP, CAP_LOW), CAP_HIGH)
    if chin + .025 > y:
        warn = warn or "Gesicht sehr groß: Handy beim nächsten Mal etwas weiter weg"
    cap["y_body"] = cap["y_full"] = int(round(y * H))
    if lay.get("pill"):
        lay["pill"]["y"] = min(max(int(lay["pill"].get("y", 1500)), cap["y_body"] + CTA_GAP), CTA_LOW)
    return warn


def soft_seam(a, b, seconds, fps):
    """Frames over which the last picture of clip a fades into clip b (soft_cuts in sf_layout.json).
    Only between two takes with the same framing: another zoom, or a card, stays a clean hard cut."""
    if not seconds or a is None or abs(float(a["out"]) - float(b["in"])) < .02:
        return 0
    # zx / zy may differ a little: they level out a camera that moved between two recordings
    same = all(abs(float(a.get(k) or d) - float(b.get(k) or d)) < 1e-3 for k, d in (("zoom", 1), ("ox", 0), ("oy", 0)))
    n = round(float(seconds) * fps)
    return n if same and (float(b["out"]) - float(b["in"])) * fps >= 1.6 * n else 0


# --- check -------------------------------------------------------------------
def rate_args(seconds):
    """Upper limit of an export: Instagram and Buffer refuse reels above 300 MB."""
    rate = min(20_000, int(270e6 * 8 / max(seconds, 1) / 1000) - 200)       # kbit/s, the rest is sound
    return ["-maxrate", f"{rate}k", "-bufsize", f"{2 * rate}k"]


def drop_stale_proxy(workdir, lay):
    """A cockpit proxy with the colours of another look goes, so that the studio builds a new one."""
    wd = Path(workdir)
    try:
        old = json.loads((wd / "sf_layout.json").read_text(encoding="utf-8")).get("look") or {}
    except (OSError, ValueError):
        old = {}
    if old.get("lut") == (lay.get("look") or {}).get("lut"):
        return False
    try:
        (wd / "edit_intra_main.mp4").unlink(missing_ok=True)
    except OSError:             # open in the cockpit: only its colours are older
        return False
    return True


def check(video, columns=8):
    """Contact sheet next to the video and its numbers, for the look with the eyes after an export."""
    video = Path(video)
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,bit_rate,avg_frame_rate:format=duration", "-of", "json", str(video)],
                       capture_output=True, text=True, check=True)
    j = json.loads(r.stdout)
    s, dur = j["streams"][0], float(j["format"]["duration"])
    out = video.with_name(video.stem + "_check.jpg")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vf",
                    f"fps={2 * columns / dur:.6f},scale=270:480,tile={columns}x2", "-frames:v", "1", "-q:v", "3", str(out)],
                   check=True)
    return {"sheet": str(out), "size": f"{s['width']}x{s['height']}", "fps": s["avg_frame_rate"],
            "mbit": round(int(s.get("bit_rate") or 0) / 1e6, 1), "seconds": round(dur, 2)}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "check":
        raise SystemExit(__doc__)
    print(json.dumps(check(sys.argv[2]), ensure_ascii=False))
