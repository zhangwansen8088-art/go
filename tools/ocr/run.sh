#!/bin/sh
# Start the macOS OCR sidecar on 127.0.0.1:8790, creating its venv on first run.
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
fi
exec .venv/bin/python ocr_server.py
