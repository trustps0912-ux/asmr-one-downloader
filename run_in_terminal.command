#!/bin/zsh
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$PROJECT_DIR/.venv/bin/python"
SCRIPT="$PROJECT_DIR/asmr_marked.py"

if [[ ! -x "$PYTHON" ]]; then
  echo "Python virtual environment not found: $PYTHON"
  echo "Create it with: python3.12 -m venv .venv"
  exit 1
fi
if [[ ! -f "$PROJECT_DIR/config.py" ]]; then
  echo "Local config.py not found. Copy config.example.py to config.py and edit it first."
  exit 1
fi

cd "$PROJECT_DIR"
"$PYTHON" -u "$SCRIPT" "$@"
