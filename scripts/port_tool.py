#!/usr/bin/env python3
"""Cross-platform port helper (replaces lsof/netstat recipes in the docs).

Usage:
  port_tool.py list <port>   -> prints listening PIDs (one per line), exit 0
  port_tool.py kill <port>   -> kills them (Windows: whole process tree), exit 0
  port_tool.py free <port>   -> exit 0 if nothing listens, else 1

Works on German Windows too (no matching of the state word LISTENING/ABHÖREN).
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import sys
import time

from platform_compat import kill_listeners, listening_pids


def main(argv):
    if len(argv) != 2 or argv[0] not in ("list", "kill", "free"):
        print(__doc__.strip())
        return 2
    action, port = argv[0], int(argv[1])
    if action == "list":
        for pid in listening_pids(port):
            print(pid)
        return 0
    if action == "free":
        pids = listening_pids(port)
        print("frei" if not pids else "belegt: " + ", ".join(map(str, pids)))
        return 0 if not pids else 1
    killed = kill_listeners(port)
    for _ in range(20):
        if not listening_pids(port):
            break
        time.sleep(0.25)
    left = listening_pids(port)
    print(f"beendet: {', '.join(map(str, killed)) or '-'}" + (f" | noch aktiv: {left}" if left else ""))
    return 0 if not left else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
