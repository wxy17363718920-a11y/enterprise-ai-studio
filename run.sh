#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
lsof -ti :8002 | xargs kill -9 2>/dev/null || true
PYTHONPATH=. python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8002
