<div align="center">

<img src="assets/logo.svg" alt="PDF Validator Logo" width="880" />

<br />
<br />

[![Release](https://img.shields.io/github/v/release/danindiana/pdf_validator?display_name=tag&style=for-the-badge&color=06b6d4)](https://github.com/danindiana/pdf_validator/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981?style=for-the-badge)](LICENSE)
[![Engine: PyMuPDF](https://img.shields.io/badge/Engine-PyMuPDF%20%2B%20qpdf-f97316?style=for-the-badge)](https://pymupdf.readthedocs.io/)
[![Interface: CLI + Curses TUI](https://img.shields.io/badge/UI-CLI%20%2B%20Curses%20TUI-6366f1?style=for-the-badge)](#curses-tui-guide)
[![CI](https://img.shields.io/github/actions/workflow/status/danindiana/pdf_validator/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI)](https://github.com/danindiana/pdf_validator/actions/workflows/ci.yml)
[![GitHub Stars](https://img.shields.io/github/stars/danindiana/pdf_validator?style=for-the-badge&color=fbbf24)](https://github.com/danindiana/pdf_validator/stargazers)
[![GitHub Issues](https://img.shields.io/github/issues/danindiana/pdf_validator?style=for-the-badge&color=ef4444)](https://github.com/danindiana/pdf_validator/issues)

**A crash-resilient, high-throughput PDF validation, disguised-file forensics, atomic repair, exact deduplication, and full-screen Curses TUI toolkit built for real-world archival PDF corpora.**

[Features](#-key-features) •
[Architecture](#-architecture--diagrams) •
[Installation](#-installation) •
[Quickstart](#-quickstart) •
[Curses TUI](#-curses-tui-guide) •
[CLI Reference](#-complete-cli-reference) •
[Status Taxonomy](#-non-destructive-status-taxonomy) •
[Testing](#-testing) •
[Changelog](CHANGELOG.md)

</div>

---

## 📖 Overview

Validating tens of thousands of real-world PDFs exposes failure modes that simple scripts and standard Python `ProcessPoolExecutor` pools cannot survive:

1. **C-level "Killer PDFs" (`SIGSEGV` / `SIGABRT` / OOM)**: Malformed embedded images or corrupted streams can crash `libmupdf` directly in C, bypassing Python `try/except` and killing an entire `ProcessPoolExecutor` (`BrokenProcessPool`).
2. **Hung C Loops**: Signal-based `SIGALRM` timeouts inside workers often fail to interrupt tight native C loops inside PDF decoders.
3. **Disguised Non-PDF Files**: Web scrapers and interrupted downloads frequently leave behind `0`-byte files, HTML `404`/`403` error pages, XML, JPEGs, PNGs, or ZIP archives saved with a `.pdf` extension — which permissive readers can misclassify if `filetype="pdf"` isn't enforced.
4. **Destructive False Positives**: Naive validators mark **owner-password-only PDFs** (readable without a password), **user-password-encrypted PDFs**, **oversized valid PDFs** (`>100 MB`), or **archival PDFs with minor xref quirks** (`doc.is_repaired`) as "invalid" — leading to accidental data loss when deletion is enabled.

**PDF Validator v2.0.0** solves every one of these problems in a clean, cohesive two-module toolkit ([`pdf_validator.py`](pdf_validator.py) + [`pdf_validator_tui.py`](pdf_validator_tui.py)), hardened against real-world corpora of 50,000–100,000+ documents.

---

## ✨ Key Features

| Capability | Details |
| :--- | :--- |
| **Crash-Resilient `ResilientWorkerPool`** | Persistent `spawn` child workers communicating over dedicated duplex pipes. Instantly detects `SIGSEGV`, `SIGABRT`, and `OOM` via closed-pipe EOF + exit code, records the exact killer file as `crashed`, and respawns **only** the affected worker slot. |
| **Hard Parent-Enforced Timeouts** | Parent process tracks monotonic wall-clock time per active slot and escalates `SIGTERM` → `SIGKILL` on hung workers — terminating infinite C loops reliably. |
| **Memory & Leak Protection** | Periodic worker recycling (`--max-tasks-per-worker 250`) prevents MuPDF C-heap fragmentation, paired with Linux `/proc/meminfo` (or `psutil`) RAM pressure guards (`--mem-limit-pct 90`) and pixel-capped rendering (`<= 512px`) to defeat canvas bombs. |
| **Disguised-File Forensics** | ISO 32000 1024-byte `%PDF-` header inspection + magic-byte classification for `empty_file`, `disguised_html`, `disguised_xml`, `disguised_jpeg`, `disguised_png`, `disguised_gif`, `disguised_webp`, `disguised_zip_or_office`, `disguised_gzip`, `disguised_json`, and `disguised_http_error`. |
| **Multi-Tier Validation Modes** | Selectable `--mode`: `basic` (header-only fallback), `fast` (open + page count + rect), `standard` (default: first & last page render smoke test), and `thorough` (multi-page sampling + text + `get_displaylist()`), plus `--strict` and secondary `--qpdf-check`. |
| **Atomic Multi-Stage Repair** | `--repair` attempts verified in-place recovery (`pymupdf` clean rewrite → `qpdf` structural rebuild → optional `gs` distill) into hidden `.repairing.<pid>.tmp` files (never `.pdf`), re-renders to verify, and atomically swaps via `os.replace()`. |
| **Streaming JSONL & Resume** | `--manifest` flushes each `ValidationRecord` line-by-line during the scan so crashes or power loss never lose progress. `--resume` skips unchanged files matching `(size, mtime_ns)` and retries transient errors. |
| **Global Exact Deduplication** | `--detect-duplicates` groups valid PDFs globally via `file_size` → 64 KB SHA-256 → full SHA-256, strictly protecting the canonical keeper and isolating duplicate actions (`--dedupe-action`). |
| **Zero-Dependency Curses TUI** | Launch with `--tui` or `pdf_validator_tui.py`. Four responsive tabs (**Configure**, **Live Scan & Results**, **Duplicates**, **Actions & Export**), interactive directory browser, live telemetry, search/filter/sort, File Inspector, and on-demand single-file repair. |
| **Safety Interlocks & CI Codes** | Non-destructive 8-bucket taxonomy (`encrypted`, `skipped`, `timeout`, `crashed`, `error` are **never** deleted by default), `--dry-run`, `--backup-dir`, `--confirm-delete` interlock, and CI exit codes (`0`, `1`, `2`, `130`). |

---

## 🗺️ Architecture & Diagrams

All architecture and pipeline diagrams are maintained as Graphviz `.dot` source files in [`diagrams/`](diagrams/) and pre-rendered in both crisp vector **`.svg`** and high-DPI **`.png`** formats.

### 1. System Architecture & `ResilientWorkerPool`
<div align="center">
  <img src="diagrams/architecture.svg" alt="PDF Validator System Architecture" width="900" />
</div>

> Source & formats: [`architecture.dot`](diagrams/architecture.dot) • [`architecture.svg`](diagrams/architecture.svg) • [`architecture.png`](diagrams/architecture.png)

### 2. Per-File Validation Pipeline & Status Taxonomy
<div align="center">
  <img src="diagrams/validation_pipeline.svg" alt="Validation Pipeline and Status Taxonomy" width="900" />
</div>

> Source & formats: [`validation_pipeline.dot`](diagrams/validation_pipeline.dot) • [`validation_pipeline.svg`](diagrams/validation_pipeline.svg) • [`validation_pipeline.png`](diagrams/validation_pipeline.png)

### 3. Atomic Multi-Stage Repair-First Pipeline
<div align="center">
  <img src="diagrams/atomic_repair_flow.svg" alt="Atomic Repair Pipeline" width="880" />
</div>

> Source & formats: [`atomic_repair_flow.dot`](diagrams/atomic_repair_flow.dot) • [`atomic_repair_flow.svg`](diagrams/atomic_repair_flow.svg) • [`atomic_repair_flow.png`](diagrams/atomic_repair_flow.png)

### 4. Curses TUI Threading & 4-Tab Interactive Workflow
<div align="center">
  <img src="diagrams/tui_workflow.svg" alt="Curses TUI Architecture and Workflow" width="880" />
</div>

> Source & formats: [`tui_workflow.dot`](diagrams/tui_workflow.dot) • [`tui_workflow.svg`](diagrams/tui_workflow.svg) • [`tui_workflow.png`](diagrams/tui_workflow.png)

<details>
<summary>Regenerating Graphviz Diagrams (.dot → .svg & .png)</summary>

```bash
cd diagrams
for f in *.dot; do
  base="${f%.dot}"
  dot -Tsvg "$f" -o "${base}.svg"
  dot -Tpng -Gdpi=180 "$f" -o "${base}.png"
done
```
</details>

---

## ⚙️ Installation

### One-Line Linux Install (`curl`) — Recommended

Installs `pdf-validator` and `pdf-validator-tui` into an isolated virtual environment under `~/.local/share/pdf-validator` with symlinks in `~/.local/bin` (no `sudo` required):

```bash
curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | bash
```

<details>
<summary>Installer Options (Pin Release Tag, Custom Paths, Uninstall)</summary>

```bash
# Pin a specific release tag
curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | PDF_VALIDATOR_REF=v2.0.1 bash

# Customize install & binary directories
curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | \
  PDF_VALIDATOR_HOME="$HOME/.pdf-validator" PDF_VALIDATOR_BIN="$HOME/bin" bash

# Uninstall cleanly
curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | bash -s -- --uninstall
```
</details>

### Prerequisites
- **Python 3.10+** (Linux / POSIX recommended for full `curses` TUI and `/proc/meminfo` RAM monitoring)
- **PyMuPDF** (`pip install PyMuPDF`) — required for `fast`, `standard`, and `thorough` validation (if absent, `pdf_validator.py` gracefully falls back to `basic` header mode)
- **Optional CLI tools** (auto-detected via `PATH`):
  - `qpdf` — enables secondary `--qpdf-check` spec audits and Stage-2 structural repair
  - `gs` (Ghostscript) — enables opt-in Stage-3 repair via `--repair-tools pymupdf,qpdf,gs`

### Manual Install (Git Clone + Virtual Environment)

```bash
git clone https://github.com/danindiana/pdf_validator.git
cd pdf_validator

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Editable Package Install (Installs `pdf-validator` & `pdf-validator-tui` Commands)

```bash
pip install -e ".[all]"
```

### Optional System Tools (Debian / Ubuntu)

```bash
sudo apt-get install -y qpdf ghostscript
```

---

## 🚀 Quickstart

### 1. Launch the Full-Screen Curses TUI
```bash
python3 pdf_validator.py --tui
# Or launch directly into a live scan:
python3 pdf_validator.py --tui /path/to/pdfs --repair --detect-duplicates
```

### 2. Standard Parallel Scan (Safe Read-Only Default)
```bash
python3 pdf_validator.py /path/to/pdfs
```

### 3. Production Archival Cleanup (Repair-First + Streaming Resume + Quarantine)
```bash
python3 pdf_validator.py /path/to/pdfs \
  --mode standard \
  --repair \
  --repair-tools pymupdf,qpdf \
  --workers 16 \
  --timeout 30 \
  --manifest scan_manifest.jsonl \
  --resume scan_manifest.jsonl \
  --quarantine ./quarantined_pdfs \
  --report-dir ./pdf_reports
```

### 4. Thorough Spec Audit + Duplicate Detection + Compact JSON Summary
```bash
python3 pdf_validator.py /path/to/pdfs \
  --mode thorough \
  --qpdf-check \
  --strict \
  --detect-duplicates \
  --json-out audit_summary.json \
  --json-summary
```

### 5. Preview Destructive Actions Safely (`--dry-run`)
```bash
# Always preview before deleting or renaming!
python3 pdf_validator.py /path/to/pdfs \
  --delete \
  --backup-dir ./deleted_backups \
  --rename-messy \
  --cleanup-tmp \
  --dry-run

# Execute after reviewing (requires explicit --confirm-delete interlock)
python3 pdf_validator.py /path/to/pdfs \
  --delete \
  --backup-dir ./deleted_backups \
  --confirm-delete
```

### 6. Interactive Text Wizard (No Arguments on TTY)
```bash
python3 pdf_validator.py
# Or force wizard mode:
python3 pdf_validator.py --interactive
```

---

## 🖥️ Curses TUI Guide

Launch via `python3 pdf_validator.py --tui [path]` or `python3 pdf_validator_tui.py [path]`. The TUI uses only Python's standard library `curses` module and runs the `ResilientWorkerPool` on a background daemon thread so navigation stays fluid even during 80,000+ file scans.

### Four Interactive Tabs
1. **`1:Configure`** — Toggle modes, repair tools, workers, timeouts, size filters, dry-run, resume/output manifests, or press **`b`** to browse directories interactively.
2. **`2:Scan & Results`** — Live progress bar (`pdf/s`, ETA, RAM %), color-coded status chips, searchable/filterable/sortable results table, bottom File Inspector drawer, and on-demand single-file atomic repair (**`r`**).
3. **`3:Duplicates`** — Inspect exact SHA-256 duplicate groups with reclaimable byte counts and protected `KEEPER` vs `DUPLICATE` roles, or trigger on-demand deduplication (**`d`**).
4. **`4:Actions & Export`** — Run deferred Quarantine, typed-`DELETE` permanent removal (with optional backup dir), duplicate quarantine, categorized `.txt`/`.jsonl` export, JSON report export, and leftover `.tmp` cleanup, with a live timestamped Activity Log.

### Keyboard Shortcuts

| Scope | Key | Action |
| :--- | :--- | :--- |
| **Global** | `1`–`4`, `Tab`, `Shift+Tab` | Switch between tabs (mouse click also supported) |
| **Global** | `S` or `F5` | Start PDF validation scan |
| **Global** | `c` | Gracefully cancel active scan |
| **Global** | `?` | Open full keyboard shortcut help overlay |
| **Global** | `q` | Quit TUI (prompts if scan is running) |
| **Configure** | `↑/↓` or `j/k` | Navigate configuration fields |
| **Configure** | `Enter` / `Space` | Edit text value, cycle preset, or toggle boolean |
| **Configure** | `-` / `+` | Decrement/increment workers or timeout |
| **Configure** | `b` | Open interactive **Directory Browser** modal |
| **Results** | `f` / `F` | Cycle status filter (`all`, `problems`, `unrecoverable`, `crashed`, ...) |
| **Results** | `/` (`Esc` clears) | Incremental search across filename, path, and failure reason |
| **Results** | `o` | Cycle sort order (`arrival`, `status`, `size_desc`, `time_desc`, `name`) |
| **Results** | `Space` / `a` / `u` | Toggle file mark / Mark filtered unrecoverable / Clear marks |
| **Results** | `Enter` | Toggle File Inspector drawer |
| **Results** | `r` | Attempt on-demand atomic repair on highlighted PDF |
| **Duplicates** | `d` | Run global exact SHA-256 duplicate scan on scanned results |
| **Actions** | `Enter` | Execute selected quarantine, delete, export, or `.tmp` cleanup action |

---

## 🛡️ Non-Destructive Status Taxonomy

Every scanned file is assigned exactly one status. By default, **only `unrecoverable` files** are ever touched by `--quarantine` or `--delete`.

| Status | Meaning | Touched by `--delete` / `--quarantine`? |
| :--- | :--- | :--- |
| **`ok`** | Verified valid PDF (includes owner-password PDFs that open with `authenticate("")` and files successfully fixed via `--repair`). | **Never** |
| **`encrypted`** | Password-locked (`doc.needs_pass` and `authenticate("")` failed). Legitimate protected document. | **Never** |
| **`suspect`** | Opened and rendered cleanly in PyMuPDF, but flagged by `--strict` (MuPDF warnings / in-memory auto-repair) or `--qpdf-check` spec audit. | **Never** |
| **`skipped`** | Intentionally bypassed due to `--max-size-mb` or `--min-size-kb` size filters. | **Never** |
| **`unrecoverable`** | Confirmed broken or fake PDF (`empty_file`, `disguised_*`, unopenable, 0 pages, canvas bomb, or failed render + failed repair). | **Yes** (default target) |
| **`timeout`** | Exceeded `--timeout` wall-clock limit and worker was hard-killed (`SIGKILL`). | **No** (opt-in via `--action-include-timeouts`) |
| **`crashed`** | Triggered a C-level worker crash (`SIGSEGV`, `SIGABRT`, `OOM` — "killer PDF"). | **No** (opt-in via `--action-include-crashed`) |
| **`error`** | OS/filesystem I/O error (`PermissionError`, vanished file, etc.). | **Never** |

---

## 🔍 Validation Modes Compared

| Mode | Speed | Checks Performed | Best For |
| :--- | :--- | :--- | :--- |
| `basic` | Fastest | File size `>= 16 B`, ISO 32000 `%PDF-` within first 1024 B, disguised-file forensics (no PyMuPDF needed). | Triage on minimal machines without PyMuPDF |
| `fast` | Very Fast | Forensics + `fitz.open(..., filetype="pdf")` + encryption check + `page_count > 0` + page 1 rect sanity. | Rapid sanity sweeps on huge archives |
| **`standard`** *(default)* | Fast | Everything in `fast` + pixel-capped low-DPI (`--dpi 36`, `<= 512px`) render smoke test on **first and last page**. | **Daily production & archival validation** |
| `thorough` | Moderate | Everything in `standard` + up to 10 sampled pages (`first`, `middle`, `last`, evenly spaced) + `get_text()` + `get_displaylist()`. | Deep integrity audits (combine with `--qpdf-check`) |

---

## 📋 Complete CLI Reference

<details>
<summary>Target Discovery & Execution Options</summary>

| Flag | Default | Description |
| :--- | :--- | :--- |
| `targets` | — | One or more directories or individual PDF files |
| `-d, --directory DIR` | — | Additional target directory (repeatable) |
| `-r / --no-recursive` | `True` | Recurse into subdirectories |
| `--follow-symlinks` | `False` | Follow symlinks during discovery |
| `--include-hidden` | `False` | Include dot-prefixed files and directories |
| `--tui` | `False` | Launch full-screen Curses TUI |
| `--interactive` | `False` | Launch interactive text wizard |
| `--batch` | `False` | Strict non-interactive batch mode |
| `-v, --verbose` | `0` | Increase log verbosity (`-v` INFO, `-vv` DEBUG) |
| `-q, --quiet` | `False` | Suppress progress bar and summary output |
| `--version` | — | Print version (`2.0.1`) and exit |
</details>

<details>
<summary>Validation & Atomic Repair Options</summary>

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--mode {basic,fast,standard,thorough}` | `standard` | Validation depth |
| `--strict` | `False` | Flag MuPDF warnings or in-memory auto-repairs as `suspect` |
| `--dpi N` | `36` | Target render DPI (longest edge capped at `512px`) |
| `--max-size-mb MB` | `0` (unlimited) | Skip PDFs larger than `MB` as `skipped` |
| `--min-size-kb KB` | `0` (unlimited) | Skip non-empty PDFs smaller than `KB` as `skipped` |
| `--repair` | `False` | Attempt verified atomic repair on failing PDFs |
| `--repair-tools LIST` | `pymupdf,qpdf` | Comma-separated repair order from `pymupdf`, `qpdf`, `gs` |
| `--qpdf-check` | `False` | Run secondary `qpdf --check` spec audit |
</details>

<details>
<summary>Concurrency, Isolation & Resource Guards</summary>

| Flag | Default | Description |
| :--- | :--- | :--- |
| `-w, --workers N` | `cpu_count - 1` | Isolated `spawn` worker process count |
| `--timeout SEC` | `30.0` | Hard parent-enforced wall-clock per-file timeout |
| `--max-tasks-per-worker N` | `250` | Recycle worker process after `N` files |
| `--mem-limit-pct PCT` | `90.0` | Recycle idle workers when system RAM exceeds `PCT` (`0` disables) |
| `--no-isolation` | `False` | Single-process in-memory execution (debugging only) |
</details>

<details>
<summary>Hygiene, Deduplication, Post-Actions & Reporting</summary>

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--rename-messy` | `False` | Sanitize/shorten messy or overly long filenames in place |
| `--max-stem-len N` | `120` | Max filename stem length for `--rename-messy` |
| `--max-name-len N` | `180` | Max full filename length for `--rename-messy` |
| `--hash {sha256,sha1}` | `""` | Record cryptographic file hashes in manifest/reports |
| `--detect-duplicates` | `False` | Global two-pass size + SHA-256 exact duplicate detection |
| `--dedupe-action {none,delete,quarantine}` | `none` | Action applied strictly to duplicate copies (keeper protected) |
| `--dedupe-quarantine-dir DIR` | — | Destination folder for `--dedupe-action quarantine` |
| `--cleanup-tmp` | `False` | Find and remove leftover `.tmp` download artifacts |
| `--quarantine DIR` | — | Move `unrecoverable` PDFs into `DIR` (collision-safe) |
| `--delete` | `False` | Delete `unrecoverable` PDFs (requires `--confirm-delete`) |
| `--backup-dir DIR` | — | Copy files into `DIR` before deleting |
| `--action-include-crashed` | `False` | Include `crashed` killer PDFs in `--quarantine`/`--delete` |
| `--action-include-timeouts` | `False` | Include `timeout` PDFs in `--quarantine`/`--delete` |
| `--force-writable` | `False` | Add `u+w` on permission error during `--delete` |
| `--dry-run` | `False` | Preview all mutations without touching disk |
| `--confirm-delete`, `--yes` | `False` | Required safety interlock for non-interactive deletions |
| `--manifest PATH` | — | Stream line-flushed JSONL manifest to `PATH` |
| `--resume PATH` | — | Resume from existing JSONL manifest |
| `--resume-skip-all` | `False` | Also skip prior `timeout`/`crashed`/`error` entries on resume |
| `--json-out PATH` | — | Write consolidated JSON report to `PATH` |
| `--json-summary` | `False` | Write compact summary (counts + 50-item sample) to `--json-out` |
| `--report-dir DIR` | — | Write timestamped categorized `.txt` lists + `.jsonl` manifest to `DIR` |
| `--log-file PATH` | — | Write detailed debug log to `PATH` |
</details>

---

## 📄 Streaming JSONL Manifest & Exit Codes

Each line written to `--manifest` is a self-contained JSON object:

```json
{
  "original_path": "/data/papers/paper%201.pdf",
  "final_path": "/data/papers/paper%201.pdf",
  "status": "ok",
  "reason": "ok",
  "file_size": 482910,
  "mtime_ns": 1732992000123456789,
  "page_count": 14,
  "is_encrypted": false,
  "mupdf_repaired": false,
  "repaired": false,
  "repair_method": "",
  "warnings_count": 0,
  "warnings_sample": [],
  "renamed": false,
  "rename_note": "",
  "filename_issues": [],
  "file_hash": null,
  "hash_algo": "",
  "error": null,
  "elapsed_ms": 11
}
```

### CI-Friendly Exit Codes

| Exit Code | Meaning |
| :---: | :--- |
| **`0`** | Clean run — no `unrecoverable`, `timeout`, `crashed`, or `error` files found |
| **`1`** | Scan completed and found one or more problem files |
| **`2`** | Invalid CLI arguments or missing target path |
| **`130`** | Gracefully interrupted via `SIGINT` (`Ctrl+C`) |

---

## 🧪 Testing

The test suite in [`tests/test_pdf_validator.py`](tests/test_pdf_validator.py) verifies:
- Disguised-file forensics (`empty_file`, HTML, JPEG, PNG, ZIP, corrupt PDFs), `%20` filenames, uppercase `.PDF`, and hidden directory filtering
- Owner-password (`ok`) vs user-password (`encrypted`) encryption handling
- Global exact SHA-256 duplicate grouping, canonical keeper protection, and `.tmp` cleanup
- Streaming JSONL `--manifest` + `--resume` record reuse and `--delete` safety interlock
- Atomic `pymupdf` / `qpdf` repair verified clean with zero leftover `.tmp` files
- Live simulated **`SIGSEGV`** C-level crash detection + **`SIGKILL`** hard wall-clock timeout isolation in `ResilientWorkerPool`
- Full pseudo-terminal (`pty`) end-to-end Curses TUI rendering across all 4 tabs

```bash
python3 -m unittest discover -s tests -v
```

---

## 📜 Release Versioning & License

- Versioned under [Semantic Versioning](https://semver.org/) — see [`CHANGELOG.md`](CHANGELOG.md) for full release notes (`v2.0.0`).
- Licensed under the [MIT License](LICENSE).
