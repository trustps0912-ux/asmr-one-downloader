#!/bin/zsh
set -euo pipefail

REPO_URL="https://github.com/trustps0912-ux/asmr-one-downloader.git"
PROJECT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
STAMP="$(date '+%Y-%m-%d_%H-%M-%S')"
TMP_ROOT="$(mktemp -d -t asmr-one-downloader-update)"
BACKUP="$PROJECT_DIR/.update-backups/$STAMP"

cleanup() { rm -rf "$TMP_ROOT"; }
trap cleanup EXIT

for tool in git rsync; do
    command -v "$tool" >/dev/null 2>&1 || {
        echo "Required command not found: $tool" >&2
        exit 1
    }
done

if [[ -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    PYTHON="$PROJECT_DIR/.venv/bin/python"
elif command -v python3.12 >/dev/null 2>&1; then
    PYTHON="$(command -v python3.12)"
else
    echo "Python 3.12 is required for the syntax check." >&2
    exit 1
fi

echo "Fetching the public repository..."
git clone --depth 1 "$REPO_URL" "$TMP_ROOT/repo"
SOURCE="$TMP_ROOT/repo"

for file in asmr_marked.py config.example.py run_in_terminal.command update_from_github.command; do
    [[ -s "$SOURCE/$file" ]] || {
        echo "Remote repository is missing required file: $file" >&2
        exit 1
    }
done

zsh -n "$SOURCE/run_in_terminal.command"
zsh -n "$SOURCE/update_from_github.command"
"$PYTHON" - "$SOURCE/asmr_marked.py" <<'PY'
import ast, pathlib, sys
ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
print("Remote Python syntax check passed.")
PY

mkdir -p "$BACKUP"
rsync -a --exclude='/.git/' --exclude='/config.py' --exclude='/.venv/' \
    --exclude='/.update-backups/' "$PROJECT_DIR/" "$BACKUP/"

echo "Backup created: $BACKUP"
echo "Updating project files. Local config.py and .venv will be preserved..."
rsync -a --exclude='/.git/' --exclude='/config.py' --exclude='/.venv/' \
    --exclude='/.update-backups/' "$SOURCE/" "$PROJECT_DIR/"

chmod 755 "$PROJECT_DIR/run_in_terminal.command"
install -m 755 "$SOURCE/update_from_github.command" "$PROJECT_DIR/update_from_github.command"

if ! "$PYTHON" - "$PROJECT_DIR/asmr_marked.py" <<'PY'
import ast, pathlib, sys
ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
print("Updated Python syntax check passed.")
PY
then
    echo "Post-update syntax check failed; restoring the previous project files..." >&2
    rsync -a "$BACKUP/" "$PROJECT_DIR/"
    exit 1
fi

echo
echo "Update completed."
echo "Local config.py and .venv were not overwritten."
echo "Backup: $BACKUP"
