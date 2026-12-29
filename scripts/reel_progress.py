"""Progress of reel jobs (03.12.2026): how far each reel is, for the studio overview.

A job is a list of steps (cut, render, ...). Each step has an expected duration that grows with
the length of the recording and learns from real runs (Stats). Inside a step the job log tells
how far it is: rebuild_sf prints one line per cut clip, ffmpeg prints its position (time=),
reel_build marks transcription and takes. Steps without such signals advance by time and never
claim to be finished before they are.

Slots: at most N heavy jobs at once, the others wait in arrival order.
"""
import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LABEL = {"join": "Clips verbinden", "clip": "Stelle im langen Video suchen", "cut": "Transkript und Schnitt",
         "inserts": "Einblendungen einbauen", "render": "Vorschau rendern", "proxy": "Cockpit-Vorschau",
         "export": "Finales Video rendern", "post": "Upload und Buffer-Entwurf", "write": "Skript schreiben",
         "fix": "Korrektur umsetzen", "music": "Musik drunterlegen"}
# expected seconds = a + b * seconds of recording; start values from the logs of 01.-03.12.
DEFAULTS = {"join": (5, 0.5), "clip": (120, 0.5), "cut": (20, 0.6), "inserts": (8, 0.05),
            "render": (15, 1.9), "proxy": (5, 0.65), "export": (20, 2.6), "post": (30, 0.0), "write": (300, 0.0),
            "fix": (40, 0.0), "music": (3, 0.05)}
CUT_MARKS = ((r"AssemblyAI transcription", 0.10), (r"\d+ clips, reel length", 0.85), (r"\[reel\] done", 1.0))


def plan_steps(kind, join=False, clip=False, inserts=False, proxy=True):
    if kind in ("build", "reselect"):
        return (["join"] if join else []) + (["clip"] if clip else []) + ["cut"] + \
            (["inserts"] if inserts else []) + ["render"] + (["proxy"] if proxy else [])
    if kind == "inserts":
        return (["inserts"] if inserts else []) + ["render"]
    if kind == "fix":
        return ["fix"] + (["inserts"] if inserts else []) + ["render"]
    if kind == "unfix":
        return ["render"]
    return [kind]


def _by_time(elapsed, expected):
    t = elapsed / expected if expected > 0 else 0.0
    if t <= 0.95:
        return max(t, 0.0)
    return min(0.99, 0.95 + 0.04 * (1 - math.exp(-(t - 0.95) * 3)))   # late: creeps, never 100 %


def _segments(log):
    n = re.findall(r"(\d+) Schnitt-Clips", log)
    return (int(n[-1]) if n else 0), len(set(re.findall(r"\bseg(\d+):", log)))


def step_fraction(key, log, elapsed, expected, total_s=None):
    """0..1 for the running step; log = what the job wrote since the step began."""
    t = _by_time(elapsed, expected)
    if key in ("render", "export"):
        if "FERTIG" in log:
            return 1.0
        n, k = _segments(log)
        if not n:
            return min(t, 0.04)
        if "Captions:" in log or k >= n:
            # montage (captions, cards, hook over the cut) prints nothing until FERTIG and takes about
            # half the render (03.12.: 73 s of a 76 s run when the clips came from the cache): by time
            return max(0.5 if "Captions:" in log else 0.45, min(t, 0.97))
        return max(0.05 + 0.40 * k / n, min(t, 0.05 + 0.40 * (k + 1) / n - 0.01))
    if key in ("proxy", "join"):
        if "FERTIG" in log:
            return 1.0
        m = re.findall(r"time=(\d+):(\d+):([\d.]+)", log)
        if m and total_s:
            h, mi, s = m[-1]
            return min(0.98, (int(h) * 3600 + int(mi) * 60 + float(s)) / total_s)
        # length known: wait for ffmpeg's first position; unknown (joining phone clips): by time
        return min(t, 0.05) if total_s else min(t, 0.9)
    if key == "cut":
        seen = [v for rx, v in CUT_MARKS if re.search(rx, log)]
        mark = max(seen) if seen else 0.0
        nxt = [v for rx, v in CUT_MARKS if v > mark]
        return max(mark, min(t, (nxt[0] - 0.03) if nxt else 0.97))
    return t


def step_detail(key, log):
    if key in ("render", "export"):
        n, k = _segments(log)
        if not n:
            return None
        return "Montage mit Untertiteln" if "Captions:" in log or k >= n else f"Clip {k} von {n}"
    if key == "cut" and re.search(CUT_MARKS[0][0], log) and not re.search(CUT_MARKS[1][0], log):
        return "Transkript läuft"
    return None


def remaining_s(expected, i, frac, elapsed):
    cur = elapsed / frac if frac >= 0.15 and elapsed > 0 else max(expected[i], elapsed + 5)
    return max(0.0, cur - elapsed) + sum(expected[i + 1:])


def eta_text(s):
    if s is None:
        return None
    return "noch unter 1 Min" if s < 60 else f"noch ca. {math.ceil(s / 60)} Min"


class Stats:
    """How much slower or faster than DEFAULTS each step really runs on this laptop."""

    def __init__(self, path):
        self.path, self.lock = Path(path), threading.Lock()
        try:
            self.f = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.f = {}

    def base(self, key, raw_s):
        a, b = DEFAULTS.get(key, (30, 0.0))
        return a + b * max(raw_s or 0, 0)

    def expected(self, key, raw_s):
        return self.base(key, raw_s) * float(self.f.get(key, 1.0))

    def record(self, key, actual, raw_s):
        if actual <= 0:
            return
        ratio = min(5.0, max(0.2, actual / self.base(key, raw_s)))
        with self.lock:
            self.f[key] = round(0.7 * float(self.f.get(key, 1.0)) + 0.3 * ratio, 4)
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                tmp.write_text(json.dumps(self.f, indent=1), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass        # learning is optional, the job must not fail on it


class Job:
    """Progress of one running job. Percent = time spent / (time spent + time still needed), so it
    matches the remaining time; it never goes back and stays below 100 until the job ends."""

    def __init__(self, kind, steps, lens, stats, clock=time.time):
        self.kind, self.steps, self.lens, self.stats, self.clock = kind, list(steps), dict(lens), stats, clock
        self.i, self.t0 = -1, clock()
        self.t, self.done_s, self.off, self.total, self.wait, self.shown = self.t0, 0.0, 0, None, False, 0

    def length(self, key):
        return self.lens.get(key, self.lens.get("*", 0.0))

    def step(self, key, off=0, total=None):
        """Enter step `key`; returns (previous step, its seconds) for the stats, or None."""
        if key not in self.steps:
            return None
        now, prev = self.clock(), None
        if self.i >= 0:
            prev = (self.steps[self.i], now - self.t)
            self.done_s += now - self.t
        self.i, self.t, self.off, self.total, self.wait = self.steps.index(key), now, off, total, False
        return prev

    def wait_ram(self):
        self.wait = True

    def resume(self, off):
        """The step really starts now (after waiting for memory): the wait is neither its time
        nor progress, the bar stands still meanwhile."""
        self.t, self.off, self.wait = self.clock(), off, False

    def current(self):
        return (self.steps[self.i], self.clock() - self.t) if self.i >= 0 and not self.wait else None

    def view(self, log):
        now = self.clock()
        if self.i < 0:
            return {"pct": 0, "step": 0, "steps": len(self.steps), "key": None, "label": "startet",
                    "detail": None, "eta": None, "since": round(now - self.t0)}
        key = self.steps[self.i]
        exp = [max(1.0, self.stats.expected(k, self.length(k))) for k in self.steps]
        elapsed = now - self.t
        if self.wait:
            elapsed = 0.0
            rest, label, detail = sum(exp[self.i:]), "wartet auf freien Arbeitsspeicher", None
        else:
            frac = step_fraction(key, log, elapsed, exp[self.i], self.total)
            rest, label, detail = remaining_s(exp, self.i, frac, elapsed), LABEL.get(key, key), step_detail(key, log)
        spent = self.done_s + elapsed
        pct = spent / (spent + rest) * 100 if spent + rest > 0 else 0.0
        self.shown = min(99, max(self.shown, int(round(pct))))
        return {"pct": self.shown, "step": self.i + 1, "steps": len(self.steps), "key": key, "label": label,
                "detail": detail, "eta": None if self.wait else eta_text(rest), "since": round(now - self.t0)}


def free_ram_gb():
    """(available physical memory, available commit) in GB (Windows), None where it cannot be read.
    Commit counts too: when it runs out, Windows refuses memory to every program."""
    try:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("avail", ctypes.c_ulonglong), ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                        ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("ave", ctypes.c_ulonglong)]
        m = MS()
        m.len = ctypes.sizeof(MS)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return None
        return m.avail / 2 ** 30, m.apf / 2 ** 30
    except (AttributeError, OSError, ImportError):
        return None


class RamGate:
    """Renders start only while the laptop has memory for one more (03.12.: three at once took
    all free RAM within seconds). One render may always run. Free memory on this laptop jumps
    between 0.5 and 2 GB within seconds, so the lowest value of the last window_s counts, and
    after a render starts the next one waits settle_s until that render has taken its memory."""

    # Measured 03.12. with all of a render's processes: about 1.3 GB RAM and 2 GB commit each (two
    # renders took 2.6 GB, three left 0.36 GB commit). Reserve 1.5 GB: the creator's other apps alone
    # swing free memory by about 1 GB.
    def __init__(self, need_gb=1.3, need_commit_gb=2.0, reserve_gb=1.5, free_fn=free_ram_gb, settle_s=25.0,
                 poll_s=3.0, window_s=12.0, clock=time.time):
        self.need, self.need_commit, self.reserve, self.free = need_gb, need_commit_gb, reserve_gb, free_fn
        self.settle, self.poll, self.window, self.clock = settle_s, poll_s, window_s, clock
        self.cv, self.active, self.queue, self.samples = threading.Condition(), {}, [], []

    def _fits(self):
        now = self.clock()
        if any(now - t < self.settle for t in self.active.values()):
            return False
        free = self.free()
        if free is None:
            return True
        ram, commit = free if isinstance(free, tuple) else (free, float("inf"))
        self.samples = [s for s in self.samples if now - s[0] <= self.window + self.poll] + [(now, ram, commit)]
        if now - self.samples[0][0] < self.window:
            return False                       # not watched long enough yet
        return (min(s[1] for s in self.samples) >= self.need + self.reserve and
                min(s[2] for s in self.samples) >= self.need_commit + self.reserve)

    @contextmanager
    def take(self, rid):
        with self.cv:
            self.queue.append(rid)
            try:
                while self.queue[0] != rid or (self.active and not self._fits()):
                    self.cv.wait(self.poll)
            finally:
                self.queue.remove(rid)
                self.cv.notify_all()
            self.active[rid] = self.clock()
        try:
            yield
        finally:
            with self.cv:
                self.active.pop(rid, None)
                self.cv.notify_all()

    def is_waiting(self, rid):
        with self.cv:
            return rid in self.queue

    def running(self):
        with self.cv:
            return len(self.active)


class Slots:
    """At most n jobs at once; the rest wait in arrival order."""

    def __init__(self, n):
        self.n, self.cv, self.q, self.active = max(1, int(n)), threading.Condition(), [], 0

    @contextmanager
    def take(self, rid):
        with self.cv:
            self.q.append(rid)
            while self.q[0] != rid or self.active >= self.n:
                self.cv.wait()
            self.q.pop(0)
            self.active += 1
            self.cv.notify_all()
        try:
            yield
        finally:
            with self.cv:
                self.active -= 1
                self.cv.notify_all()

    def queue_pos(self, rid):
        with self.cv:
            return self.q.index(rid) + 1 if rid in self.q else None

    def busy(self):
        with self.cv:
            return self.active
