# Changelog

All notable changes to **PDF Validator** are documented in this file.
This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Fixed
- **Instant `SIGSEGV` Detection (`RLIMIT_CORE=0`)**: Disabled core dumps inside isolated worker subprocesses so C-level crashes terminate immediately instead of stalling on kernel/systemd core-dump writes.
- **Worker `READY` Handshake**: Parent pool now waits for a `READY` signal from newly spawned workers before starting per-file wall-clock timeout timers, preventing false timeouts during cold Python/PyMuPDF startup on slower CPUs.

---

## [2.0.1] — 2026-11-30

### Added
- **One-Line Linux `curl` Installer (`install.sh`)**: Installs `pdf-validator` and `pdf-validator-tui` into an isolated virtualenv at `~/.local/share/pdf-validator` with symlinks in `~/.local/bin` (no `sudo` required), with release-tag pinning (`PDF_VALIDATOR_REF`), custom paths, and `--uninstall`.
- **GitHub Actions CI (`.github/workflows/ci.yml`)**: Runs the full unit, `SIGSEGV`/timeout isolation, PTY Curses TUI, and installer smoke tests across Python 3.10–3.13 with `qpdf` and `ghostscript`.

### Changed
- Updated `pyproject.toml` to PEP 639 SPDX license format (`license = "MIT"` + `license-files = ["LICENSE"]`) for warning-free builds on `setuptools>=77`.
- Updated `README.md` with the one-line Linux `curl` install instructions and live GitHub Actions CI badge.

---

## [2.0.0] — 2026-11-30

### Added
- **Unified Production Engine (`pdf_validator.py`)**: Consolidated 23+ legacy validation, diagnostic, repair, and cleanup scripts into one modular, type-annotated CLI & library.
- **Crash-Resilient `ResilientWorkerPool`**:
  - Persistent `spawn` worker processes communicating over dedicated duplex pipes (eliminating `fork` deadlocks and `BrokenProcessPool` aborts).
  - Instant C-level crash detection (`SIGSEGV`, `SIGABRT`, `SIGKILL`/OOM "killer PDFs") via closed-pipe EOF + exit code inspection, with automatic single-slot worker respawn.
  - Parent-enforced hard wall-clock per-file timeouts (`SIGTERM` → `SIGKILL`) capable of terminating hung C loops inside `libmupdf`.
  - Worker recycling (`--max-tasks-per-worker`) and Linux `/proc/meminfo` + optional `psutil` RAM pressure monitoring (`--mem-limit-pct`).
- **Full-Screen Zero-Dependency Curses TUI (`pdf_validator_tui.py` / `--tui`)**:
  - 4 interactive tabs: **Configure**, **Live Scan & Results**, **Duplicates**, and **Actions & Export**.
  - Built-in interactive Directory Browser (`b`), live telemetry bar (`pdf/s`, ETA, RAM %), incremental search (`/`), status filtering (`f`), sorting (`o`), file marking (`Space`), File Inspector drawer, on-demand single-file atomic repair (`r`), and typed `DELETE` confirmation modal.
- **Disguised-File Forensics**: ISO 32000 1024-byte `%PDF-` header scan plus detection of `empty_file`, `disguised_html`, `disguised_xml`, `disguised_jpeg`, `disguised_png`, `disguised_gif`, `disguised_webp`, `disguised_zip_or_office`, `disguised_gzip`, `disguised_json`, and `disguised_http_error`.
- **Multi-Tier Validation Modes**: `--mode basic|fast|standard|thorough`, pixel-capped rendering OOM guard (`<= 512px`), canvas-bomb protection (`> 50,000pt`), optional `--strict` auditing, and secondary `--qpdf-check` spec inspection.
- **Atomic Multi-Stage Repair-First Pipeline (`--repair`)**: `pymupdf` clean rewrite → `qpdf` structural rebuild → optional `gs` distill, verified via PyMuPDF re-render before atomic `os.replace()` using `.repairing.<pid>.tmp` scratch files (never ending in `.pdf`).
- **Streaming JSONL Manifest & Checkpointing**: Line-flushed `--manifest` with `--resume` support skipping unchanged files by `(size, mtime_ns)`.
- **Global Exact Duplicate Detection (`--detect-duplicates`)**: Two-pass `size` → 64 KB SHA-256 → full SHA-256 grouping with canonical keeper protection and separate `--dedupe-action`.
- **Safety Interlocks & CI Exit Codes**: Non-destructive 8-bucket status taxonomy (`ok`, `encrypted`, `suspect`, `skipped`, `unrecoverable`, `timeout`, `crashed`, `error`), `--dry-run`, `--backup-dir`, `--confirm-delete` interlock, `--cleanup-tmp`, `--rename-messy`, and exit codes `0` / `1` / `2` / `130`.
- **Visual Documentation & Test Suite**: Custom SVG/PNG logo, 4 Graphviz architecture/pipeline diagrams (`.dot`, `.svg`, `.png`), and full automated CLI + crash-isolation + PTY Curses TUI test suite (`tests/test_pdf_validator.py`).

### Fixed (Bugs Eliminated from Legacy v1–v11 Scripts)
- Fixed `v8` `urllib.parse.unquote()` bug that falsely flagged and deleted valid PDFs containing `%XX` in filenames.
- Fixed `v9` / `Jav30` / `v10vclaude` / `v11vclaude` bug where oversized valid PDFs (`> 100–300 MB`) were classified as invalid and eligible for deletion.
- Fixed `v9` watchdog timer leak where expired 600s batch timers killed workers in subsequent batches.
- Fixed `v9` chunk-isolated duplicate detection and `workspace10` bug that deleted both duplicates *and* the original file.
- Fixed `v9gemini` broken `as_completed()` timeout that never fired on hanging PDFs.
- Fixed `v9` / `v_pro` false positives on owner-password PDFs (`doc.is_encrypted`) and MuPDF auto-repaired archival PDFs (`doc.is_repaired`).
- Fixed `v9gemini` / `v9vclaude` filename collision loop bug and `v8v3` / `v9` dangerous `Y`-default deletion prompts.

---

## [1.x] — Legacy Prototype Era (2023–2026)
- `v1`–`v7`: Initial sequential PyMuPDF directory scanners with interactive deletion.
- `v8`–`v8v3`: Stdlib `%PDF` magic-byte header validators.
- `v9`–`v11`: Multiprocessing, render smoke tests, atomic in-place PyMuPDF repair, JSON/JSONL reporting, and diagnostic utilities (`find_killer_pdf.py`, `inspect_bad_files.py`, `cleanup.py`).
