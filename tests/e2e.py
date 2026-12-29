"""End-to-end test: a spoken recording goes in through the MCP server, a finished reel comes out.

  .venv312/bin/python tests/e2e.py        (after setup.py install and setup.py modell)

AssemblyAI is replaced by a local stand-in with the same API, backed by the local speech model. Nothing is
uploaded, no key is needed. Uses its own port and a temporary data folder. macOS and Windows, German voice.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import platform_compat  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="reel-e2e-"))
PORT = "8791"
os.environ.update(REEL_PORT=PORT, REEL_VAULT=str(TMP / "daten"), AAI_KEY="test", PYTHONUTF8="1",
                  REEL_NO_NOTIFY="1", REEL_NO_REVEAL="1")
SCRIPT = ["Die meisten Menschen trinken morgens zu wenig Wasser.",
          "Stell dir abends ein großes Glas neben das Bett.",
          "Folge mir für mehr einfache Tipps im Alltag."]
SPOKEN = [SCRIPT[0], SCRIPT[1], SCRIPT[1], SCRIPT[2]]       # sentence 2 is said twice, one take must go
AUDIO = {}


class FakeAAI(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self, doc):
        raw = json.dumps(doc).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        n = self.headers.get("Content-Length")
        if n is not None:
            data = self.rfile.read(int(n))
        else:                                   # requests may send a file in chunks
            data = b""
            while size := int(self.rfile.readline().strip(), 16):
                data += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
        if self.path.endswith("/upload"):
            AUDIO["path"] = TMP / "upload.wav"
            AUDIO["path"].write_bytes(data)
            return self.answer({"upload_url": "local"})
        self.answer({"id": "1"})

    def do_GET(self):
        from faster_whisper import WhisperModel
        segs, _ = WhisperModel("small", device="cpu", compute_type="int8").transcribe(
            str(AUDIO["path"]), language="de", word_timestamps=True, condition_on_previous_text=False)
        words = [{"text": w.word.strip(), "start": int(w.start * 1000), "end": int(w.end * 1000),
                  "confidence": w.probability} for s in segs for w in s.words]
        self.answer({"status": "completed", "language_code": "de", "words": words})


def ok(text):
    print("OK   ", text, flush=True)


def run(*cmd, **kw):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)
    if r.returncode:
        raise SystemExit(f"FAIL  {cmd[0]}\n{(r.stdout + r.stderr)[-3000:]}")
    return r.stdout.strip()


def ffmpeg(*args):
    return run("ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args)


def recording():
    """A 1080x1920 clip with moving picture and a synthetic German voice."""
    parts = []
    for i, text in enumerate(SPOKEN):
        raw = TMP / (f"s{i}.wav" if platform_compat.IS_WIN else f"s{i}.aiff")
        if platform_compat.IS_WIN:
            run("powershell", "-NoProfile", "-Command",
                "Add-Type -AssemblyName System.Speech;$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                "$s.SelectVoiceByHints('NotSet','NotSet',0,[Globalization.CultureInfo]'de-DE');"
                "$s.SetOutputToWaveFile($env:OUT);$s.Speak($env:TXT);$s.Dispose()", env=dict(os.environ, OUT=str(raw), TXT=text))
        else:
            voices = [v.split("  ")[0].strip() for v in run("say", "-v", "?").splitlines() if "de_DE" in v]
            run("say", "-v", next((v for v in voices if v.startswith("Anna")), voices[0]), "-o", raw, text)
        parts.append(TMP / f"p{i}.wav")
        ffmpeg("-i", raw, "-af", "apad=pad_dur=1.2", "-ar", "48000", "-ac", "1", parts[-1])
    (TMP / "list.txt").write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    ffmpeg("-f", "concat", "-i", TMP / "list.txt", TMP / "voice.wav")
    out = TMP / "aufnahme.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=1080x1920:r=30", "-i", TMP / "voice.wav", "-shortest", "-c:v", "libx264",
           "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", out)
    return out


def info(path):
    doc = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path))
    v = next(s for s in doc["streams"] if s["codec_type"] == "video")
    return v["width"], v["height"], float(doc["format"]["duration"]), any(s["codec_type"] == "audio" for s in doc["streams"])


class MCP:
    def __init__(self):
        self.p = subprocess.Popen([sys.executable, str(ROOT / "reel_mcp.py")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def __call__(self, name, **args):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": name, "arguments": args}}) + "\n")
        self.p.stdin.flush()
        res = json.loads(self.p.stdout.readline())["result"]
        if res.get("isError"):
            raise SystemExit(f"FAIL  {name}: {res['content'][0]['text']}")
        return json.loads(res["content"][0]["text"])

    def wait(self, rid, *states):
        for _ in range(450):
            d = self("reel_details", reel_id=rid)
            if d["state"] in states:
                return d
            if d["state"] == "fehler":
                break
            time.sleep(2)
        for log in (ROOT / "work").glob(f"reel-{rid}/*.log"):
            print(f"--- {log.name}\n{log.read_text(encoding='utf-8', errors='replace')[-3000:]}")
        raise SystemExit(f"FAIL  state {d['state']}: {d.get('msg')}")


def cut_and_export():
    aai = ThreadingHTTPServer(("127.0.0.1", 0), FakeAAI)
    threading.Thread(target=aai.serve_forever, daemon=True).start()
    os.environ["AAI_BASE"] = f"http://127.0.0.1:{aai.server_port}/v2"
    video = recording()
    ok(f"recording {info(video)[2]:.1f} s")
    mcp = MCP()
    try:
        t = time.time()
        mcp("studio_starten")
        ok(f"studio started through the MCP server in {time.time() - t:.0f} s")
        base = f"http://127.0.0.1:{PORT}"
        with urllib.request.urlopen(base + "/api/info") as r:
            studio = json.load(r)
        with urllib.request.urlopen(f"{studio['lan']}/m?k={studio['token']}", timeout=10) as r:
            assert r.status == 200
        ok("phone page answers on the network address")
        rid = mcp("skript_anlegen", titel="Mac Test", saetze=SCRIPT, hook="Trink morgens Wasser 💧", cta="Folge mir")["id"]
        mcp("aufnahme_schneiden", reel_id=rid, video_pfad=str(video))
        t = time.time()
        d = mcp.wait(rid, "fertig")
        assert not d.get("fehlende_saetze"), f"missing sentences: {d['fehlende_saetze']}"
        ok(f"cut finished in {time.time() - t:.0f} s, all sentences found")
        t = time.time()
        final = Path(mcp("exportieren", reel_id=rid)["datei"])
        mcp.wait(rid, "final")
        w, h, dur, sound = info(final)
        assert (w, h) == (1080, 1920) and sound, (w, h, sound)
        raw = info(video)[2]
        assert 5 < dur < raw - 3, f"final {dur:.1f} s of {raw:.1f} s"
        ok(f"export finished in {time.time() - t:.0f} s: {w}x{h}, {dur:.1f} s of {raw:.1f} s, with sound")
        ffmpeg("-ss", "1", "-i", final, "-frames:v", "1", TMP / "final.png")
        assert len(mcp("musik_auflisten")["tracks"]) >= 8
        with_music = Path(mcp("musik_drunterlegen", reel_id=rid)["datei"])
        for _ in range(120):                    # the state stays "final" until the job has started
            if with_music.exists():
                break
            time.sleep(0.5)
        mcp.wait(rid, "final")
        assert info(with_music)[:2] == (1080, 1920) and abs(info(with_music)[2] - dur) < 0.3, info(with_music)
        ok("free music under the finished reel")
        if not platform_compat.IS_WIN or os.environ.get("CI"):    # the editor always uses port 8766
            req = urllib.request.Request(f"{base}/api/reels/{rid}/cockpit", data=b"{}", method="POST")
            with urllib.request.urlopen(req, timeout=60) as r:
                url = json.load(r)["url"]
            with urllib.request.urlopen(url, timeout=20) as r:
                assert r.status == 200
            subprocess.run([sys.executable, str(ROOT / "scripts" / "port_tool.py"), "kill", "8766"], capture_output=True)
            ok("editor opens")
    except BaseException:
        log = ROOT / "work" / "reel_server.log"
        print("--- reel_server.log\n" + (log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.exists() else "none"))
        raise
    finally:
        mcp.p.kill()
        subprocess.run([sys.executable, str(ROOT / "setup.py"), "stop"])


def collage_with_hdr():
    reel = TMP / "collage"
    (reel / "szenen").mkdir(parents=True)
    for i in range(3):                          # tagged like an iPhone HDR clip
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=s=540x960:r=30:d=3,hue=h={i * 90}", "-vf",
               "setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc,format=yuv420p10le",
               "-c:v", "libx265", "-x265-params", "log-level=error", "-color_primaries", "bt2020", "-color_trc",
               "arib-std-b67", "-colorspace", "bt2020nc", reel / "szenen" / f"{i}.mp4")
    (reel / "collage.json").write_text(json.dumps({"title": "Sechs Übungen", "title_sub": "für zu Hause", "emoji": "💪",
                                                   "above": ["ohne Geräte"], "cta": ["Folge mir"], "seconds": 6}), encoding="utf-8")
    run(sys.executable, ROOT / "scripts" / "reel_grid.py", reel, TMP / "collage-work")
    assert info(reel / "final.mp4")[:2] == (1080, 1920)
    ffmpeg("-ss", "5.8", "-i", reel / "final.mp4", "-frames:v", "1", TMP / "collage.png")
    ok("collage from HDR clips, with emoji")


def small_parts():
    import face_yunet
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=540x960", "-frames:v", "1", TMP / "f.jpg")
    assert len(face_yunet.lines([TMP / "f.jpg"])) == 1
    ok("face detection model runs")
    import emoji_img
    assert emoji_img.load(76), "no emoji font"
    ok("emoji font")
    import reel_takes
    if not platform_compat.IS_WIN:              # claude installed by its own installer, bare PATH as in Finder
        exe = TMP / "home/.local/bin/claude"
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        keep = dict(os.environ)
        os.environ.update(HOME=str(TMP / "home"), PATH="/usr/bin:/bin")
        try:
            assert Path(reel_takes.claude_exe()) == exe
        finally:
            os.environ.update(keep)
        ok("claude is found without PATH")


if __name__ == "__main__":
    print("Folder:", TMP, flush=True)
    small_parts()
    collage_with_hdr()
    cut_and_export()
    print("PASS")
    if os.environ.get("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
            f.write(f"E2E={TMP}\n")
