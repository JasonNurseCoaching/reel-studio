"""Platform switches for the cutter (macOS is the reference platform).

Import this module FIRST in every entry script:

    import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)

On macOS/Linux the import changes nothing except locating ffmpeg if it is
missing from PATH. On Windows it additionally:
  - makes text-mode open() default to UTF-8 (the scripts write JSON/Markdown
    with umlauts via ensure_ascii=False; cp1252 would corrupt them and the
    cockpit reads them as UTF-8),
  - reconfigures stdout/stderr to UTF-8 (prints like "⚠" or "→" crash when
    the output is redirected into a log file),
  - exports PYTHONUTF8=1 so child Python processes run in UTF-8 mode,
  - finds ffmpeg/ffprobe (WinGet, Program Files, scoop, choco) and prepends
    their directory to PATH with os.pathsep.

Helpers used by the scripts: pick_video_encoder(), display_size(),
listening_pids(), kill_listeners(), kill_tree(), pid_alive(), open_path().
"""
from __future__ import annotations

import builtins
import glob
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

# --------------------------------------------------------------------------
# UTF-8 on Windows
# --------------------------------------------------------------------------
if IS_WIN and not sys.flags.utf8_mode:
    _orig_open = builtins.open

    def _utf8_open(file, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if encoding is None and "b" not in mode:
            encoding = "utf-8"
        return _orig_open(file, mode, buffering, encoding, *args, **kwargs)

    _utf8_open.__doc__ = _orig_open.__doc__
    builtins.open = _utf8_open
    os.environ.setdefault("PYTHONUTF8", "1")

if IS_WIN:
    for _stream in (sys.stdout, sys.stderr):
        try:
            if _stream is not None and (_stream.encoding or "").lower() not in ("utf-8", "utf8"):
                _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

# --------------------------------------------------------------------------
# Locate ffmpeg / ffprobe
# --------------------------------------------------------------------------


def _tool_dirs():
    env_dir = os.environ.get("CUTTER_FFMPEG_DIR")
    if env_dir:
        yield env_dir
    if IS_WIN:
        local = os.environ.get("LOCALAPPDATA", os.path.expanduser(r"~\AppData\Local"))
        yield os.path.join(local, "Microsoft", "WinGet", "Links")
        yield from sorted(glob.glob(os.path.join(
            local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin")), reverse=True)
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            yield os.path.join(base, "ffmpeg", "bin")
        yield r"C:\ffmpeg\bin"
        yield os.path.expanduser(r"~\scoop\shims")
        yield os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "chocolatey", "bin")
    else:
        yield os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")   # setup.py ffmpeg
        yield from ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")


def _has(dirpath, name):
    exe = name + (".exe" if IS_WIN else "")
    return os.path.isfile(os.path.join(dirpath, exe))


def ensure_tools(names=("ffmpeg", "ffprobe")):
    """Make sure the given tools resolve via PATH. Returns {name: path or None}."""
    missing = [n for n in names if not shutil.which(n)]
    if missing:
        path_parts = os.environ.get("PATH", "").split(os.pathsep)
        for d in _tool_dirs():
            if d and os.path.isdir(d) and all(_has(d, n) for n in missing):
                if d not in path_parts:
                    os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
                break
    return {n: shutil.which(n) for n in names}


ensure_tools()

# --------------------------------------------------------------------------
# Video encoders
# --------------------------------------------------------------------------
# kind -> ordered candidates (name, ffmpeg args). macOS keeps its proven
# VideoToolbox settings; elsewhere the first encoder that passes a real test
# encode at the target size wins (hardware first, software fallback).
_MAC_ENCODERS = {
    "hevc_final": ["-c:v", "hevc_videotoolbox", "-q:v", "55", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"],
    "hevc_final_q60": ["-c:v", "hevc_videotoolbox", "-q:v", "60", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"],
    "h264_fast": ["-c:v", "h264_videotoolbox", "-b:v", "10M", "-profile:v", "high", "-pix_fmt", "yuv420p"],
}

_HEVC_FINAL = [
    ("hevc_nvenc", ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "22", "-b:v", "0",
                    "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]),
    ("hevc_amf", ["-c:v", "hevc_amf", "-quality", "quality", "-rc", "cqp",
                  "-qp_i", "20", "-qp_p", "22", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]),
    ("hevc_qsv", ["-c:v", "hevc_qsv", "-global_quality", "22", "-tag:v", "hvc1", "-pix_fmt", "nv12"]),
    ("libx265", ["-c:v", "libx265", "-preset", "fast", "-crf", "20", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]),
    ("libx264", ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]),
]
_H264_FAST = [
    ("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "10M", "-profile:v", "high",
                    "-pix_fmt", "yuv420p"]),
    ("h264_amf", ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "vbr_peak", "-b:v", "10M",
                  "-maxrate", "12M", "-profile:v", "high", "-pix_fmt", "yuv420p"]),
    ("h264_qsv", ["-c:v", "h264_qsv", "-b:v", "10M", "-profile:v", "high", "-pix_fmt", "nv12"]),
    ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]),
]
_CANDIDATES = {"hevc_final": _HEVC_FINAL, "hevc_final_q60": _HEVC_FINAL, "h264_fast": _H264_FAST}
_probe_cache: dict = {}


def _encoder_works(args, width, height):
    w, h = max(64, int(width) // 2 * 2), max(64, int(height) // 2 * 2)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", f"color=c=gray:s={w}x{h}:r=30:d=0.2", "-frames:v", "5", *args, "-f", "null", "-"]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pick_video_encoder(kind, width=1920, height=1080, log=True):
    """ffmpeg video-encoder args for kind ('hevc_final', 'hevc_final_q60', 'h264_fast').

    macOS: unchanged VideoToolbox settings. Elsewhere: first candidate that
    survives a test encode at width x height. CUTTER_VENC=<encoder name>
    forces a candidate (e.g. CUTTER_VENC=libx264)."""
    # constant quality in VideoToolbox needs Apple Silicon: Intel Macs fall back to software
    cands = ([("videotoolbox", _MAC_ENCODERS[kind])] if IS_MAC else []) + _CANDIDATES[kind]
    forced = os.environ.get("CUTTER_VENC")
    if forced:
        cands = [c for c in cands if c[0] == forced] or cands
    key = (kind, forced, int(width), int(height))
    if key not in _probe_cache:
        chosen = cands[-1]
        for name, args in cands:
            if _encoder_works(args, width, height):
                chosen = (name, args)
                break
        _probe_cache[key] = chosen
        if log:
            print(f"[encoder] {kind} {int(width)}x{int(height)} -> {chosen[0]}", flush=True)
    return list(_probe_cache[key][1])


def display_size(src):
    """(width, height) as displayed, i.e. after the rotation side data."""
    try:
        doc = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", src],
            text=True))
        st = doc["streams"][0]
        w, h = int(st["width"]), int(st["height"])
        rot = 0.0
        for sd in st.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = float(sd["rotation"])
        if "rotate" in (st.get("tags") or {}):
            rot = float(st["tags"]["rotate"])
        if round(abs(rot)) % 180 == 90:
            w, h = h, w
        return w, h
    except Exception:
        return 1920, 1080

# --------------------------------------------------------------------------
# Processes and ports
# --------------------------------------------------------------------------


def listening_pids(port):
    """PIDs listening on a local TCP port. Language independent (German
    Windows prints ABHÖREN instead of LISTENING, so no state-word matching)."""
    port = int(port)
    pids = set()
    if IS_WIN:
        try:
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                                 text=True, errors="replace", timeout=15).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        for line in out.splitlines():
            parts = line.split()
            # Proto  Local  Foreign  State  PID ; a listener has foreign 0.0.0.0:0 / [::]:0
            if len(parts) >= 5 and parts[0].upper() == "TCP":
                local, foreign, pid = parts[1], parts[2], parts[-1]
                if local.rsplit(":", 1)[-1] == str(port) and foreign in ("0.0.0.0:0", "[::]:0") \
                        and pid.isdigit() and pid != "0":
                    pids.add(int(pid))
    else:
        lsof = shutil.which("lsof")
        if lsof:
            out = subprocess.run([lsof, "-ti", f":{port}", "-sTCP:LISTEN"], capture_output=True,
                                 text=True).stdout
            pids.update(int(p) for p in out.split() if p.isdigit())
    return sorted(pids)


def kill_tree(pid, force=True):
    """Terminate a process (Windows: with its whole tree)."""
    if IS_WIN:
        args = ["taskkill", "/PID", str(int(pid)), "/T"] + (["/F"] if force else [])
        return subprocess.run(args, capture_output=True).returncode == 0
    import signal
    try:
        os.kill(int(pid), signal.SIGKILL if force else signal.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def kill_listeners(port):
    pids = listening_pids(port)
    for pid in pids:
        # macOS keeps the old `lsof | xargs kill` semantics (SIGTERM -> graceful
        # shutdown handler); Windows has no SIGTERM handler path, so force.
        kill_tree(pid, force=IS_WIN)
    return pids


def pid_alive(pid):
    if IS_WIN:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def open_path(path, reveal=False):
    """Open a file with the default app, or reveal it in Finder/Explorer."""
    if IS_WIN:
        if reveal:
            return subprocess.Popen(["explorer", "/select," + os.path.normpath(path)])
        os.startfile(os.path.normpath(path))  # noqa: S606 - local file chosen by the user
        return None
    if IS_MAC:
        return subprocess.Popen(["open"] + (["-R"] if reveal else []) + [path])
    target = os.path.dirname(path) if reveal else path
    return subprocess.Popen(["xdg-open", target])


def port_hint(port):
    """Human hint how to free a port on this platform."""
    tool = os.path.join(os.path.dirname(os.path.abspath(__file__)), "port_tool.py")
    return f"Alten Prozess beenden: python {tool} kill {int(port)}"

# --------------------------------------------------------------------------
# File locks (fcntl.flock on Unix, msvcrt byte-range lock on Windows)
# --------------------------------------------------------------------------


def lock_file(stream, blocking=True):
    """Exclusive lock on an open file. Returns False if non-blocking and busy."""
    if IS_WIN:
        import msvcrt
        import time as _time
        fd = stream.fileno() if hasattr(stream, "fileno") else int(stream)
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not blocking:
                    return False
                _time.sleep(0.05)
    import fcntl
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return True
    except BlockingIOError:
        return False


def unlock_file(stream):
    if IS_WIN:
        import msvcrt
        fd = stream.fileno() if hasattr(stream, "fileno") else int(stream)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl
    fcntl.flock(stream, fcntl.LOCK_UN)


# --------------------------------------------------------------------------
# Web server start
# --------------------------------------------------------------------------


def _server_bind(self):
    """Python looks up the computer's network name here, before the server answers. On a Mac without
    a working name server that can take long, and nothing uses the name."""
    socketserver.TCPServer.server_bind(self)
    self.server_name, self.server_port = self.server_address[:2]


http.server.HTTPServer.server_bind = _server_bind

# --------------------------------------------------------------------------
# HDR (iPhone) to normal colours
# --------------------------------------------------------------------------
_zscale = None


def hdr_to_sdr():
    """ffmpeg filter chain. Homebrew's ffmpeg has no zscale, there the built-in scaler converts."""
    global _zscale
    if _zscale is None:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, errors="replace").stdout
        _zscale = " zscale " in out and not os.environ.get("REEL_NO_ZSCALE")
    if _zscale:
        return ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv")
    return "scale=out_primaries=bt709:out_transfer=bt709:out_color_matrix=bt709:out_range=tv:intent=perceptual"
