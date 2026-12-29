#!/bin/bash
# A double click in Finder starts with a bare PATH: add the places where claude and ffmpeg live.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$(dirname "$0")" && .venv312/bin/python setup.py start && open "http://127.0.0.1:${REEL_PORT:-8770}"
