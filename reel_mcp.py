#!/usr/bin/env python3
"""MCP server for the Reel Studio (stdio, standard library only).

Runs on the same computer as the studio and talks to it over 127.0.0.1. It can create scripts, hand over a
recording, start the cut, correct and export. It cannot delete or publish anything: both stay in the studio.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
URL = f"http://127.0.0.1:{int(os.environ.get('REEL_PORT') or 8770)}"
VIDEO = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
NOT_RUNNING = "Das Studio läuft nicht. Erst studio_starten aufrufen."


def call(method, path, body=None, data=None, length=None, timeout=60):
    headers = {}
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    if length is not None:
        headers["Content-Length"] = str(length)
    req = urllib.request.Request(URL + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except ValueError:
            msg = None
        raise RuntimeError(msg or f"Studio meldet Code {e.code}") from None
    except urllib.error.URLError:
        raise RuntimeError(NOT_RUNNING) from None


def rpath(reel_id, act=""):
    return "/api/reels/" + urllib.parse.quote(str(reel_id), safe="") + act


def brief(r):
    keys = ("id", "title", "state", "msg", "hook", "duration", "hasProxy", "hasFinal")
    out = {k: r.get(k) for k in keys if r.get(k) not in (None, "")}
    if r.get("progress"):
        out["fortschritt"] = r["progress"]
    return out


def studio_status():
    try:
        call("GET", "/api/ping", timeout=5)
    except RuntimeError:
        return {"laeuft": False, "hinweis": NOT_RUNNING}
    return {"laeuft": True, "studio": URL, "reels": len(call("GET", "/api/reels"))}


def studio_starten():
    r = subprocess.run([sys.executable, str(ROOT / "setup.py"), "start"], capture_output=True, text=True,
                       encoding="utf-8", stdin=subprocess.DEVNULL, timeout=150)
    if r.returncode:
        raise RuntimeError((r.stdout + r.stderr).strip()[-400:])
    return {"studio": URL}


def reels_auflisten():
    return [brief(r) for r in call("GET", "/api/reels")[:30]]


def reel_details(reel_id):
    r = call("GET", rpath(reel_id))
    return dict(brief(r), saetze=r.get("sentences"), hooks=r.get("hooks"), cta=r.get("cta"),
                fehlende_saetze=r.get("missing"), notizen=r.get("notes"), korrektur=r.get("fix"))


def skript_anlegen(titel, saetze, hook="", cta=""):
    if not saetze:
        raise RuntimeError("Mindestens ein Satz nötig")
    text = "\n".join(" ".join(str(s).split()) for s in saetze)
    return call("POST", "/api/reels", {"title": titel, "text": text, "hook": hook, "cta": cta})


def skript_schreiben_lassen(thema):
    return dict(call("POST", "/api/generate", {"topic": thema}), hinweis="Dauert meist 3 bis 8 Minuten.")


def aufnahme_schneiden(reel_id, video_pfad):
    p = Path(video_pfad).expanduser()
    if p.suffix.lower() not in VIDEO or not p.is_file():
        raise RuntimeError(f"Kein Video gefunden: {p}")
    with open(p, "rb") as f:
        res = call("PUT", rpath(reel_id, "/raw?name=" + urllib.parse.quote(p.name)), data=f,
                   length=p.stat().st_size, timeout=1800)
    return dict(res, hinweis="Der Schnitt läuft. Stand mit reel_details abfragen.")


def neu_schneiden(reel_id):
    return call("POST", rpath(reel_id, "/build"), {})


def korrigieren(reel_id, text):
    return dict(call("POST", rpath(reel_id, "/fix"), {"text": text}), hinweis="Stand mit reel_details abfragen.")


def exportieren(reel_id):
    folder = Path(call("GET", "/api/info")["reels"]) / str(reel_id)
    return dict(call("POST", rpath(reel_id, "/export"), {}), datei=str(folder / "final.mp4"),
                hinweis="Fertig, sobald der Status final ist.")


def musik_auflisten():
    return call("GET", "/api/music")


def musik_drunterlegen(reel_id, titel="auto", lautstaerke="mittel"):
    folder = Path(call("GET", "/api/info")["reels"]) / str(reel_id)
    res = call("POST", rpath(reel_id, "/music"), {"track": "" if titel == "keine" else titel, "level": lautstaerke})
    if titel == "keine":
        return dict(res, datei=str(folder / "final.mp4"))
    return dict(res, datei=str(folder / "final_musik.mp4"), hinweis="Fertig, sobald der Status final ist.")


S = {"type": "string"}
RID = dict(S, description="ID aus reels_auflisten")
TOOLS = {f.__name__: (f, d, p, r) for f, d, p, r in (
    (studio_status, "Prüft, ob das Reel Studio läuft.", {}, []),
    (studio_starten, "Startet das Reel Studio im Hintergrund.", {}, []),
    (reels_auflisten, "Listet die neuesten 30 Reels mit Status.", {}, []),
    (reel_details, "Skript, Status, Fortschritt und fehlende Sätze eines Reels.", {"reel_id": RID}, ["reel_id"]),
    (skript_anlegen, "Legt ein Reel mit fertigem Skript an, ein Eintrag pro Satz (so zeigt ihn der Teleprompter).",
     {"titel": S, "saetze": {"type": "array", "items": S}, "hook": dict(S, description="Text im Bild, max. 8 Wörter"),
      "cta": S}, ["titel", "saetze"]),
    (skript_schreiben_lassen, "Lässt den reel-skripter ein Skript mit drei Hooks und Caption schreiben.",
     {"thema": S}, ["thema"]),
    (aufnahme_schneiden, "Übergibt eine Videodatei von diesem Computer an ein Reel und startet den Schnitt. "
     "Der Ton geht zur Transkription an AssemblyAI.", {"reel_id": RID, "video_pfad": S}, ["reel_id", "video_pfad"]),
    (neu_schneiden, "Schneidet die vorhandene Aufnahme neu. Bisherige Korrekturen gehen verloren.",
     {"reel_id": RID}, ["reel_id"]),
    (korrigieren, "Setzt eine Korrektur in normaler Sprache um, z. B. 'Nimm den Satz mit der Waage raus'.",
     {"reel_id": RID, "text": S}, ["reel_id", "text"]),
    (exportieren, "Rendert das fertige Video (1080 x 1920).", {"reel_id": RID}, ["reel_id"]),
    (musik_auflisten, "Listet die mitgelieferte lizenzfreie Musik (CC0) mit Stimmung.", {}, []),
    (musik_drunterlegen, "Legt lizenzfreie Musik unter ein exportiertes Reel. Die Stimme bleibt gleich laut.",
     {"reel_id": RID, "titel": dict(S, description="id aus musik_auflisten, 'auto' für einen passenden Titel, 'keine' zum Entfernen"),
      "lautstaerke": dict(S, enum=["leise", "mittel", "laut"])}, ["reel_id"]),
)}


def handle(m):
    method, params = m.get("method"), m.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "reel-studio", "version": "1.0.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r}}
                          for n, (_, d, p, r) in TOOLS.items()]}
    if method == "tools/call":
        entry = TOOLS.get(params.get("name"))
        if not entry:
            return {"content": [{"type": "text", "text": "Unbekanntes Werkzeug"}], "isError": True}
        try:
            res = entry[0](**(params.get("arguments") or {}))
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=1)}]}
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Fehler: {e}"}], "isError": True}
    return None


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    for raw in sys.stdin:
        try:
            m = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(m, dict) or "id" not in m or "method" not in m:
            continue                                            # notifications need no answer
        res = handle(m)
        answer = {"jsonrpc": "2.0", "id": m["id"]}
        answer.update({"result": res} if res is not None else
                      {"error": {"code": -32601, "message": f"unknown method {m['method']}"}})
        print(json.dumps(answer, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
