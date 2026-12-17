#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -x "$REPO_ROOT/../.venv/bin/python3" ]]; then
  PYTHON="$REPO_ROOT/../.venv/bin/python3"
elif [[ -x "$REPO_ROOT/.venv/bin/python3" ]]; then
  PYTHON="$REPO_ROOT/.venv/bin/python3"
else
  PYTHON="python3"
fi

echo "[1/4] Lint (jika tersedia) & py_compile..."
if command -v ruff >/dev/null 2>&1; then
  ruff check command-line/python/tools.py command-line/python/ide_bridge.py command-line/python/overlay.py command-line/python/session_core.py command-line/python/voice_mentor.py command-line/python/floating_voice_mentor.py command-line/python/gui_theme.py command-line/python/gui_strings.py command-line/python/gui_context.py command-line/python/gui_icons.py command-line/python/gui_widgets.py command-line/python/bench/
fi
"$PYTHON" -m py_compile \
  command-line/python/tools.py \
  command-line/python/ide_bridge.py \
  command-line/python/overlay.py \
  command-line/python/test_ide_bridge.py \
  command-line/python/session_core.py \
  command-line/python/voice_mentor.py \
  command-line/python/floating_voice_mentor.py \
  command-line/python/gui_theme.py command-line/python/gui_strings.py command-line/python/gui_context.py \
  command-line/python/gui_icons.py \
  command-line/python/gui_widgets.py \
  command-line/python/test_gui_smoke.py \
  command-line/python/test_voice_mentor.py \
  command-line/python/test_session_core.py \
  command-line/python/bench/fake_live.py \
  command-line/python/bench/bench.py

echo "[2/4] Unit & regression tests..."
"$PYTHON" -m unittest discover -s command-line/python -p "test_*.py" -v

echo "[3/4] Bench ringkas (1 putaran headless) + cek budget..."
"$PYTHON" command-line/python/bench/bench.py \
  --target headless \
  --quick \
  --budget command-line/python/bench/budget.json

echo "[4/4] Semua check lulus."
