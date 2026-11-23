#!/bin/sh
# Start the whisper.cpp ASR sidecar on 127.0.0.1:8791 (stdlib only, no venv).
set -e
cd "$(dirname "$0")"
exec python3 asr_server.py
