#!/bin/zsh
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_URL="https://github.com/trustps0912-ux/asmr-one-downloader.git"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/asmr-one-downloader-update.XXXXXX")"
BACKUP_DIR="$PROJECT_DIR/.update-backups/$(date '+%Y-%m-%d_%H-%M-%S')"
cleanup() { rm -rf "$TMP_DIR"; }
trap cleanup EXIT

command -v git >/dev/null || { echo "git is required"; exit 1; }
command -v rsync >/dev/null || { echo "rsync is required"; exit 1; }
git clone --depth 1 "$REPO_URL" "$TMP_DIR/repo"
SOURCE="$TMP_DIR/repo"
[[ -s "$SOURCE/asmr_marked.py" && -s "$SOURCE/config.example.py" ]] || { echo "Remote repository is incomplete; aborting."; exit 1; }
mkdir -p "$BACKUP_DIR"
rsync -a --exclude='/.git/' --exclude='/config.py' --exclude='/.venv/' --exclude='/.update-backups/' "$PROJECT_DIR/" "$BACKUP_DIR/"
rsync -a --delete --exclude='/.git/' --exclude='/config.py' --exclude='/.venv/' --exclude='/.update-backups/' "$SOURCE/" "$PROJECT_DIR/"
chmod 755 "$PROJECT_DIR/run_in_terminal.command" "$PROJECT_DIR/update_from_github.command"
echo "Update complete. Backup: $BACKUP_DIR"
echo "Local config.py, .venv, and .update-backups were preserved."
echo "The program was not started or restarted."
