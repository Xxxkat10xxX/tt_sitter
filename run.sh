#!/usr/bin/env bash
# Обёртка: подгружает настройки, запускает tt_sitter.py из venv.
# При TT_HEADLESS=0 запускает браузер в виртуальном дисплее (xvfb).
set -euo pipefail
BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
export TT_BASE_DIR="$BASE_DIR"
export PLAYWRIGHT_BROWSERS_PATH="$BASE_DIR/browsers"
HEADLESS="$(grep -E '^TT_HEADLESS=' "$BASE_DIR/config.env" 2>/dev/null | tail -n1 | cut -d= -f2 | tr -d '"'"'"' ' || true)"
PY="$BASE_DIR/venv/bin/python"
if [[ "${HEADLESS:-1}" == "0" ]] && command -v xvfb-run >/dev/null; then
  exec xvfb-run -a -s "-screen 0 1366x860x24" "$PY" "$BASE_DIR/tt_sitter.py" "$@"
fi
exec "$PY" "$BASE_DIR/tt_sitter.py" "$@"
