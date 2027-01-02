# 2027-01-02 — Public sync from asmr-marked

## Source and scope

- Source: `trustps0912-ux/asmr-marked`, branch `main`.
- Public target: `trustps0912-ux/asmr-one-downloader`.
- The source repository was read only. No source files or refs were modified.
- This release publishes the latest source program and current generic tests, without source history archives or internal maintenance instructions.

## Public sanitization

- Removed the private default artist matching rule from the program.
- Public `config.example.py` has empty personal annotation rules and a placeholder Marked playlist ID.
- Excluded the source `config.py`, `AGENTS.md`, archive snapshots and private updater.
- Replaced machine-specific launch/update scripts with repository-relative public scripts.
- Retained generic automated tests and the Python 3.12 GitHub Actions workflow.

## Behavior and cautions

The application can download audio, transform files, write metadata, operate Music.app, update ASMR.one ratings/listened state, remove completed items from Marked and delete local audio after upload confirmation. Read README and review local config before use. Back up audio and test with a small queue first.

## Environment and verification

Reference working environment: macOS, Apple Silicon/arm64, Homebrew Python 3.12.16, ASMRManager 2.10.2 (2.x, aria2 extra), separate asmrone CLI (exact version not pinned), local aria2 JSON-RPC (default port 6800), FFmpeg/ffprobe, Music.app, Apple Events and zsh.

CI environment: GitHub Actions `ubuntu-latest`, Python 3.12, `py_compile` and `unittest`. CI does not verify real macOS permissions, ASMR.one login, aria2 remote downloads, Music.app UI or Apple cloud uploads.

## License

No explicit license is included. Public visibility is not a grant of redistribution rights.
