#!/bin/bash
# Double-click on a Mac to start Ableton Multiplayer. Updates itself from GitHub each time.
cd "$(dirname "$0")"
PY=python3
if ! $PY -c 'import tkinter, sys; sys.exit(0 if tkinter.TkVersion >= 8.6 else 1)' 2>/dev/null; then
  echo "This needs Python from python.org (the built-in Mac one is too old)."
  echo "Install it from https://www.python.org/downloads/ then double-click this file again."
  open "https://www.python.org/downloads/"
  read -p "Press Enter to close."
  exit 1
fi
[ -d .git ] && git pull -q --ff-only 2>/dev/null && echo "Up to date."
if [ ! -x .venv/bin/python ]; then
  echo "First run: setting things up (about a minute)..."
  $PY -m venv .venv || { read -p "Setup failed. Press Enter."; exit 1; }
fi
.venv/bin/pip install -q -r requirements.txt || { read -p "Setup failed. Press Enter."; exit 1; }
exec .venv/bin/python app.py
