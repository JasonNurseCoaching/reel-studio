"""Shared Shortform settings, revisions and deterministic text artwork."""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
from contextlib import contextmanager
from copy import deepcopy
from platform_compat import lock_file, unlock_file
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import uuid

from PIL import Image, ImageDraw, ImageFont
import caption_style

DEFAULT_LAYOUT = {
    "video_yoff": 0,
    "card": {"w": 1316, "h": 740, "x": -118, "y": 0},
    "title": {}, "pill": {}, "hook": {},
    "audio": {"mode": "peak", "target_peak_db": -1.5},
    "caption": {"y_body": 787, "y_full": 1205},
}
_LOCK = threading.RLock()
_DEFAULT_FONT = str(Path(__file__).resolve().parent.parent / "assets" / "fonts" / "Inter-Bold.ttf")


def _wrap(draw, lines, font, max_w):
    """Greedy word wrap so a long hook never runs off the frame."""
    out = []
    for line in lines:
        cur = ""
        for word in str(line).split():
            test = (cur + " " + word).strip()
            if cur and draw.textlength(test, font=font) > max_w:
                out.append(cur)
                cur = word
            else:
                cur = test
        if cur:
            out.append(cur)
    return out


class RevisionConflict(Exception):
    """The browser is editing an older project revision."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def read_json(path, fallback):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return deepcopy(fallback)


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


@contextmanager
def project_lock(workdir):
    with _LOCK:
        path = Path(workdir) / ".sf-settings.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            lock_file(stream)
            try:
                yield
            finally:
                unlock_file(stream)


def resolve_layout(layout):
    out = deepcopy(DEFAULT_LAYOUT)
    for key, value in (layout or {}).items():
        if key in {"card", "audio", "caption"} and isinstance(value, dict):
            out[key].update(deepcopy(value))
        else:
            out[key] = deepcopy(value)
    return out


def _load(workdir):
    root = Path(workdir)
    value = {
        "overrides": read_json(root / "cockpit_overrides.json", {}),
        "layout": resolve_layout(read_json(root / "sf_layout.json", {})),
        "captions": read_json(root / "captions_sf.json", []),
    }
    value["revision"] = digest(value)
    return value


def load_settings(workdir):
    with project_lock(workdir):
        return _load(workdir)


def save_settings(workdir, payload):
    """Save all editable layers before acknowledging a single revision."""
    root = Path(workdir)
    with project_lock(root):
        current = _load(root)
        expected = payload.get("revision")
        if expected and expected != current["revision"]:
            atomic_json(root / "backups" / ("sf-conflict-" + uuid.uuid4().hex + ".json"), payload)
            raise RevisionConflict("Dieser Projektstand wurde zwischenzeitlich geändert. Bitte neu laden.")
        ovr = deepcopy(current["overrides"])
        incoming = payload.get("overrides")
        if isinstance(incoming, dict):
            ovr.update(incoming)
            ovr.pop("base_mtime", None)
        caps = payload.get("captions", current["captions"])
        if not isinstance(caps, list):
            raise ValueError("captions must be a list")
        layout = resolve_layout(payload.get("layout", current["layout"]))
        next_value = {"overrides": ovr, "layout": layout, "captions": caps}
        if digest(next_value) != current["revision"]:
            stamp = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            atomic_json(root / "backups" / "sf_settings" / (stamp + ".json"), current)
            # Keep a write-ahead transaction for recovery after a process interruption.
            atomic_json(root / ".sf-settings-transaction.json", next_value)
            atomic_json(root / "cockpit_overrides.json", ovr)
            atomic_json(root / "captions_sf.json", caps)
            atomic_json(root / "sf_layout.json", layout)
            atomic_json(root / ".sf-settings-transaction.json", {"committed": digest(next_value)})
        result = _load(root)
        overrides_path = root / "cockpit_overrides.json"
        result["mtime"] = overrides_path.stat().st_mtime if overrides_path.exists() else None
        return result


def recover_settings(workdir):
    """Finish only our own interrupted save; never rewrite ordinary legacy edits."""
    root = Path(workdir)
    with project_lock(root):
        pending = read_json(root / ".sf-settings-transaction.json", {})
        if all(k in pending for k in ("overrides", "layout", "captions")):
            atomic_json(root / "cockpit_overrides.json", pending["overrides"])
            atomic_json(root / "sf_layout.json", pending["layout"])
            atomic_json(root / "captions_sf.json", pending["captions"])
            atomic_json(root / ".sf-settings-transaction.json", {"committed": digest(pending)})


def init_project(workdir):
    """Create a text-free Shortform layout without copying another project."""
    root = Path(workdir)
    with project_lock(root):
        if not (root / "sf_layout.json").exists():
            atomic_json(root / "sf_layout.json", DEFAULT_LAYOUT)
        if not (root / "captions_sf.json").exists():
            atomic_json(root / "captions_sf.json", [])
        if not (root / "cockpit_overrides.json").exists():
            atomic_json(root / "cockpit_overrides.json", {})
        overrides = read_json(root / "cockpit_overrides.json", {})
        segments = read_json(root / "segments_v5_repaired.json", {}).get("segments", [])
        # Seed a genuinely new project once. Existing edits, including an
        # explicitly empty timeline, always remain authoritative.
        if not overrides and segments:
            overrides["timeline_clips"] = [
                {"id": str(segment.get("first_id", index)),
                 "in": float(segment["in"]), "out": float(segment["out"]),
                 "gain": 0, "sat": 5, "exp": -5}
                for index, segment in enumerate(segments)
            ]
            atomic_json(root / "cockpit_overrides.json", overrides)
    return load_settings(root)


def legacy_layers(layout, clips):
    duration = sum(max(0, float(c["out"]) - float(c["in"])) for c in clips)
    hook_end = max(0, float(clips[0]["out"]) - float(clips[0]["in"])) if clips else 0
    out = []
    for kind in ("title", "pill"):
        layer = (layout or {}).get(kind) or {}
        if (layer.get("lines") if kind == "title" else layer.get("text")):
            start = 0 if kind == "title" else max(0, duration - float(layer.get("from_end_s", 2.34)))
            end = min(duration, float(layer.get("show_s", 2.33))) if kind == "title" else duration
            out.append({"id": "layout-" + kind, "kind": kind, "start": start, "end": end, "layer": layer})
    for kind, layer in ((layout or {}).get("hook") or {}).items():
        if isinstance(layer, dict) and layer.get("file"):
            out.append({"id": "layout-hook-" + kind, "kind": "hook", "key": kind,
                        "start": 0, "end": hook_end, "layer": layer})
    return out


_EMOJI_FONTS = ("C:/Windows/Fonts/seguiemj.ttf", "/System/Library/Fonts/Apple Color Emoji.ttc",
                "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")


def _is_emoji(ch):
    o = ord(ch)
    return o >= 0x1F000 or 0x2600 <= o <= 0x27BF or o in (0xFE0F, 0x200D)


def _runs(line):
    """Split a line into (is_emoji, text) runs."""
    out = []
    for ch in line:
        e = _is_emoji(ch)
        if out and out[-1][0] == e:
            out[-1][1] += ch
        else:
            out.append([e, ch])
    return out


def _emoji_font(size):
    for p in _EMOJI_FONTS:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return None


def _draw_boxed_lines(image, lines, font, y, line_h, box, fill):
    draw = ImageDraw.Draw(image)
    width = image.width
    efont = _emoji_font(font.size)
    pad_x, pad_y = int(box.get("pad_x", 26)), int(box.get("pad_y", 12))
    radius = int(box.get("radius", 16))
    bg = tuple(box.get("bg", [255, 255, 255])) + (255,)
    asc, desc = font.getmetrics()
    for line in lines:
        runs = _runs(line)
        widths = [draw.textlength(t, font=(efont if e and efont else font)) for e, t in runs]
        tw = sum(widths)
        x = (width - tw) / 2
        draw.rounded_rectangle([x - pad_x, y - pad_y, x + tw + pad_x, y + asc + desc + pad_y],
                               radius=radius, fill=bg)
        for (e, t), w in zip(runs, widths):
            if e and efont:
                draw.text((x, y + (asc + desc - font.size) / 2), t, font=efont, embedded_color=True)
            else:
                draw.text((x, y), t, font=font, fill=fill)
            x += w
        y += line_h


def text_bitmap(kind, layer, layout=None):
    """The exact full-size transparent artwork used by preview and export."""
    width, height = 1080, 1920
    layout = resolve_layout(layout)
    if kind == "caption":
        style = caption_style.load_style(layout)
        style.update(layer.get("style") or {})
        x = round(float(layer.get("x", .5)) * width)
        y = round(float(layer.get("y", 1205 / height)) * height)
        return caption_style.draw_caption(width, height, str(layer.get("text", "")).split(),
                                         int(layer.get("hot_idx", -1)), int(layer.get("size", 62)),
                                         style, x, y)
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    font_path = layer.get("font") or _DEFAULT_FONT
    if not os.path.exists(font_path):
        font_path = _DEFAULT_FONT
    font = ImageFont.truetype(font_path, int(layer.get("size", 69 if kind == "title" else 66)))
    if kind == "title":
        # Colours/shadow are optional (reel style 10.11.: white text, soft dark
        # shadow). Without them the original black-on-white-stroke look stays.
        fill = tuple(layer.get("fill", [0, 0, 0])) + (255,)
        stroke_fill = tuple(layer.get("stroke_fill", [255, 255, 255])) + (255,)
        stroke = int(layer.get("stroke", 8))
        shadow = int(layer.get("shadow", 0))
        lines = list(layer.get("lines", []))
        max_w = int(layer.get("max_w", 0))
        if max_w:
            lines = _wrap(draw, lines, font, max_w)
        y = int(layer.get("y", 268))
        if layer.get("anchor") == "center":
            y -= int(layer.get("line_h", 93)) * len(lines) // 2
        box = layer.get("box")
        if box:
            # Instagram text style: one white rounded box per line, black text,
            # colour emoji from the system emoji font
            _draw_boxed_lines(image, lines, font, y, int(layer.get("line_h", 93)), box, fill)
            lines = []
        line_fills = layer.get("line_fills") or []    # optional colour per line, null = fill
        line_sizes, line_hs = layer.get("line_sizes") or [], layer.get("line_hs") or []    # same for size/advance
        base_font = font
        for i, line in enumerate(lines):
            font = ImageFont.truetype(font_path, int(line_sizes[i])) if i < len(line_sizes) and line_sizes[i] else base_font
            own = line_fills[i] if i < len(line_fills) else None
            tw = draw.textlength(line, font=font)
            x = (width - tw) / 2
            if shadow:
                shade = Image.new("RGBA", (width, height), (0, 0, 0, 0))
                ImageDraw.Draw(shade).text((x + shadow * .3, y + shadow * .6), line, font=font,
                                           fill=(0, 0, 0, int(layer.get("shadow_alpha", 170))),
                                           stroke_width=stroke, stroke_fill=(0, 0, 0, int(layer.get("shadow_alpha", 170))))
                from PIL import ImageFilter
                image.alpha_composite(shade.filter(ImageFilter.GaussianBlur(shadow)))
                draw = ImageDraw.Draw(image)
            draw.text((x, y), line, font=font, fill=tuple(own) + (255,) if own else fill,
                      stroke_width=stroke, stroke_fill=stroke_fill)
            y += int(line_hs[i] if i < len(line_hs) and line_hs[i] else layer.get("line_h", 93))
    elif kind == "pill":
        txt = layer.get("text", "")
        if txt:
            tw = draw.textlength(txt, font=font)
            asc, desc = font.getmetrics()
            cx, cy = width / 2, int(layer.get("y", 300))
            draw.rounded_rectangle([cx-tw/2-46, cy-(asc+desc)/2-26,
                                    cx+tw/2+46, cy+(asc+desc)/2+26], radius=30,
                                   fill=tuple(layer.get("bg", [255, 255, 255])) + (255,))
            draw.text((cx-tw/2, cy-(asc+desc)/2), txt, font=font,
                      fill=tuple(layer.get("fg", [0, 0, 0])) + (255,))
    else:
        raise ValueError("Unknown text layer")
    return image


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 3 or sys.argv[1] != "--init":
        raise SystemExit("Usage: sf_project.py --init WORKDIR")
    print(json.dumps(init_project(sys.argv[2]), ensure_ascii=False))
