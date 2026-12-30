#!/bin/zsh
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
SCRIPT="$PROJECT_DIR/asmr_marked.py"

if [[ ! -f "$SCRIPT" ]]; then
    echo "Cannot find asmr_marked.py in: $PROJECT_DIR" >&2
    exit 1
fi

if [[ -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    PYTHON="$PROJECT_DIR/.venv/bin/python"
elif command -v python3.12 >/dev/null 2>&1; then
    PYTHON="$(command -v python3.12)"
else
    echo "Python 3.12 was not found. Create .venv and install requirements first." >&2
    exit 1
fi

exec "$PYTHON" -u "$SCRIPT" "$@"
