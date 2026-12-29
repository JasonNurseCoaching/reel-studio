#!/bin/bash
cd "$(dirname "$0")" && .venv312/bin/python setup.py start && open http://127.0.0.1:8770
