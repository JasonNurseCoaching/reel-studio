#!/usr/bin/env python3
"""Reel Studio setup. Runs with any Python 3.9+, uses only the standard library.

  setup.py check      what is there, what is missing (changes nothing)
  setup.py ffmpeg     only for Intel Macs: loads ffmpeg into this folder
  setup.py install    Python environment + packages, data folder, .env (all inside this folder)
  setup.py modell     speech model for spoken corrections (about 500 MB, once)
  setup.py key        tests the AssemblyAI key from .env
  setup.py start      starts the studio in the background (http://127.0.0.1:8770)
  setup.py stop       stops it
  setup.py test       checks the finished installation
  setup.py mcp        prints the command that connects the MCP server to Claude Code
"""
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WIN = os.name == "nt"
PY = ROOT / ".venv312" / ("Scripts/python.exe" if WIN else "bin/python")
DATA = Path(os.environ.get("REEL_VAULT") or ROOT / "daten")
PORT = int(os.environ.get("REEL_PORT") or 8770)
URL = f"http://127.0.0.1:{PORT}"
BAD = []

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def line(ok, text, fix=""):
    print(("OK      " if ok else "FEHLT   ") + text + (f"\n        -> {fix}" if fix and not ok else ""), flush=True)
    if not ok:
        BAD.append(text)
    return ok


def out(*cmd):
    try:
        r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=60)
        return r.stdout.strip() or r.stderr.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def python312():
    found = ([["py", "-3.12"]] if WIN else []) + [["python3.12"], ["/opt/homebrew/bin/python3.12"], ["/usr/local/bin/python3.12"],
                                              ["python3"], ["python"]]
    if sys.version_info[:2] == (3, 12):
        found.insert(0, [sys.executable])
    for cmd in found:
        if out(*cmd, "-c", "import sys; print('%d.%d' % sys.version_info[:2])") == "3.12":
            return cmd
    return None


def tool(name):
    """ffmpeg may be installed but not yet on the PATH of an old terminal: ask the studio's own search."""
    if shutil.which(name):
        return shutil.which(name)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import platform_compat  # noqa: F401  (extends PATH)
    except Exception:
        return None
    return shutil.which(name)


def intel_mac():
    # asked this way because Python itself may run in Intel mode on Apple Silicon
    return sys.platform == "darwin" and out("sysctl", "-n", "hw.optional.arm64") != "1"


def ffmpeg():
    if not intel_mac():
        sys.exit("Nur für Intel-Macs. Sonst: setup.py check zeigt den Befehl.")
    folder = ROOT / "tools"
    folder.mkdir(exist_ok=True)
    for name in ("ffmpeg", "ffprobe"):     # evermeet.cx is the Mac source linked on ffmpeg.org
        info = json.loads(out("curl", "-sfL", f"https://evermeet.cx/ffmpeg/info/{name}/release") or "{}")
        url = info.get("download", {}).get("zip", {}).get("url", "")
        if not url.startswith("https://evermeet.cx/"):
            sys.exit(f"{name}: Download nicht gefunden. Von Hand: https://evermeet.cx/ffmpeg/, Programm nach {folder} legen.")
        print(f"{name} {info['version']} wird geladen ...", flush=True)
        subprocess.run(["curl", "-sfL", "-o", str(folder / f"{name}.zip"), url], check=True)
        subprocess.run(["unzip", "-oq", str(folder / f"{name}.zip"), name, "-d", str(folder)], check=True)
        (folder / f"{name}.zip").unlink()
        (folder / name).chmod(0o755)
    line(bool(tool("ffmpeg") and out(folder / "ffmpeg", "-version")), "ffmpeg läuft")


def check():
    line(True, f"System: {sys.platform}")
    py_fix, ff_fix = "brew install python@3.12", "brew install ffmpeg"
    if WIN:
        py_fix, ff_fix = "winget install -e --id Python.Python.3.12", "winget install -e --id Gyan.FFmpeg (danach neues Terminal)"
    if sys.platform == "darwin":
        ver = platform.mac_ver()[0]
        line(int(ver.split(".")[0]) >= 14, f"macOS {ver} (mindestens 14)", "Systemeinstellungen > Allgemein > Softwareupdate")
        if intel_mac():                    # Homebrew has no ready-made programs for Intel any more and compiles for hours
            py_fix, ff_fix = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-macos11.pkg", "setup.py ffmpeg"
        else:
            line(any(map(os.path.exists, ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"))), "Homebrew", "https://brew.sh")
    line(bool(python312()), "Python 3.12", py_fix)
    line(bool(tool("ffmpeg") and tool("ffprobe")), "ffmpeg und ffprobe", ff_fix)
    claude = shutil.which("claude") or (Path.home() / ".local/bin" / ("claude.exe" if WIN else "claude"))
    line(Path(claude).exists(), "Claude Code (Befehl claude)", "https://claude.com/claude-code")
    free = shutil.disk_usage(ROOT).free / 1e9
    line(free > 10, f"Freier Speicher: {free:.0f} GB (mindestens 10)")
    line(not WIN or len(str(ROOT)) <= 90, "Ordnerpfad kurz genug für Windows", "Ordner z. B. nach C:\\reel-studio legen")
    line(" " not in str(ROOT) or WIN, "Ordnerpfad ohne Leerzeichen", "Ordner an einen Pfad ohne Leerzeichen legen")


def install():
    cmd = python312()
    if not cmd:
        sys.exit("Python 3.12 fehlt. Erst installieren: setup.py check zeigt den Befehl.")
    if not PY.exists():
        print("Python-Umgebung wird angelegt ...", flush=True)
        subprocess.run([*cmd, "-m", "venv", str(ROOT / ".venv312")], check=True)
    print("Pakete werden geladen (2 bis 5 Minuten) ...", flush=True)
    subprocess.run([str(PY), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                    str(ROOT / "requirements.txt")], check=True)
    for src in (ROOT / "daten-vorlage").rglob("*"):      # never overwrites what the user has written
        dst = DATA / src.relative_to(ROOT / "daten-vorlage")
        if src.is_file() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    if not (ROOT / ".env").exists():
        shutil.copy2(ROOT / ".env.example", ROOT / ".env")
    print(f"Fertig. Daten: {DATA}\nProfil: {DATA / 'studio-profil.json'}\nStimme: {DATA / 'stimme.md'}\n"
          f"Schlüssel: {ROOT / '.env'}")


def modell():
    print("Sprachmodell wird geladen (einmalig, etwa 500 MB) ...", flush=True)
    subprocess.run([str(PY), "-c", "from faster_whisper import WhisperModel as W; "
                    "W('small', device='cpu', compute_type='int8'); print('Sprachmodell bereit')"], check=True)


def env_value(key):
    try:
        m = re.search(rf"^{key}[ \t]*=[ \t]*(.*)$", (ROOT / ".env").read_text(encoding="utf-8-sig"), re.M)
    except OSError:
        return ""
    return m.group(1).strip().strip("\"'") if m else ""


def key():
    k = env_value("AAI_KEY")
    if not line(bool(k), "AssemblyAI-Schlüssel eingetragen", f"AAI_KEY=... in {ROOT / '.env'} eintragen"):
        return
    req = urllib.request.Request("https://api.assemblyai.com/v2/transcript?limit=1", headers={"authorization": k})
    try:
        # Python from python.org has no certificates on a Mac: use the ones that came with the packages
        ca = next((ROOT / ".venv312").rglob("certifi/cacert.pem"), None)
        ctx = ssl.create_default_context(cafile=str(ca) if ca else None)
        urllib.request.urlopen(req, timeout=20, context=ctx).close()
        line(True, "AssemblyAI nimmt den Schlüssel an")
    except urllib.error.HTTPError as e:
        line(False, f"AssemblyAI lehnt den Schlüssel ab (Code {e.code})", "Schlüssel im Dashboard neu kopieren")
    except OSError as e:
        line(False, f"AssemblyAI nicht erreichbar: {e}")


def ping():
    try:
        return json.load(urllib.request.urlopen(URL + "/api/ping", timeout=3))
    except (OSError, ValueError):
        return None


def mine():
    """The studio on this port, but only if it runs from this folder."""
    try:
        info = json.load(urllib.request.urlopen(URL + "/api/info", timeout=3))
        return Path(info["reels"]).resolve() == (DATA / "content" / "reels").resolve()
    except (OSError, ValueError, KeyError):
        return False


def start():
    if ping():
        print(f"Läuft schon: {URL}" if mine() else
              f"Port {PORT} gehört einem anderen Reel Studio. Mit REEL_PORT einen anderen Port wählen.")
        return mine()
    subprocess.run([str(PY), str(ROOT / "scripts" / "reel_server.py"), "--port", str(PORT), "--detach"], check=True,
                   env=dict(os.environ, REEL_VAULT=str(DATA), PYTHONUTF8="1"),
                   creationflags=0x08000000 if WIN else 0)
    end = time.time() + 120               # the very first start on a Mac can be slow
    while time.time() < end:
        if ping():
            print(f"Studio läuft: {URL}")
            return True
        time.sleep(0.5)
    print(f"Das Studio startet nicht. Protokoll: {ROOT / 'work' / 'reel_server.log'}")
    return False


def stop():
    p = ping()
    if not p or not mine():
        print("Hier läuft kein Studio aus diesem Ordner.")
        return
    os.kill(p["pid"], 15)
    print("Studio gestoppt.")


def test():
    if not line(PY.exists(), "Python-Umgebung", "setup.py install"):
        return
    mods = "numpy,soundfile,requests,rapidfuzz,faster_whisper,PIL,cv2" + (",winpty" if WIN else "")
    r = subprocess.run([str(PY), "-c", f"import {mods}"], capture_output=True, text=True)
    line(r.returncode == 0, "Alle Pakete ladbar", (r.stderr or "").strip()[-300:])
    line(bool(tool("ffmpeg")), "ffmpeg", "setup.py check")
    prof = {}
    try:
        prof = json.loads((DATA / "studio-profil.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        line(False, f"studio-profil.json lesbar: {e}")
    line(prof.get("name") not in (None, "", "Creator"), "Profil ausgefüllt", str(DATA / "studio-profil.json"))
    line((DATA / ".claude/agents/reel-skripter.md").exists(), "Skript-Agent vorhanden", "setup.py install")
    key()
    line(start(), "Studio antwortet", str(ROOT / "work" / "reel_server.log"))
    r = subprocess.run([str(PY), str(ROOT / "reel_mcp.py")], capture_output=True, text=True, encoding="utf-8", timeout=30,
                       input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
    line('"studio_status"' in r.stdout, "MCP-Server antwortet", r.stderr[-300:])


def mcp():
    env = "".join(f' -e {k}="{os.environ[k]}"' for k in ("REEL_PORT", "REEL_VAULT") if os.environ.get(k))
    print(f'claude mcp add reel-studio --scope user{env} -- "{PY}" "{ROOT / "reel_mcp.py"}"')


COMMANDS = {f.__name__: f for f in (check, ffmpeg, install, modell, key, start, stop, test, mcp)}
if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    result = COMMANDS[sys.argv[1]]()
    sys.exit(1 if BAD or result is False else 0)
