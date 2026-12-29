"""Who uses this studio: name, call to action, audience, colour. Read once from <data>/studio-profil.json.

Texts in the code carry the markers §NAME§, §STICHWORT§, §CTA§ and §ZIELGRUPPE§; fill() puts the profile in.
"""
import html
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VAULT = Path(os.environ.get("REEL_VAULT") or ROOT / "daten")
DEFAULT = {"name": "Creator", "instagram": "", "stichwort": "INFO", "cta": "",
           "zielgruppe": "deine Zielgruppe", "zielgruppen_woerter": [], "akzentfarbe": "#dcaf0a",
           "haut_helligkeit": None}


def load():
    try:
        data = json.loads((VAULT / "studio-profil.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    p = dict(DEFAULT, **{k: v for k, v in data.items() if k in DEFAULT and v not in (None, "")})
    p["stichwort"] = str(p["stichwort"]).strip().upper()
    p["cta"] = p["cta"] or f"Kommentiere {p['stichwort']}"
    return p


P = load()


def fill(text, escape=lambda s: s):
    name = str(P["name"])
    genitive = name + ("’" if name[-1:].lower() in "sxzß" else "s")
    for mark, value in (("§NAME§s", genitive), ("§NAME§", name), ("§STICHWORT§", P["stichwort"]),
                        ("§CTA§", P["cta"]), ("§ZIELGRUPPE§", P["zielgruppe"])):
        text = text.replace(mark, escape(str(value)))
    return text


def fill_html(text):
    # the markers also sit inside JavaScript strings: no quotes, backslashes, backticks or ${ may get through
    return fill(text, lambda s: html.escape(re.sub(r"[\\`$\r\n]", "", s), quote=True))


def accent():
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(P["akzentfarbe"]).strip())
    return [int((m.group(1) if m else "dcaf0a")[i:i + 2], 16) for i in (0, 2, 4)]


def audience():
    """Words that show whom a reel is for; None as long as the profile names none."""
    words = [re.escape(str(w).strip()) for w in P["zielgruppen_woerter"] if str(w).strip()]
    return re.compile("(?i)" + "|".join(words)) if words else None
