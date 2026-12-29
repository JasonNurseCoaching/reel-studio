"""Collage reel: 2x3 tiles playing at once, texts fly in one after another, then stay. No audio
(music is added in the Instagram app).

  reel_grid.py <reel folder> <work dir>

<reel>/collage.json: title, title_sub (middle), emoji, above, line2, cta [lines], seconds, tiles
<reel>/szenen/: uploaded clips (the newest 6 are used). With fewer than 6, clips repeat from
another start time. Output: <reel>/final.mp4 (1080x1920, 30 fps).
"""
import platform_compat
import emoji_img
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, TW, TH, FPS = 1080, 1920, 540, 640, 30
FLY_S = 0.35
MIN_SCENES = 3
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
FONT = "C:/Windows/Fonts/bahnschrift.ttf"
FALLBACK = str(Path(__file__).resolve().parent.parent / "assets" / "fonts" / "Inter-ExtraBold.ttf")


def font(size):
    try:
        f = ImageFont.truetype(FONT, size)
    except OSError:                    # not on Windows
        return ImageFont.truetype(FALLBACK, size)
    f.set_variation_by_name("SemiBold Condensed")
    return f


def fitted(draw, text, size, max_w):
    f = font(size)
    while draw.textlength(text, font=f) > max_w and size > 30:
        size -= 2
        f = font(size)
    return f


def boxed(img, text, cy, size, dark=False, emoji=""):
    """Headline box: black on white, or white on black. emoji: one colour emoji after the text."""
    d = ImageDraw.Draw(img)
    f = fitted(d, text, size, W - 120 - (size + 18 if emoji else 0))
    tw = d.textlength(text, font=f)
    ef = emoji_img.load(f.size) if emoji else None
    ew = ef.width(emoji) + 18 if ef else 0
    h = int(f.size * 1.45)
    left = (W - tw - ew) / 2
    d.rounded_rectangle([left - 28, cy - h / 2, left + tw + ew + 28, cy + h / 2], 16,
                        fill="black" if dark else "white")
    d.text((left, cy), text, font=f, fill="white" if dark else "black", anchor="lm")
    if ef:
        ef.draw(img, (left + tw + 18, cy - f.size * 0.5), emoji)


def layers(cfg, work):
    """One transparent PNG per text block with the second it flies in: [(png, start), ...].
    Order: hook, middle line (black box), the lines above it, follow CTA."""
    above = cfg.get("above") or []
    blocks = [([(cfg.get("title"), 170)], 76, 0.0, {}),
              ([(cfg.get("title_sub"), 960)], 70, 1.0, {"dark": True, "emoji": cfg.get("emoji", "")}),
              ([(text, 960 - 130 - 104 * (len(above) - 1 - i)) for i, text in enumerate(above)], 64, 2.0, {}),
              ([(text, 1540 + i * 112) for i, text in enumerate(cfg.get("cta") or [])], 64, 5.0, {})]
    out = []
    for i, (rows, size, start, style) in enumerate(blocks):
        rows = [(text, cy) for text, cy in rows if text]
        if not rows:
            continue
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        for text, cy in rows:
            boxed(img, text, cy, size, **style)
        png = work / f"text{i}.png"
        img.save(png)
        out.append((png, start))
    return out


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=color_transfer:format=duration", "-of", "json", str(path)],
                       capture_output=True, text=True, check=True)
    j = json.loads(r.stdout)
    if not j.get("streams"):
        raise SystemExit(f"[grid] {path.name}: kein Videobild")
    return float(j["format"]["duration"]), j["streams"][0].get("color_transfer", "")


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *map(str, args)], check=True)


def tile(src, out, seconds, nth, crop):
    """One 540x640 tile. nth > 0: the clip is used again, start elsewhere.
    crop: [zoom, centre x, centre y], x and y as fractions of the upright frame."""
    dur, transfer = probe(src)
    spare = max(dur - seconds, 0.0)
    if spare:
        start = spare / 2 if nth == 0 else (0.0 if nth % 2 else spare)
    else:
        start = dur / 2 if nth else 0.0
    vf = []
    if transfer in ("arib-std-b67", "smpte2084"):     # iPhone HDR would look washed out
        vf.append(platform_compat.hdr_to_sdr())
    z, cx, cy = crop
    vf += [f"crop=w=iw/{z}:h=iw/{z}*{TH}/{TW}:x='clip(iw*{cx}-ow/2,0,iw-ow)':y='clip(ih*{cy}-oh/2,0,ih-oh)'",
           f"scale={TW}:{TH}", "setsar=1", f"fps={FPS}", "format=yuv420p"]
    ffmpeg("-stream_loop", "-1", "-ss", f"{start:.2f}", "-i", src, "-t", seconds, "-an",
           "-vf", ",".join(vf), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", out)


def build(reel, work):
    cfg = json.loads((reel / "collage.json").read_text(encoding="utf-8"))
    seconds = float(cfg.get("seconds", 35))
    scenes_dir = reel / "szenen"
    scenes = sorted(p for p in scenes_dir.glob("*")
                    if p.suffix.lower() in VIDEO_EXT and not p.name.startswith(".")) if scenes_dir.is_dir() else []
    if cfg.get("pick"):                                # hand-picked file names, tile order
        scenes = [scenes_dir / n for n in cfg["pick"] if (scenes_dir / n) in scenes]
    scenes = scenes[-6:]                               # names start with a running number
    if len(scenes) < MIN_SCENES:
        raise SystemExit(f"[grid] {len(scenes)} Szene(n) da, mindestens {MIN_SCENES} nötig")
    work.mkdir(parents=True, exist_ok=True)
    crops = cfg.get("crops") or []                     # optional, one [zoom, cx, cy] per tile
    tiles = []
    for i in range(6):
        t = work / f"tile{i}.mp4"
        src = scenes[i % len(scenes)]
        nth = sum(scenes[k % len(scenes)] == src for k in range(i))
        print(f"[grid] Kachel {i + 1}/6: {src.name}", flush=True)
        tile(src, t, seconds, nth, crops[i] if i < len(crops) else [1.0, 0.5, 0.5])
        tiles.append(t)
    texts = layers(cfg, work)
    args = []
    for tl in tiles:
        args += ["-i", tl]
    for png, _ in texts:
        args += ["-i", png]
    layout = "|".join(f"{(i % 2) * TW}_{(i // 2) * TH}" for i in range(6))
    graph = "".join(f"[{i}:v]" for i in range(6)) + f"xstack=inputs=6:layout={layout}[g0]"
    for k, (_, start) in enumerate(texts):
        # ease-out slide: x runs from -W to 0 within FLY_S
        x = f"-{W}*pow(1-clip((t-{start})/{FLY_S},0,1),3)"
        graph += f";[g{k}][{6 + k}:v]overlay=x='{x}':y=0:enable='gte(t,{start})'[g{k + 1}]"
    graph += f";[g{len(texts)}]format=yuv420p[v]"
    tmp = work / "grid.tmp.mp4"
    print("[grid] Collage wird gerendert", flush=True)
    ffmpeg(*args, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-filter_complex", graph,
           "-map", "[v]", "-map", f"{6 + len(texts)}:a", "-t", seconds, "-c:v", "libx264", "-preset", "medium",
           "-crf", "18", "-r", FPS, "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", tmp)
    tmp.replace(reel / "final.mp4")
    for t in tiles:
        t.unlink(missing_ok=True)
    print(f"[grid] final.mp4 fertig ({seconds:.0f} s, {len(scenes)} Szenen)")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    build(Path(sys.argv[1]), Path(sys.argv[2]))
