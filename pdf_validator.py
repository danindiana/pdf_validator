#!/usr/bin/env python3
"""
pdf_validator.py — Unified, crash-resilient PDF validation, repair, and auditing tool.

Consolidates and improves all legacy validator scripts into a single production-grade CLI
and interactive utility:
  - True per-worker process isolation (`spawn` + dedicated Pipes) with instant C-level
    crash detection (SIGSEGV / SIGABRT / OOM "killer PDFs") and automatic worker respawn.
  - Parent-enforced hard wall-clock per-file timeouts (kills hung C loops in libmupdf).
  - Worker recycling (`--max-tasks-per-worker`) and Linux RAM pressure monitoring.
  - Disguised-file forensics (0-byte, HTML, XML, JPEG, PNG, GIF, WebP, ZIP, GZIP).
  - Multi-tier validation (`basic`, `fast`, `standard`, `thorough`) with optional
    `--strict` auditing and secondary `qpdf --check` spec verification.
  - Safe non-destructive status taxonomy: `ok`, `encrypted`, `suspect`, `skipped`,
    `unrecoverable`, `timeout`, `crashed`, `error`. Never treats encrypted or oversized
    PDFs as corrupt/deletable.
  - Atomic repair-first pipeline (`PyMuPDF` clean rewrite -> optional `qpdf` -> optional
    `gs`), verified by re-rendering before `os.replace`.
  - Streaming line-flushed JSONL manifest with `--resume` checkpointing.
  - Global exact duplicate detection (`size` -> prefix SHA-256 -> full SHA-256).
  - Optional messy filename sanitization and leftover `.tmp` download cleanup.
  - Safe deferred post-scan actions (`--quarantine`, `--delete`, `--backup-dir`,
    `--dry-run`, `--confirm-delete` interlock) and CI-friendly exit codes.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import hashlib
import json
import logging
import multiprocessing
import multiprocessing.connection
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24 preferred import
except ImportError:
    try:
        import fitz  # type: ignore[no-redef]
    except ImportError:
        fitz = None  # type: ignore[assignment]

try:
    from tqdm import tqdm as _tqdm
except ImportError:
    _tqdm = None

try:
    import psutil as _psutil
except ImportError:
    _psutil = None


__version__ = "2.0.1"

# Exit codes (CI-friendly)
EXIT_OK = 0
EXIT_INVALID_FOUND = 1
EXIT_USAGE_ERROR = 2
EXIT_INTERRUPTED = 130

# Status constants
STATUS_OK = "ok"
STATUS_ENCRYPTED = "encrypted"
STATUS_SUSPECT = "suspect"
STATUS_SKIPPED = "skipped"
STATUS_UNRECOVERABLE = "unrecoverable"
STATUS_TIMEOUT = "timeout"
STATUS_CRASHED = "crashed"
STATUS_ERROR = "error"

ALL_STATUSES = (
    STATUS_OK,
    STATUS_ENCRYPTED,
    STATUS_SUSPECT,
    STATUS_SKIPPED,
    STATUS_UNRECOVERABLE,
    STATUS_TIMEOUT,
    STATUS_CRASHED,
    STATUS_ERROR,
)

# Statuses considered terminal when resuming a prior manifest
RESUME_TERMINAL_STATUSES = {
    STATUS_OK,
    STATUS_ENCRYPTED,
    STATUS_SUSPECT,
    STATUS_SKIPPED,
    STATUS_UNRECOVERABLE,
}

# Statuses that trigger EXIT_INVALID_FOUND
PROBLEM_STATUSES = {
    STATUS_UNRECOVERABLE,
    STATUS_TIMEOUT,
    STATUS_CRASHED,
    STATUS_ERROR,
}

# Validation modes
MODE_BASIC = "basic"
MODE_FAST = "fast"
MODE_STANDARD = "standard"
MODE_THOROUGH = "thorough"
ALL_MODES = (MODE_BASIC, MODE_FAST, MODE_STANDARD, MODE_THOROUGH)

# Filename sanitization constants
WINDOWS_BAD_CHARS = set('<>:"/\\|?*')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
WHITESPACE_RE = re.compile(r"\s+")
REPAIR_TEMP_MARKER = ".repairing."

# Canvas-bomb protection (points; 50,000 pts ~ 694 inches / 17.6 meters)
MAX_PAGE_DIMENSION_PTS = 50_000.0
MAX_RENDER_PIXELS = 512.0


# =============================================================================
# Data Models
# =============================================================================

@dataclass
class WorkerConfig:
    mode: str = MODE_STANDARD
    strict: bool = False
    dpi: int = 36
    max_size_bytes: int = 0  # 0 = unlimited
    min_size_bytes: int = 0  # 0 = no lower filter (0-byte still invalid)
    attempt_repair: bool = False
    repair_tools: tuple[str, ...] = ("pymupdf", "qpdf")
    qpdf_check: bool = False
    rename_messy: bool = False
    max_stem_len: int = 120
    max_name_len: int = 180
    hash_algo: str = ""  # "", "sha256", or "sha1"
    dry_run: bool = False
    timeout_seconds: float = 30.0


@dataclass
class ValidationRecord:
    original_path: str
    final_path: str
    status: str
    reason: str = ""
    file_size: int = 0
    mtime_ns: int = 0
    page_count: Optional[int] = None
    is_encrypted: bool = False
    mupdf_repaired: bool = False
    repaired: bool = False
    repair_method: str = ""
    warnings_count: int = 0
    warnings_sample: list[str] = field(default_factory=list)
    renamed: bool = False
    rename_note: str = ""
    filename_issues: list[str] = field(default_factory=list)
    file_hash: Optional[str] = None
    hash_algo: str = ""
    error: Optional[str] = None
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ValidationRecord":
        valid_keys = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)


@dataclass
class RunConfig:
    targets: list[Path]
    recursive: bool = True
    follow_symlinks: bool = False
    include_hidden: bool = False
    mode: str = MODE_STANDARD
    strict: bool = False
    dpi: int = 36
    max_size_mb: float = 0.0
    min_size_kb: float = 0.0
    workers: int = max(1, (os.cpu_count() or 2) - 1)
    timeout_seconds: float = 30.0
    max_tasks_per_worker: int = 250
    mem_limit_pct: float = 90.0
    attempt_repair: bool = False
    repair_tools: tuple[str, ...] = ("pymupdf", "qpdf")
    qpdf_check: bool = False
    rename_messy: bool = False
    max_stem_len: int = 120
    max_name_len: int = 180
    hash_algo: str = ""
    detect_duplicates: bool = False
    dedupe_action: str = "none"  # none, delete, quarantine
    dedupe_quarantine_dir: Optional[Path] = None
    action: str = "none"  # none, delete, quarantine
    quarantine_dir: Optional[Path] = None
    backup_dir: Optional[Path] = None
    action_include_crashed: bool = False
    action_include_timeouts: bool = False
    force_writable: bool = False
    cleanup_tmp: bool = False
    dry_run: bool = False
    confirm_delete: bool = False
    batch: bool = False
    interactive: bool = False
    tui: bool = False
    resume_manifest: Optional[Path] = None
    resume_skip_all: bool = False
    manifest_out: Optional[Path] = None
    json_out: Optional[Path] = None
    json_summary: bool = False
    report_dir: Optional[Path] = None
    log_file: Optional[Path] = None
    verbosity: int = 0
    quiet: bool = False
    no_isolation: bool = False

    def to_worker_config(self) -> WorkerConfig:
        return WorkerConfig(
            mode=self.mode,
            strict=self.strict,
            dpi=self.dpi,
            max_size_bytes=int(self.max_size_mb * 1024 * 1024) if self.max_size_mb > 0 else 0,
            min_size_bytes=int(self.min_size_kb * 1024) if self.min_size_kb > 0 else 0,
            attempt_repair=self.attempt_repair,
            repair_tools=self.repair_tools,
            qpdf_check=self.qpdf_check,
            rename_messy=self.rename_messy,
            max_stem_len=self.max_stem_len,
            max_name_len=self.max_name_len,
            hash_algo=self.hash_algo,
            dry_run=self.dry_run,
            timeout_seconds=self.timeout_seconds,
        )


# =============================================================================
# Console, Logging, and Progress Helpers
# =============================================================================

def safe_str(text: Any) -> str:
    """Ensure strings with surrogate or non-encodable characters print cleanly."""
    s = str(text)
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        return s.encode(enc, errors="replace").decode(enc, errors="replace")
    except Exception:
        return s.encode("utf-8", errors="replace").decode("utf-8", errors="replace")


def safe_print(*args: Any, **kwargs: Any) -> None:
    print(*(safe_str(a) for a in args), **kwargs)


def setup_logging(verbosity: int, quiet: bool, log_file: Optional[Path]) -> logging.Logger:
    logger = logging.getLogger("pdf_validator")
    logger.handlers.clear()
    logger.propagate = False

    if quiet:
        console_level = logging.ERROR
    elif verbosity >= 2:
        console_level = logging.DEBUG
    elif verbosity == 1:
        console_level = logging.INFO
    else:
        console_level = logging.WARNING

    logger.setLevel(logging.DEBUG if log_file else console_level)

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(console_handler)

    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        logger.addHandler(file_handler)

    return logger


class ProgressReporter:
    """Wraps tqdm if available and enabled, with a clean stdlib fallback."""

    def __init__(self, total: int, desc: str = "Validating PDFs", disable: bool = False) -> None:
        self.total = max(0, total)
        self.desc = desc
        self.disable = disable
        self.completed = 0
        self._start = time.monotonic()
        self._last_print = self._start
        self._bar = None
        if not disable and _tqdm is not None:
            self._bar = _tqdm(total=self.total, desc=desc, unit="pdf", dynamic_ncols=True)

    def update(self, n: int = 1, postfix: Optional[dict[str, Any]] = None) -> None:
        self.completed += n
        if self.disable:
            return
        if self._bar is not None:
            if postfix:
                self._bar.set_postfix(postfix, refresh=False)
            self._bar.update(n)
            return
        now = time.monotonic()
        if self.completed == self.total or (now - self._last_print) >= 2.0:
            elapsed = max(now - self._start, 1e-6)
            rate = self.completed / elapsed
            pct = (self.completed / self.total * 100.0) if self.total else 100.0
            extra = ""
            if postfix:
                extra = " | " + " ".join(f"{k}={v}" for k, v in postfix.items())
            sys.stderr.write(
                f"\r{self.desc}: {self.completed}/{self.total} ({pct:5.1f}%) "
                f"[{rate:6.1f} pdf/s]{extra}   "
            )
            sys.stderr.flush()
            self._last_print = now

    def close(self) -> None:
        if self._bar is not None:
            self._bar.close()
        elif not self.disable and self.total > 0:
            sys.stderr.write("\n")
            sys.stderr.flush()


def get_system_memory_percent() -> Optional[float]:
    """Return system RAM usage percentage (Linux /proc/meminfo or psutil)."""
    if _psutil is not None:
        try:
            return float(_psutil.virtual_memory().percent)
        except Exception:
            pass
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            values: dict[str, int] = {}
            with meminfo.open("r", encoding="ascii", errors="ignore") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                        values[parts[0].rstrip(":")] = int(parts[1])
            total = values.get("MemTotal", 0)
            avail = values.get("MemAvailable", 0)
            if total > 0:
                return (1.0 - (avail / total)) * 100.0
        except Exception:
            pass
    return None


def signal_name_from_exitcode(exitcode: Optional[int]) -> str:
    if exitcode is None:
        return "UNKNOWN"
    if exitcode < 0:
        sig_num = -exitcode
        try:
            return signal.Signals(sig_num).name
        except ValueError:
            return f"SIG{sig_num}"
    return f"EXIT_{exitcode}"


# =============================================================================
# File Discovery, Filename Forensics, Hashing & Disguised-Format Detection
# =============================================================================

def discover_pdfs(
    targets: Iterable[Path],
    recursive: bool = True,
    follow_symlinks: bool = False,
    include_hidden: bool = False,
) -> list[Path]:
    """Discover PDF files (case-insensitive) cleanly without URL-unquote bugs."""
    discovered: list[Path] = []
    seen: set[str] = set()

    for target in targets:
        if target.is_file():
            key = os.path.abspath(str(target))
            if key not in seen:
                seen.add(key)
                discovered.append(target)
            continue

        if not target.is_dir():
            continue

        for root, dirnames, filenames in os.walk(target, followlinks=follow_symlinks):
            if not include_hidden:
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            dirnames.sort()
            filenames.sort()

            for fname in filenames:
                if not include_hidden and fname.startswith("."):
                    continue
                if REPAIR_TEMP_MARKER in fname:
                    continue
                if not fname.lower().endswith(".pdf"):
                    continue
                full_path = Path(root) / fname
                if not follow_symlinks and full_path.is_symlink():
                    continue
                key = os.path.abspath(str(full_path))
                if key not in seen:
                    seen.add(key)
                    discovered.append(full_path)

            if not recursive:
                dirnames.clear()

    return discovered


def discover_tmp_files(
    targets: Iterable[Path],
    recursive: bool = True,
    include_hidden: bool = False,
) -> list[Path]:
    """Find leftover `.tmp` download artifacts (subsuming legacy cleanup.py)."""
    found: list[Path] = []
    for target in targets:
        if not target.is_dir():
            continue
        for root, dirnames, filenames in os.walk(target, followlinks=False):
            if not include_hidden:
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                if REPAIR_TEMP_MARKER in fname:
                    continue
                if fname.lower().endswith(".tmp"):
                    found.append(Path(root) / fname)
            if not recursive:
                dirnames.clear()
    return found


def inspect_filename_issues(path: Path, max_stem_len: int = 120, max_name_len: int = 180) -> list[str]:
    issues: list[str] = []
    name = path.name
    stem = path.stem

    if len(stem) > max_stem_len:
        issues.append(f"long_stem:{len(stem)}")
    if len(name) > max_name_len:
        issues.append(f"long_name:{len(name)}")
    if any(ord(ch) < 32 for ch in name):
        issues.append("control_chars")
    bad_chars = sorted({ch for ch in name if ch in WINDOWS_BAD_CHARS})
    if bad_chars:
        issues.append(f"bad_chars:{''.join(bad_chars)}")
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        issues.append(f"reserved_name:{stem.upper()}")
    if name.endswith(" ") or name.endswith("."):
        issues.append("trailing_space_or_dot")
    if "  " in name or "\t" in name:
        issues.append("irregular_whitespace")
    return issues


def sanitize_stem(stem: str, max_stem_len: int) -> str:
    s = WHITESPACE_RE.sub(" ", stem).strip()
    s = SAFE_FILENAME_RE.sub("_", s)
    s = re.sub(r"_+", "_", s).strip(" ._")
    if not s:
        s = "document"
    if s.upper() in WINDOWS_RESERVED_NAMES:
        s = f"pdf_{s}"
    if len(s) > max_stem_len:
        digest = hashlib.md5(stem.encode("utf-8", errors="ignore")).hexdigest()[:8]
        keep = max(12, max_stem_len - len(digest) - 1)
        s = f"{s[:keep].rstrip(' ._')}_{digest}"
    return s


def maybe_rename_messy_pdf(
    path: Path,
    max_stem_len: int = 120,
    max_name_len: int = 180,
    dry_run: bool = False,
) -> tuple[Path, bool, str]:
    """Sanitize and shorten a messy PDF filename in place (collision-safe)."""
    suffix = path.suffix or ".pdf"
    stem = path.stem
    issues = inspect_filename_issues(path, max_stem_len=max_stem_len, max_name_len=max_name_len)
    if not issues:
        return path, False, ""

    effective_max_stem = min(max_stem_len, max(16, max_name_len - len(suffix)))
    new_stem = sanitize_stem(stem, effective_max_stem)
    candidate_name = f"{new_stem}{suffix}"

    if candidate_name == path.name:
        return path, False, ""

    parent = path.parent
    candidate = parent / candidate_name
    counter = 1
    while candidate.exists() and candidate != path:
        tag = f"_{counter}"
        trimmed_stem = new_stem[: max(8, effective_max_stem - len(tag))].rstrip(" ._")
        candidate = parent / f"{trimmed_stem}{tag}{suffix}"
        counter += 1

    if dry_run:
        return path, False, f"dry_run: would rename to {candidate.name}"

    try:
        path.rename(candidate)
        return candidate, True, f"renamed from {path.name} -> {candidate.name}"
    except Exception as exc:
        return path, False, f"rename_failed: {exc}"


def compute_file_hash(path: Path, algo: str = "sha256", max_bytes: Optional[int] = None) -> str:
    h = hashlib.new(algo)
    remaining = max_bytes
    with path.open("rb") as f:
        while True:
            chunk_size = 1024 * 1024 if remaining is None else min(1024 * 1024, remaining)
            if chunk_size <= 0:
                break
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return h.hexdigest()


def inspect_header_forensics(path: Path) -> tuple[bool, Optional[str]]:
    """
    Read the first 1024 bytes of a file.

    Returns (has_pdf_magic, disguised_reason).
    Per PDF spec (ISO 32000), `%PDF-` may appear anywhere within the first 1024 bytes.
    """
    with path.open("rb") as f:
        head = f.read(1024)

    if not head:
        return False, "empty_file"

    if b"%PDF-" in head:
        return True, None

    # Identify common disguised non-PDF files (HTML error pages, images, archives)
    head_lower = head[:256].lstrip().lower()
    if head.startswith(b"\xff\xd8\xff") or b"JFIF" in head[:32] or b"Exif" in head[:32]:
        return False, "disguised_jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return False, "disguised_png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return False, "disguised_gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return False, "disguised_webp"
    if head.startswith(b"PK\x03\x04"):
        return False, "disguised_zip_or_office"
    if head.startswith(b"\x1f\x8b"):
        return False, "disguised_gzip"
    if head_lower.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<script")):
        return False, "disguised_html"
    if b"<html" in head_lower or b"<!doctype" in head_lower:
        return False, "disguised_html"
    if head_lower.startswith(b"<?xml"):
        return False, "disguised_xml"
    if head_lower.startswith((b"{", b"[")) and b'"' in head[:128]:
        return False, "disguised_json"
    if any(tok in head_lower for tok in (b"404 not found", b"403 forbidden", b"500 internal", b"access denied")):
        return False, "disguised_http_error"

    return False, None


# =============================================================================
# Core PDF Validation & Atomic Multi-Stage Repair
# =============================================================================

def _suppress_mupdf_noise() -> None:
    if fitz is None:
        return
    for fn_name in ("mupdf_display_errors", "mupdf_display_warnings"):
        fn = getattr(fitz.TOOLS, fn_name, None)
        if callable(fn):
            try:
                fn(False)
            except Exception:
                pass


def _reset_and_get_warnings(reset_only: bool = False) -> list[str]:
    if fitz is None:
        return []
    if reset_only:
        fn = getattr(fitz.TOOLS, "reset_mupdf_warnings", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
        return []
    fn = getattr(fitz.TOOLS, "mupdf_warnings", None)
    if callable(fn):
        try:
            raw = fn()
            if raw:
                return [line.strip() for line in str(raw).splitlines() if line.strip()]
        except Exception:
            pass
    return []


def _select_pages_to_check(page_count: int, mode: str) -> list[int]:
    if page_count <= 0:
        return []
    if mode == MODE_FAST:
        return [0]
    if mode == MODE_STANDARD:
        return [0] if page_count == 1 else [0, page_count - 1]
    # MODE_THOROUGH: all pages up to 10, else first + middle + last + evenly spaced
    if page_count <= 10:
        return list(range(page_count))
    indices = {0, page_count // 2, page_count - 1}
    step = max(1, (page_count - 1) // 7)
    for idx in range(0, page_count, step):
        indices.add(idx)
    return sorted(indices)[:10]


def _render_smoke_test(doc: Any, mode: str, dpi: int) -> tuple[bool, str]:
    """Verify page dimensions and render sampled pages safely with pixel-cap OOM guard."""
    try:
        page_count = int(doc.page_count)
    except Exception as exc:
        return False, f"page_count_error:{exc}"

    if page_count <= 0:
        return False, "zero_pages"

    page_indices = _select_pages_to_check(page_count, mode)
    for idx in page_indices:
        try:
            page = doc[idx]
            rect = page.rect
            if rect.width <= 0 or rect.height <= 0:
                return False, f"invalid_page_rect:p{idx + 1}({rect.width}x{rect.height})"
            if rect.width > MAX_PAGE_DIMENSION_PTS or rect.height > MAX_PAGE_DIMENSION_PTS:
                return False, f"canvas_bomb:p{idx + 1}({rect.width:.0f}x{rect.height:.0f})"

            if mode == MODE_FAST:
                continue

            if mode == MODE_THOROUGH:
                _ = page.get_text("text")
                _ = page.get_displaylist()

            # Cap longest pixel edge to MAX_RENDER_PIXELS to prevent OOM on poster/CAD PDFs
            max_dim = max(rect.width, rect.height)
            scale = min(dpi / 72.0, MAX_RENDER_PIXELS / max_dim) if max_dim > 0 else (dpi / 72.0)
            scale = max(scale, 0.01)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            if pix.width < 1 or pix.height < 1:
                return False, f"empty_pixmap:p{idx + 1}"
            pix = None
        except Exception as exc:
            return False, f"render_failed:p{idx + 1}:{type(exc).__name__}:{exc}"

    return True, "ok"


def _run_qpdf_check(path: Path, timeout: float) -> tuple[Optional[bool], str]:
    """Run secondary `qpdf --check` spec audit if qpdf is installed."""
    qpdf_bin = shutil.which("qpdf")
    if not qpdf_bin:
        return None, "qpdf_not_installed"
    try:
        proc = subprocess.run(
            [qpdf_bin, "--check", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=max(2.0, timeout),
            text=True,
            errors="replace",
        )
        # qpdf exit codes: 0 = no errors/warnings, 3 = warnings only, 2 = errors
        if proc.returncode == 0:
            return True, "qpdf_ok"
        if proc.returncode == 3:
            first_line = (proc.stderr.strip().splitlines() or ["qpdf warnings"])[0]
            return False, f"qpdf_warnings:{first_line[:160]}"
        first_line = (proc.stderr.strip().splitlines() or ["qpdf error"])[0]
        return False, f"qpdf_error:{first_line[:160]}"
    except subprocess.TimeoutExpired:
        return False, "qpdf_timeout"
    except Exception as exc:
        return None, f"qpdf_exec_error:{exc}"


def _verify_candidate_pdf(tmp_path: Path, mode: str, dpi: int) -> tuple[bool, int, str]:
    """Verify a repaired candidate PDF using PyMuPDF render smoke test."""
    if not tmp_path.exists() or tmp_path.stat().st_size == 0:
        return False, 0, "empty_repaired_output"
    try:
        with fitz.open(str(tmp_path), filetype="pdf") as check_doc:
            if check_doc.needs_pass and not check_doc.authenticate(""):
                return False, 0, "repaired_requires_password"
            ok, reason = _render_smoke_test(check_doc, mode=max_render_mode(mode), dpi=dpi)
            return ok, int(check_doc.page_count), reason
    except Exception as exc:
        return False, 0, f"verify_open_failed:{type(exc).__name__}:{exc}"


def max_render_mode(mode: str) -> str:
    return MODE_STANDARD if mode in (MODE_BASIC, MODE_FAST) else mode


def _atomic_replace_preserving_mode(src_tmp: Path, dst_path: Path) -> None:
    try:
        orig_mode = stat.S_IMODE(dst_path.stat().st_mode)
        os.chmod(src_tmp, orig_mode)
    except Exception:
        pass
    os.replace(src_tmp, dst_path)


def attempt_atomic_repair(
    path: Path,
    cfg: WorkerConfig,
    remaining_timeout: float,
) -> tuple[bool, str, int, str]:
    """
    Attempt atomic repair via configured tools (`pymupdf`, `qpdf`, `gs`).
    Temp files never end in `.pdf` so interrupted runs cannot leave fake PDFs behind.

    Returns (repaired_ok, method_used, page_count, detail_reason).
    """
    if cfg.dry_run:
        return False, "", 0, "repair_skipped_dry_run"

    pid = os.getpid()
    # Temp filename does NOT end with .pdf
    tmp_path = path.parent / f".{path.stem[:64]}{REPAIR_TEMP_MARKER}{pid}.tmp"
    errors: list[str] = []

    for tool in cfg.repair_tools:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

        try:
            if tool == "pymupdf" and fitz is not None:
                try:
                    with fitz.open(str(path), filetype="pdf") as doc:
                        if doc.needs_pass and not doc.authenticate(""):
                            return False, "", 0, "encrypted"
                        doc.save(str(tmp_path), garbage=4, deflate=True, clean=True)
                except Exception as exc:
                    errors.append(f"pymupdf:{type(exc).__name__}:{exc}")
                    continue

            elif tool == "qpdf":
                qpdf_bin = shutil.which("qpdf")
                if not qpdf_bin:
                    continue
                proc = subprocess.run(
                    [qpdf_bin, "--warning-exit-0", str(path), str(tmp_path)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=max(3.0, remaining_timeout),
                    text=True,
                    errors="replace",
                )
                if proc.returncode != 0:
                    msg = (proc.stderr.strip().splitlines() or [f"rc={proc.returncode}"])[0]
                    errors.append(f"qpdf:{msg[:120]}")
                    continue

            elif tool == "gs":
                gs_bin = shutil.which("gs")
                if not gs_bin:
                    continue
                proc = subprocess.run(
                    [
                        gs_bin,
                        "-q",
                        "-dNOPAUSE",
                        "-dBATCH",
                        "-dSAFER",
                        "-sDEVICE=pdfwrite",
                        "-dPDFSETTINGS=/prepress",
                        f"-sOutputFile={tmp_path}",
                        str(path),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=max(5.0, remaining_timeout),
                    text=True,
                    errors="replace",
                )
                if proc.returncode != 0:
                    msg = (proc.stderr.strip().splitlines() or [f"rc={proc.returncode}"])[0]
                    errors.append(f"gs:{msg[:120]}")
                    continue
            else:
                continue

            ok, page_count, verify_reason = _verify_candidate_pdf(tmp_path, cfg.mode, cfg.dpi)
            if ok:
                _atomic_replace_preserving_mode(tmp_path, path)
                return True, tool, page_count, f"repaired_via_{tool}"
            errors.append(f"{tool}_verify:{verify_reason}")

        except subprocess.TimeoutExpired:
            errors.append(f"{tool}:timeout")
        except Exception as exc:
            errors.append(f"{tool}:{type(exc).__name__}:{exc}")
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

    return False, "", 0, "; ".join(errors) if errors else "repair_failed"


def validate_single_file(file_path_str: str, cfg: WorkerConfig) -> ValidationRecord:
    """Validate (and optionally sanitize/repair) a single PDF file inside a worker."""
    t0 = time.monotonic()
    orig_path = Path(file_path_str)
    cur_path = orig_path

    rec = ValidationRecord(
        original_path=str(orig_path),
        final_path=str(orig_path),
        status=STATUS_ERROR,
    )

    try:
        st = cur_path.stat()
        rec.file_size = int(st.st_size)
        rec.mtime_ns = int(st.st_mtime_ns)
    except OSError as exc:
        rec.status = STATUS_ERROR
        rec.reason = f"stat_failed:{type(exc).__name__}"
        rec.error = str(exc)
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec

    rec.filename_issues = inspect_filename_issues(
        cur_path, max_stem_len=cfg.max_stem_len, max_name_len=cfg.max_name_len
    )

    if cfg.rename_messy and rec.filename_issues:
        new_path, renamed, note = maybe_rename_messy_pdf(
            cur_path,
            max_stem_len=cfg.max_stem_len,
            max_name_len=cfg.max_name_len,
            dry_run=cfg.dry_run,
        )
        cur_path = new_path
        rec.final_path = str(cur_path)
        rec.renamed = renamed
        rec.rename_note = note

    # Empty files are definitively unrecoverable
    if rec.file_size == 0:
        rec.status = STATUS_UNRECOVERABLE
        rec.reason = "empty_file"
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec

    # Non-destructive size filters (NEVER mark oversized PDFs as corrupt/deletable!)
    if cfg.max_size_bytes > 0 and rec.file_size > cfg.max_size_bytes:
        rec.status = STATUS_SKIPPED
        rec.reason = f"exceeds_max_size:{rec.file_size}"
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec
    if cfg.min_size_bytes > 0 and rec.file_size < cfg.min_size_bytes:
        rec.status = STATUS_SKIPPED
        rec.reason = f"below_min_size:{rec.file_size}"
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec

    # Header & disguised-format forensics
    try:
        has_magic, disguised_reason = inspect_header_forensics(cur_path)
    except OSError as exc:
        rec.status = STATUS_ERROR
        rec.reason = f"read_failed:{type(exc).__name__}"
        rec.error = str(exc)
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec

    if disguised_reason is not None:
        rec.status = STATUS_UNRECOVERABLE
        rec.reason = disguised_reason
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec

    # Basic mode (or automatic fallback if PyMuPDF is not installed)
    effective_mode = cfg.mode if fitz is not None else MODE_BASIC
    if effective_mode == MODE_BASIC:
        if has_magic and rec.file_size >= 16:
            rec.status = STATUS_OK
            rec.reason = "basic_header_ok" if cfg.mode == MODE_BASIC else "basic_fallback_no_pymupdf"
        else:
            rec.status = STATUS_UNRECOVERABLE
            rec.reason = "missing_pdf_header"
        if cfg.hash_algo and rec.status == STATUS_OK:
            rec.file_hash = compute_file_hash(cur_path, cfg.hash_algo)
            rec.hash_algo = cfg.hash_algo
        rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return rec

    # PyMuPDF-based validation (fast / standard / thorough)
    _reset_and_get_warnings(reset_only=True)
    open_failed_reason = ""
    render_ok = False
    render_reason = ""

    try:
        with fitz.open(str(cur_path), filetype="pdf") as doc:
            rec.is_encrypted = bool(getattr(doc, "is_encrypted", False))
            rec.mupdf_repaired = bool(getattr(doc, "is_repaired", False))

            # Owner-password PDFs open cleanly with authenticate(""); only true
            # user-password-locked PDFs are classified as `encrypted` (and kept safe).
            if getattr(doc, "needs_pass", False):
                if not doc.authenticate(""):
                    rec.status = STATUS_ENCRYPTED
                    rec.reason = "password_protected"
                    rec.page_count = None
                    if cfg.hash_algo:
                        rec.file_hash = compute_file_hash(cur_path, cfg.hash_algo)
                        rec.hash_algo = cfg.hash_algo
                    rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
                    return rec

            rec.page_count = int(doc.page_count)
            render_ok, render_reason = _render_smoke_test(doc, mode=effective_mode, dpi=cfg.dpi)
    except Exception as exc:
        open_failed_reason = f"open_failed:{type(exc).__name__}:{exc}"

    warnings = _reset_and_get_warnings(reset_only=False)
    rec.warnings_count = len(warnings)
    rec.warnings_sample = warnings[:5]

    if not open_failed_reason and render_ok:
        rec.status = STATUS_OK
        rec.reason = "ok"

        # Optional secondary qpdf --check spec audit
        if cfg.qpdf_check:
            rem = max(2.0, cfg.timeout_seconds - (time.monotonic() - t0))
            q_ok, q_reason = _run_qpdf_check(cur_path, timeout=rem)
            if q_ok is False:
                rec.status = STATUS_SUSPECT
                rec.reason = q_reason

        # Strict mode flags MuPDF auto-repairs or warnings as `suspect` (for review, not deletion)
        if cfg.strict and rec.status == STATUS_OK:
            if rec.mupdf_repaired:
                rec.status = STATUS_SUSPECT
                rec.reason = "strict:mupdf_repaired"
            elif rec.warnings_count > 0:
                rec.status = STATUS_SUSPECT
                rec.reason = f"strict:mupdf_warnings({rec.warnings_count})"
    else:
        failure_reason = open_failed_reason or render_reason
        if cfg.attempt_repair:
            rem = max(3.0, cfg.timeout_seconds - (time.monotonic() - t0))
            repaired_ok, method, new_pages, repair_detail = attempt_atomic_repair(
                cur_path, cfg=cfg, remaining_timeout=rem
            )
            if repaired_ok:
                rec.status = STATUS_OK
                rec.repaired = True
                rec.repair_method = method
                rec.page_count = new_pages
                rec.reason = f"{repair_detail} (was: {failure_reason})"
                try:
                    new_st = cur_path.stat()
                    rec.file_size = int(new_st.st_size)
                    rec.mtime_ns = int(new_st.st_mtime_ns)
                except OSError:
                    pass
            else:
                rec.status = STATUS_UNRECOVERABLE
                rec.reason = f"{failure_reason} | {repair_detail}"
        else:
            rec.status = STATUS_UNRECOVERABLE
            rec.reason = failure_reason

    if cfg.hash_algo and rec.status in (STATUS_OK, STATUS_SUSPECT, STATUS_ENCRYPTED):
        try:
            rec.file_hash = compute_file_hash(cur_path, cfg.hash_algo)
            rec.hash_algo = cfg.hash_algo
        except OSError as exc:
            rec.error = f"hash_failed:{exc}"

    rec.elapsed_ms = int((time.monotonic() - t0) * 1000)
    return rec


# =============================================================================
# Crash-Resilient Persistent `spawn` Worker Pool
# =============================================================================

def _disable_core_dumps() -> None:
    """Disable core dumps in isolated workers so C-level SIGSEGV exits immediately without writing huge dumps."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass


def _worker_loop(conn: multiprocessing.connection.Connection, cfg: WorkerConfig) -> None:
    """Long-lived isolated worker process. Runs one PDF at a time over a dedicated Pipe."""
    # Ignore SIGINT in workers so the parent owns graceful shutdown cleanly
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _disable_core_dumps()
    _suppress_mupdf_noise()

    try:
        try:
            conn.send("READY")
        except (BrokenPipeError, OSError):
            return
        while True:
            try:
                file_path_str = conn.recv()
            except EOFError:
                break
            if file_path_str is None:
                break
            record = validate_single_file(file_path_str, cfg)
            try:
                conn.send(record)
            except (BrokenPipeError, OSError):
                break
    finally:
        try:
            conn.close()
        except Exception:
            pass


@dataclass
class _WorkerSlot:
    slot_id: int
    proc: Optional[multiprocessing.Process] = None
    conn: Optional[multiprocessing.connection.Connection] = None
    busy: bool = False
    current_path: Optional[Path] = None
    started_at: float = 0.0
    tasks_done: int = 0


class ResilientWorkerPool:
    """
    Managed persistent `spawn` worker pool with:
      - Instant C-level segfault / abort / OOM detection via closed Pipe EOF + exitcode
      - Hard parent-enforced wall-clock per-file timeouts (SIGTERM -> SIGKILL)
      - Automatic per-slot respawn without losing any other in-flight files
      - Periodic worker recycling to avoid MuPDF C-heap fragmentation
      - Graceful two-stage SIGINT handling
    """

    def __init__(
        self,
        num_workers: int,
        worker_cfg: WorkerConfig,
        timeout_seconds: float = 30.0,
        max_tasks_per_worker: int = 250,
        mem_limit_pct: float = 90.0,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.num_workers = max(1, num_workers)
        self.worker_cfg = worker_cfg
        self.timeout_seconds = max(1.0, timeout_seconds)
        self.max_tasks_per_worker = max(1, max_tasks_per_worker)
        self.mem_limit_pct = mem_limit_pct
        self.logger = logger or logging.getLogger("pdf_validator")
        self._ctx = multiprocessing.get_context("spawn")
        self._slots: list[_WorkerSlot] = [_WorkerSlot(i) for i in range(self.num_workers)]
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True

    def _spawn_slot(self, slot: _WorkerSlot) -> None:
        self._kill_slot(slot)
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        proc = self._ctx.Process(
            target=_worker_loop,
            args=(child_conn, self.worker_cfg),
            daemon=True,
            name=f"pdfval-worker-{slot.slot_id}",
        )
        proc.start()
        # Critical: close child end in parent so child crash triggers immediate EOF on parent_conn!
        child_conn.close()
        slot.proc = proc
        slot.conn = parent_conn
        slot.busy = False
        slot.current_path = None
        slot.started_at = 0.0
        slot.tasks_done = 0

        # Wait for worker READY handshake so cold Python/PyMuPDF boot time never eats into per-file timeouts
        deadline = time.monotonic() + 20.0
        while not self._stop_requested and time.monotonic() < deadline:
            if parent_conn.poll(0.05):
                try:
                    if parent_conn.recv() == "READY":
                        break
                except (EOFError, OSError):
                    break
            if not proc.is_alive():
                break

    def _retire_slot_gracefully(self, slot: _WorkerSlot) -> None:
        if slot.conn is not None:
            try:
                slot.conn.send(None)
            except Exception:
                pass
            try:
                slot.conn.close()
            except Exception:
                pass
            slot.conn = None
        if slot.proc is not None:
            try:
                slot.proc.join(timeout=1.0)
                if slot.proc.is_alive():
                    slot.proc.terminate()
                    slot.proc.join(timeout=0.5)
                if slot.proc.is_alive():
                    slot.proc.kill()
                    slot.proc.join(timeout=0.5)
            except Exception:
                pass
            slot.proc = None
        slot.busy = False
        slot.current_path = None
        slot.started_at = 0.0
        slot.tasks_done = 0

    def _kill_slot(self, slot: _WorkerSlot) -> Optional[int]:
        exitcode: Optional[int] = None
        if slot.conn is not None:
            try:
                slot.conn.close()
            except Exception:
                pass
            slot.conn = None
        if slot.proc is not None:
            try:
                if slot.proc.is_alive():
                    slot.proc.terminate()
                    slot.proc.join(timeout=0.3)
                if slot.proc.is_alive():
                    slot.proc.kill()
                    slot.proc.join(timeout=1.0)
                else:
                    slot.proc.join(timeout=0.2)
                exitcode = slot.proc.exitcode
            except Exception:
                pass
            slot.proc = None
        slot.busy = False
        slot.current_path = None
        slot.started_at = 0.0
        slot.tasks_done = 0
        return exitcode

    def _make_failure_record(self, path: Path, status: str, reason: str, started_at: float) -> ValidationRecord:
        size = 0
        mtime_ns = 0
        try:
            st = path.stat()
            size = int(st.st_size)
            mtime_ns = int(st.st_mtime_ns)
        except OSError:
            pass
        return ValidationRecord(
            original_path=str(path),
            final_path=str(path),
            status=status,
            reason=reason,
            file_size=size,
            mtime_ns=mtime_ns,
            elapsed_ms=int((time.monotonic() - started_at) * 1000),
        )

    def run(
        self,
        files: list[Path],
        on_record: Optional[Callable[[ValidationRecord], None]] = None,
    ) -> Iterator[ValidationRecord]:
        pending = iter(files)
        exhausted = False
        last_mem_check = 0.0

        try:
            while True:
                # Optional system RAM guard before dispatching more work
                now = time.monotonic()
                if (
                    not exhausted
                    and not self._stop_requested
                    and self.mem_limit_pct > 0
                    and (now - last_mem_check) >= 5.0
                ):
                    last_mem_check = now
                    mem_pct = get_system_memory_percent()
                    if mem_pct is not None and mem_pct >= self.mem_limit_pct:
                        self.logger.warning(
                            "System memory high (%.1f%% >= %.1f%%); recycling idle workers.",
                            mem_pct,
                            self.mem_limit_pct,
                        )
                        for s in self._slots:
                            if not s.busy and s.proc is not None:
                                self._retire_slot_gracefully(s)

                # Fill idle slots with pending files
                if not exhausted and not self._stop_requested:
                    for slot in self._slots:
                        if slot.busy:
                            continue
                        try:
                            next_path = next(pending)
                        except StopIteration:
                            exhausted = True
                            break

                        if slot.proc is None or not slot.proc.is_alive():
                            self._spawn_slot(slot)

                        assert slot.conn is not None
                        try:
                            slot.conn.send(str(next_path))
                            slot.busy = True
                            slot.current_path = next_path
                            slot.started_at = time.monotonic()
                        except (BrokenPipeError, OSError):
                            # Respawn once and retry send
                            self._spawn_slot(slot)
                            assert slot.conn is not None
                            slot.conn.send(str(next_path))
                            slot.busy = True
                            slot.current_path = next_path
                            slot.started_at = time.monotonic()

                busy_slots = [s for s in self._slots if s.busy]
                if not busy_slots:
                    if exhausted or self._stop_requested:
                        break
                    continue

                conn_to_slot = {s.conn: s for s in busy_slots if s.conn is not None}
                ready_conns = multiprocessing.connection.wait(list(conn_to_slot.keys()), timeout=0.1)

                for conn in ready_conns:
                    slot = conn_to_slot[conn]
                    cur_path = slot.current_path
                    started = slot.started_at
                    assert cur_path is not None
                    try:
                        rec = conn.recv()
                    except (EOFError, OSError) as exc:
                        exitcode = self._kill_slot(slot)
                        sig_name = signal_name_from_exitcode(exitcode)
                        reason = f"worker_crashed:exitcode={exitcode}({sig_name}):{type(exc).__name__}"
                        self.logger.warning("Worker crashed on %s (%s)", cur_path, reason)
                        rec = self._make_failure_record(cur_path, STATUS_CRASHED, reason, started)
                        if on_record:
                            on_record(rec)
                        yield rec
                        continue

                    slot.busy = False
                    slot.current_path = None
                    slot.tasks_done += 1

                    if slot.tasks_done >= self.max_tasks_per_worker:
                        self._retire_slot_gracefully(slot)

                    if on_record:
                        on_record(rec)
                    yield rec

                # Check remaining busy slots for silent worker death or hard wall-clock timeout
                now = time.monotonic()
                for slot in self._slots:
                    if not slot.busy:
                        continue
                    cur_path = slot.current_path
                    started = slot.started_at
                    assert cur_path is not None

                    if slot.proc is None or not slot.proc.is_alive():
                        exitcode = self._kill_slot(slot)
                        sig_name = signal_name_from_exitcode(exitcode)
                        reason = f"worker_crashed:exitcode={exitcode}({sig_name})"
                        self.logger.warning("Worker died on %s (%s)", cur_path, reason)
                        rec = self._make_failure_record(cur_path, STATUS_CRASHED, reason, started)
                        if on_record:
                            on_record(rec)
                        yield rec
                    elif (now - started) >= self.timeout_seconds:
                        self.logger.warning(
                            "Hard timeout (%.1fs) killing worker on %s",
                            self.timeout_seconds,
                            cur_path,
                        )
                        self._kill_slot(slot)
                        rec = self._make_failure_record(
                            cur_path,
                            STATUS_TIMEOUT,
                            f"timeout_after_{self.timeout_seconds:.1f}s",
                            started,
                        )
                        if on_record:
                            on_record(rec)
                        yield rec
        finally:
            self.close()

    def close(self) -> None:
        for slot in self._slots:
            if slot.busy:
                self._kill_slot(slot)
            else:
                self._retire_slot_gracefully(slot)


# =============================================================================
# Manifest Resume, Duplicate Detection, Reporting & Safe Post-Actions
# =============================================================================

def load_resume_manifest(
    manifest_path: Path, skip_all: bool = False
) -> dict[str, ValidationRecord]:
    """Load prior JSONL manifest records keyed by absolute path."""
    loaded: dict[str, ValidationRecord] = {}
    if not manifest_path.exists():
        return loaded

    with manifest_path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                rec = ValidationRecord.from_dict(data)
            except Exception:
                continue
            if skip_all or rec.status in RESUME_TERMINAL_STATUSES:
                loaded[os.path.abspath(rec.original_path)] = rec
                if rec.final_path and rec.final_path != rec.original_path:
                    loaded[os.path.abspath(rec.final_path)] = rec
    return loaded


def filter_resumable_files(
    files: list[Path], prior: dict[str, ValidationRecord]
) -> tuple[list[Path], list[ValidationRecord]]:
    """Skip files whose size and mtime_ns match an already-validated manifest record."""
    to_scan: list[Path] = []
    reused: list[ValidationRecord] = []

    for path in files:
        key = os.path.abspath(str(path))
        prev = prior.get(key)
        if prev is not None and prev.mtime_ns > 0:
            try:
                st = path.stat()
                if int(st.st_size) == prev.file_size and int(st.st_mtime_ns) == prev.mtime_ns:
                    reused.append(prev)
                    continue
            except OSError:
                pass
        to_scan.append(path)

    return to_scan, reused


def detect_exact_duplicates(
    records: list[ValidationRecord],
) -> list[dict[str, Any]]:
    """
    Global two-pass exact duplicate detection across valid/encrypted/suspect PDFs.
    Groups by file_size -> 64KB SHA-256 -> full SHA-256.
    Always keeps one deterministic canonical file (`keeper`) and lists extras in `duplicates`.
    """
    candidates = [
        r for r in records
        if r.status in (STATUS_OK, STATUS_ENCRYPTED, STATUS_SUSPECT) and r.file_size > 0
    ]

    by_size: dict[int, list[ValidationRecord]] = defaultdict(list)
    for rec in candidates:
        by_size[rec.file_size].append(rec)

    by_prefix: dict[tuple[int, str], list[ValidationRecord]] = defaultdict(list)
    for size, group in by_size.items():
        if len(group) < 2:
            continue
        for rec in group:
            p = Path(rec.final_path)
            if not p.exists():
                continue
            try:
                prefix_hash = compute_file_hash(p, algo="sha256", max_bytes=65536)
                by_prefix[(size, prefix_hash)].append(rec)
            except OSError:
                continue

    by_full: dict[str, list[ValidationRecord]] = defaultdict(list)
    for (_, _), group in by_prefix.items():
        if len(group) < 2:
            continue
        for rec in group:
            p = Path(rec.final_path)
            try:
                if rec.hash_algo == "sha256" and rec.file_hash:
                    full_hash = rec.file_hash
                else:
                    full_hash = compute_file_hash(p, algo="sha256")
                    rec.file_hash = full_hash
                    rec.hash_algo = "sha256"
                by_full[full_hash].append(rec)
            except OSError:
                continue

    dup_groups: list[dict[str, Any]] = []
    for full_hash, group in by_full.items():
        if len(group) < 2:
            continue
        # Deterministic keeper: shortest path first, then lexicographical
        ordered = sorted(group, key=lambda r: (len(r.final_path), r.final_path))
        keeper = ordered[0]
        dups = ordered[1:]
        dup_groups.append({
            "sha256": full_hash,
            "file_size": keeper.file_size,
            "keeper": keeper.final_path,
            "duplicates": [d.final_path for d in dups],
        })

    dup_groups.sort(key=lambda g: (-g["file_size"] * len(g["duplicates"]), g["keeper"]))
    return dup_groups


def _unique_dest_path(dest_dir: Path, src_path: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    candidate = dest_dir / src_path.name
    if not candidate.exists():
        return candidate
    stem = src_path.stem
    suffix = src_path.suffix
    counter = 1
    while True:
        candidate = dest_dir / f"{stem}__{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _safe_unlink(path: Path, force_writable: bool = False) -> None:
    if not path.exists():
        return
    if not os.access(path.parent, os.W_OK):
        raise PermissionError(f"Parent directory not writable: {path.parent}")
    try:
        path.unlink()
    except PermissionError:
        if not force_writable:
            raise
        cur_mode = stat.S_IMODE(path.stat().st_mode)
        os.chmod(path, cur_mode | stat.S_IWUSR)
        path.unlink()


def execute_file_action(
    paths: list[Path],
    action: str,
    quarantine_dir: Optional[Path] = None,
    backup_dir: Optional[Path] = None,
    dry_run: bool = False,
    force_writable: bool = False,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """
    Execute post-scan action (`delete` or `quarantine`) safely.
    Returns (succeeded, failed).
    """
    succeeded: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []

    if action == "none" or not paths:
        return succeeded, failed

    for src in paths:
        try:
            if not src.exists():
                failed.append({"path": str(src), "error": "file_not_found"})
                continue

            if action == "quarantine":
                if quarantine_dir is None:
                    raise ValueError("quarantine_dir is required for quarantine action")
                dst = _unique_dest_path(quarantine_dir, src)
                if dry_run:
                    succeeded.append({"action": "dry_run_quarantine", "src": str(src), "dst": str(dst)})
                else:
                    shutil.move(str(src), str(dst))
                    succeeded.append({"action": "quarantined", "src": str(src), "dst": str(dst)})

            elif action == "delete":
                backed_up = ""
                if backup_dir is not None:
                    b_dst = _unique_dest_path(backup_dir, src)
                    backed_up = str(b_dst)
                    if not dry_run:
                        shutil.copy2(str(src), str(b_dst))

                if dry_run:
                    entry = {"action": "dry_run_delete", "src": str(src)}
                    if backed_up:
                        entry["backup"] = backed_up
                    succeeded.append(entry)
                else:
                    _safe_unlink(src, force_writable=force_writable)
                    entry = {"action": "deleted", "src": str(src)}
                    if backed_up:
                        entry["backup"] = backed_up
                    succeeded.append(entry)
        except Exception as exc:
            failed.append({"path": str(src), "error": f"{type(exc).__name__}:{exc}"})

    return succeeded, failed


def write_categorized_reports(
    report_dir: Path,
    records: list[ValidationRecord],
    timestamp: str,
    postaction_failures: list[dict[str, str]],
) -> dict[str, Path]:
    """Write timestamped categorized `.txt` files + `.jsonl` manifest inside `report_dir`."""
    report_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    manifest_path = report_dir / f"pdf_manifest_{timestamp}.jsonl"
    with manifest_path.open("w", encoding="utf-8") as mf:
        for rec in records:
            mf.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
    written["manifest"] = manifest_path

    buckets: dict[str, list[ValidationRecord]] = {s: [] for s in ALL_STATUSES}
    repaired_recs: list[ValidationRecord] = []
    renamed_recs: list[ValidationRecord] = []

    for rec in records:
        buckets.setdefault(rec.status, []).append(rec)
        if rec.repaired:
            repaired_recs.append(rec)
        if rec.renamed:
            renamed_recs.append(rec)

    for status, items in buckets.items():
        if not items:
            continue
        p = report_dir / f"pdf_{status}_{timestamp}.txt"
        with p.open("w", encoding="utf-8") as f:
            for r in items:
                extra = f" | {r.reason}" if r.reason and status != STATUS_OK else ""
                f.write(f"{r.final_path}{extra}\n")
        written[status] = p

    if repaired_recs:
        p = report_dir / f"pdf_repaired_{timestamp}.txt"
        with p.open("w", encoding="utf-8") as f:
            for r in repaired_recs:
                f.write(f"{r.final_path} | method={r.repair_method} | {r.reason}\n")
        written["repaired"] = p

    if renamed_recs:
        p = report_dir / f"pdf_renamed_{timestamp}.txt"
        with p.open("w", encoding="utf-8") as f:
            for r in renamed_recs:
                f.write(f"{r.original_path} -> {r.final_path}\n")
        written["renamed"] = p

    if postaction_failures:
        p = report_dir / f"pdf_postaction_failures_{timestamp}.txt"
        with p.open("w", encoding="utf-8") as f:
            for item in postaction_failures:
                f.write(f"{item['path']} | {item['error']}\n")
        written["postaction_failures"] = p

    return written


def build_json_report(
    cfg: RunConfig,
    records: list[ValidationRecord],
    dup_groups: list[dict[str, Any]],
    action_ok: list[dict[str, str]],
    action_fail: list[dict[str, str]],
    dedupe_ok: list[dict[str, str]],
    dedupe_fail: list[dict[str, str]],
    elapsed_sec: float,
    summary_only: bool = False,
) -> dict[str, Any]:
    counts = Counter(r.status for r in records)
    repaired_count = sum(1 for r in records if r.repaired)
    renamed_count = sum(1 for r in records if r.renamed)
    mupdf_repaired_count = sum(1 for r in records if r.mupdf_repaired)
    reason_counts = Counter(r.reason for r in records if r.status != STATUS_OK and r.reason)

    payload: dict[str, Any] = {
        "version": __version__,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "targets": [str(t) for t in cfg.targets],
        "mode": cfg.mode,
        "strict": cfg.strict,
        "dry_run": cfg.dry_run,
        "elapsed_seconds": round(elapsed_sec, 3),
        "files_per_second": round(len(records) / max(elapsed_sec, 1e-6), 2),
        "total_files": len(records),
        "counts": {s: counts.get(s, 0) for s in ALL_STATUSES},
        "repaired_count": repaired_count,
        "mupdf_auto_repaired_count": mupdf_repaired_count,
        "renamed_count": renamed_count,
        "duplicate_groups_count": len(dup_groups),
        "duplicate_files_count": sum(len(g["duplicates"]) for g in dup_groups),
        "top_failure_reasons": dict(reason_counts.most_common(25)),
        "post_action": {
            "action": cfg.action,
            "succeeded_count": len(action_ok),
            "failed_count": len(action_fail),
        },
        "dedupe_action": {
            "action": cfg.dedupe_action,
            "succeeded_count": len(dedupe_ok),
            "failed_count": len(dedupe_fail),
        },
    }

    if summary_only:
        problems = [r.to_dict() for r in records if r.status in PROBLEM_STATUSES]
        payload["problem_sample"] = problems[:50]
        payload["duplicate_groups_sample"] = dup_groups[:50]
    else:
        payload["records"] = [r.to_dict() for r in records]
        payload["duplicate_groups"] = dup_groups
        payload["post_action"]["succeeded"] = action_ok
        payload["post_action"]["failed"] = action_fail
        payload["dedupe_action"]["succeeded"] = dedupe_ok
        payload["dedupe_action"]["failed"] = dedupe_fail

    return payload


def print_summary(
    cfg: RunConfig,
    records: list[ValidationRecord],
    dup_groups: list[dict[str, Any]],
    action_ok: list[dict[str, str]],
    action_fail: list[dict[str, str]],
    dedupe_ok: list[dict[str, str]],
    dedupe_fail: list[dict[str, str]],
    elapsed_sec: float,
    resumed_count: int = 0,
) -> None:
    total = len(records)
    counts = Counter(r.status for r in records)
    repaired_count = sum(1 for r in records if r.repaired)
    mupdf_repaired_count = sum(1 for r in records if r.mupdf_repaired)
    renamed_count = sum(1 for r in records if r.renamed)
    rate = total / max(elapsed_sec, 1e-6)

    def pct(n: int) -> str:
        return f"{(n / total * 100.0):5.1f}%" if total else "  0.0%"

    safe_print("\n" + "=" * 68)
    safe_print(f"PDF VALIDATION SUMMARY  (mode={cfg.mode}{' [strict]' if cfg.strict else ''})")
    safe_print("=" * 68)
    safe_print(f"Total PDFs      : {total:,}  ({elapsed_sec:.2f}s | {rate:.1f} pdf/s)")
    if resumed_count:
        safe_print(f"Reused (resume) : {resumed_count:,}")
    safe_print("-" * 68)
    for status in ALL_STATUSES:
        n = counts.get(status, 0)
        if n > 0 or status in (STATUS_OK, STATUS_UNRECOVERABLE):
            safe_print(f"  {status:<15}: {n:>8,}  ({pct(n)})")
    safe_print("-" * 68)
    if repaired_count:
        safe_print(f"  Repaired (disk) : {repaired_count:,}")
    if mupdf_repaired_count:
        safe_print(f"  MuPDF auto-fix  : {mupdf_repaired_count:,}  (opened cleanly in memory)")
    if renamed_count:
        safe_print(f"  Renamed (messy) : {renamed_count:,}")
    if cfg.detect_duplicates:
        dup_files = sum(len(g["duplicates"]) for g in dup_groups)
        reclaim_mb = sum(g["file_size"] * len(g["duplicates"]) for g in dup_groups) / (1024 * 1024)
        safe_print(f"  Duplicates      : {dup_files:,} files in {len(dup_groups):,} groups ({reclaim_mb:.2f} MB)")

    reason_counts = Counter(r.reason for r in records if r.status in PROBLEM_STATUSES and r.reason)
    if reason_counts:
        safe_print("\nTop failure reasons:")
        for reason, cnt in reason_counts.most_common(10):
            safe_print(f"  [{cnt:>5}] {reason}")

    problem_recs = [r for r in records if r.status in PROBLEM_STATUSES]
    if problem_recs:
        sample_n = min(15, len(problem_recs))
        safe_print(f"\nSample problem files ({sample_n} of {len(problem_recs)}):")
        for r in problem_recs[:sample_n]:
            safe_print(f"  [{r.status.upper()}] {r.final_path} — {r.reason}")

    if action_ok or action_fail:
        safe_print(
            f"\nPost-scan action ({cfg.action}{', DRY-RUN' if cfg.dry_run else ''}): "
            f"{len(action_ok)} succeeded, {len(action_fail)} failed"
        )
    if dedupe_ok or dedupe_fail:
        safe_print(
            f"Dedupe action ({cfg.dedupe_action}{', DRY-RUN' if cfg.dry_run else ''}): "
            f"{len(dedupe_ok)} succeeded, {len(dedupe_fail)} failed"
        )
    safe_print("=" * 68)


# =============================================================================
# Interactive Wizard (safe defaults: destructive options ALWAYS default to No)
# =============================================================================

def _prompt_str(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    raw = input(f"{prompt}{suffix}: ").strip()
    return raw if raw else default


def _prompt_bool(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        raw = input(f"{prompt} ({hint}): ").strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        safe_print("Please enter 'y' or 'n'.")


def _prompt_int(prompt: str, default: int, min_val: int = 1) -> int:
    while True:
        raw = _prompt_str(prompt, str(default))
        try:
            val = int(raw)
            if val >= min_val:
                return val
        except ValueError:
            pass
        safe_print(f"Please enter an integer >= {min_val}.")


def configure_interactive(cfg: RunConfig) -> RunConfig:
    safe_print(f"\n=== PDF Validator v{__version__} (Interactive Mode) ===")
    default_dir = str(cfg.targets[0]) if cfg.targets else os.getcwd()
    while True:
        target_str = _prompt_str("Directory or PDF file to scan", default_dir)
        target_path = Path(target_str).expanduser()
        if target_path.exists():
            cfg.targets = [target_path]
            break
        safe_print(f"Path does not exist: {target_path}")

    cfg.recursive = _prompt_bool("Scan subdirectories recursively?", default=cfg.recursive)

    mode_in = _prompt_str(
        f"Validation mode ({'/'.join(ALL_MODES)})", default=cfg.mode
    ).lower()
    if mode_in in ALL_MODES:
        cfg.mode = mode_in

    cfg.strict = _prompt_bool("Strict mode (flag MuPDF warnings/auto-repairs as suspect)?", default=cfg.strict)
    cfg.attempt_repair = _prompt_bool("Attempt atomic repair on broken PDFs before failing?", default=True)
    cfg.rename_messy = _prompt_bool("Sanitize/shorten messy filenames in place?", default=cfg.rename_messy)
    cfg.detect_duplicates = _prompt_bool("Detect exact duplicate PDFs (SHA-256)?", default=cfg.detect_duplicates)
    cfg.workers = _prompt_int("Worker processes", default=cfg.workers, min_val=1)
    cfg.timeout_seconds = float(_prompt_int("Per-file timeout (seconds)", default=int(cfg.timeout_seconds), min_val=5))
    cfg.dry_run = _prompt_bool("Dry-run (do not modify/move/delete any files)?", default=cfg.dry_run)

    if _prompt_bool("Save categorized reports + JSONL manifest?", default=False):
        rep_dir = _prompt_str("Report output directory", default="./pdf_reports")
        cfg.report_dir = Path(rep_dir).expanduser()

    safe_print("\nConfiguration summary:")
    safe_print(f"  Target     : {cfg.targets[0]}")
    safe_print(f"  Recursive  : {cfg.recursive}")
    safe_print(f"  Mode       : {cfg.mode}{' (strict)' if cfg.strict else ''}")
    safe_print(f"  Repair     : {cfg.attempt_repair} ({','.join(cfg.repair_tools)})")
    safe_print(f"  Rename     : {cfg.rename_messy}")
    safe_print(f"  Dedupe     : {cfg.detect_duplicates}")
    safe_print(f"  Workers    : {cfg.workers} | Timeout: {cfg.timeout_seconds:.0f}s")
    safe_print(f"  Dry-run    : {cfg.dry_run}")
    if not _prompt_bool("\nProceed with scan?", default=True):
        safe_print("Aborted.")
        sys.exit(EXIT_OK)
    return cfg


def interactive_post_scan_prompt(
    cfg: RunConfig, actionable_paths: list[Path]
) -> tuple[str, Optional[Path]]:
    if not actionable_paths:
        return "none", None

    safe_print(
        f"\nFound {len(actionable_paths)} unrecoverable PDF(s) "
        "(encrypted, skipped, timeout, and crashed files are excluded for safety)."
    )
    choice = _prompt_str("Post-scan action for unrecoverable files (none/quarantine/delete)", "none").lower()
    if choice in ("q", "quarantine", "move"):
        q_dir = Path(_prompt_str("Quarantine directory", "./quarantined_pdfs")).expanduser()
        return "quarantine", q_dir
    if choice in ("d", "delete"):
        if _prompt_bool(
            f"PERMANENTLY DELETE {len(actionable_paths)} unrecoverable file(s)?", default=False
        ):
            confirm = input("Type DELETE to confirm: ").strip()
            if confirm == "DELETE":
                return "delete", None
        safe_print("Deletion cancelled.")
    return "none", None


# =============================================================================
# CLI Argument Parsing & Main Orchestration
# =============================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdf_validator.py",
        description=(
            "Crash-resilient PDF validator, repairer, and auditor. "
            "Run with no arguments on a terminal to launch interactive mode."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "targets",
        nargs="*",
        type=Path,
        help="One or more directories or PDF files to validate.",
    )
    parser.add_argument(
        "-d", "--directory",
        dest="extra_dirs",
        action="append",
        type=Path,
        default=[],
        help="Additional directory to scan (for compatibility with legacy scripts).",
    )
    parser.add_argument(
        "-r", "--recursive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Recurse into subdirectories (use --no-recursive to scan top level only).",
    )
    parser.add_argument("--follow-symlinks", action="store_true", help="Follow symlinks when scanning.")
    parser.add_argument("--include-hidden", action="store_true", help="Include hidden files/directories (.*).")

    # Validation depth & tuning
    val_group = parser.add_argument_group("Validation & Repair")
    val_group.add_argument(
        "--mode",
        choices=ALL_MODES,
        default=MODE_STANDARD,
        help="Validation depth: basic (header), fast (open+pages), standard (first/last render), thorough (multi-page+text+displaylist).",
    )
    val_group.add_argument(
        "--strict",
        action="store_true",
        help="Flag PDFs with MuPDF warnings or in-memory auto-repairs as 'suspect' (not deleted).",
    )
    val_group.add_argument("--dpi", type=int, default=36, help="Target DPI for render smoke test.")
    val_group.add_argument(
        "--max-size-mb",
        type=float,
        default=0.0,
        help="Skip PDFs larger than this many MB as 'skipped' (0 = unlimited; never deleted).",
    )
    val_group.add_argument(
        "--min-size-kb",
        type=float,
        default=0.0,
        help="Skip non-empty PDFs smaller than this many KB as 'skipped' (0 = unlimited).",
    )
    val_group.add_argument(
        "--repair",
        action="store_true",
        help="Attempt atomic repair on failing PDFs before marking unrecoverable.",
    )
    val_group.add_argument(
        "--repair-tools",
        default="pymupdf,qpdf",
        help="Comma-separated repair pipeline order from: pymupdf, qpdf, gs.",
    )
    val_group.add_argument(
        "--qpdf-check",
        action="store_true",
        help="Run secondary `qpdf --check` spec audit (flags violations as 'suspect').",
    )

    # Concurrency & isolation
    proc_group = parser.add_argument_group("Concurrency & Crash Isolation")
    proc_group.add_argument(
        "-w", "--workers",
        type=int,
        default=max(1, (os.cpu_count() or 2) - 1),
        help="Number of isolated worker processes.",
    )
    proc_group.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Hard per-file wall-clock timeout in seconds (kills hung workers).",
    )
    proc_group.add_argument(
        "--max-tasks-per-worker",
        type=int,
        default=250,
        help="Recycle each worker process after N files to prevent MuPDF memory bloat.",
    )
    proc_group.add_argument(
        "--mem-limit-pct",
        type=float,
        default=90.0,
        help="Recycle idle workers when system RAM exceeds this percentage (0 = disabled).",
    )
    proc_group.add_argument(
        "--no-isolation",
        action="store_true",
        help="Run in-process (single-threaded, no segfault/timeout protection; debugging only).",
    )

    # Hygiene & Deduplication
    hyg_group = parser.add_argument_group("Filename Hygiene, Deduplication & Cleanup")
    hyg_group.add_argument(
        "--rename-messy",
        action="store_true",
        help="Sanitize/shorten messy or overly long PDF filenames in place.",
    )
    hyg_group.add_argument("--max-stem-len", type=int, default=120, help="Max filename stem length for --rename-messy.")
    hyg_group.add_argument("--max-name-len", type=int, default=180, help="Max full filename length for --rename-messy.")
    hyg_group.add_argument(
        "--hash",
        dest="hash_algo",
        choices=("", "sha256", "sha1"),
        default="",
        help="Compute and record file hashes in manifest/reports.",
    )
    hyg_group.add_argument(
        "--detect-duplicates",
        action="store_true",
        help="Detect exact duplicate valid PDFs globally via size + SHA-256.",
    )
    hyg_group.add_argument(
        "--dedupe-action",
        choices=("none", "delete", "quarantine"),
        default="none",
        help="Optional post-scan action for duplicate copies (never touches canonical keeper).",
    )
    hyg_group.add_argument(
        "--dedupe-quarantine-dir",
        type=Path,
        default=None,
        help="Destination folder when --dedupe-action quarantine is used.",
    )
    hyg_group.add_argument(
        "--cleanup-tmp",
        action="store_true",
        help="Find and remove leftover `.tmp` download artifacts (honors --dry-run).",
    )

    # Post-scan actions
    act_group = parser.add_argument_group("Post-Scan Actions (Unrecoverable PDFs Only by Default)")
    mx = act_group.add_mutually_exclusive_group()
    mx.add_argument("--delete", action="store_true", help="Delete unrecoverable PDFs after scan.")
    mx.add_argument("--quarantine", type=Path, default=None, help="Move unrecoverable PDFs into DIR after scan.")
    act_group.add_argument("--backup-dir", type=Path, default=None, help="Copy files to DIR before deleting.")
    act_group.add_argument(
        "--action-include-crashed",
        action="store_true",
        help="Also include C-level crashed ('killer') PDFs in --quarantine/--delete.",
    )
    act_group.add_argument(
        "--action-include-timeouts",
        action="store_true",
        help="Also include timed-out PDFs in --quarantine/--delete.",
    )
    act_group.add_argument(
        "--force-writable",
        action="store_true",
        help="Retry permission errors during --delete by adding user write permission.",
    )
    act_group.add_argument("--dry-run", action="store_true", help="Preview all mutations without modifying disk.")
    act_group.add_argument(
        "--confirm-delete", "--yes",
        dest="confirm_delete",
        action="store_true",
        help="Required safety interlock when using --delete or --dedupe-action delete non-interactively.",
    )

    # Output, Resume & Execution Mode
    out_group = parser.add_argument_group("Output, Manifests & Execution Mode")
    out_group.add_argument("--manifest", type=Path, default=None, help="Stream JSONL manifest to PATH.")
    out_group.add_argument("--resume", type=Path, default=None, help="Resume from an existing JSONL manifest.")
    out_group.add_argument(
        "--resume-skip-all",
        action="store_true",
        help="When resuming, also skip prior timeout/crashed/error records instead of retrying them.",
    )
    out_group.add_argument("--json-out", type=Path, default=None, help="Write consolidated JSON report to PATH.")
    out_group.add_argument(
        "--json-summary",
        action="store_true",
        help="Write compact JSON summary (counts + 50-item sample) to --json-out.",
    )
    out_group.add_argument(
        "--report-dir",
        type=Path,
        default=None,
        help="Write timestamped categorized `.txt` reports + `.jsonl` manifest inside DIR.",
    )
    out_group.add_argument("--log-file", type=Path, default=None, help="Write detailed debug log to PATH.")
    out_group.add_argument("--batch", action="store_true", help="Non-interactive batch mode.")
    out_group.add_argument("--interactive", action="store_true", help="Launch interactive text wizard.")
    out_group.add_argument("--tui", action="store_true", help="Launch full-screen interactive terminal UI (curses).")
    out_group.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity (-v INFO, -vv DEBUG).")
    out_group.add_argument("-q", "--quiet", action="store_true", help="Suppress progress bar and non-error logs.")
    out_group.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def parse_config(argv: Optional[list[str]] = None) -> RunConfig:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    targets = [p.expanduser() for p in (*args.targets, *args.extra_dirs)]
    raw_tools = tuple(t.strip().lower() for t in args.repair_tools.split(",") if t.strip())
    valid_tools = {"pymupdf", "qpdf", "gs"}
    for t in raw_tools:
        if t not in valid_tools:
            parser.error(f"Invalid repair tool '{t}'. Choose from: pymupdf, qpdf, gs.")

    action = "none"
    if args.delete:
        action = "delete"
    elif args.quarantine is not None:
        action = "quarantine"

    if args.dedupe_action == "quarantine" and args.dedupe_quarantine_dir is None:
        parser.error("--dedupe-quarantine-dir is required when --dedupe-action=quarantine.")
    if args.dedupe_action != "none":
        args.detect_duplicates = True

    no_cli_targets = len(targets) == 0
    enter_interactive = (not args.tui) and (
        args.interactive or (no_cli_targets and not args.batch and sys.stdin.isatty())
    )

    if no_cli_targets and not enter_interactive and not args.tui:
        parser.error("Provide at least one target directory/file (or run with --interactive or --tui).")

    cfg = RunConfig(
        targets=targets,
        recursive=args.recursive,
        follow_symlinks=args.follow_symlinks,
        include_hidden=args.include_hidden,
        mode=args.mode,
        strict=args.strict,
        dpi=max(10, args.dpi),
        max_size_mb=max(0.0, args.max_size_mb),
        min_size_kb=max(0.0, args.min_size_kb),
        workers=max(1, args.workers),
        timeout_seconds=max(1.0, args.timeout),
        max_tasks_per_worker=max(1, args.max_tasks_per_worker),
        mem_limit_pct=max(0.0, args.mem_limit_pct),
        attempt_repair=args.repair,
        repair_tools=raw_tools or ("pymupdf",),
        qpdf_check=args.qpdf_check,
        rename_messy=args.rename_messy,
        max_stem_len=max(20, args.max_stem_len),
        max_name_len=max(30, args.max_name_len),
        hash_algo=args.hash_algo,
        detect_duplicates=args.detect_duplicates,
        dedupe_action=args.dedupe_action,
        dedupe_quarantine_dir=args.dedupe_quarantine_dir.expanduser() if args.dedupe_quarantine_dir else None,
        action=action,
        quarantine_dir=args.quarantine.expanduser() if args.quarantine else None,
        backup_dir=args.backup_dir.expanduser() if args.backup_dir else None,
        action_include_crashed=args.action_include_crashed,
        action_include_timeouts=args.action_include_timeouts,
        force_writable=args.force_writable,
        cleanup_tmp=args.cleanup_tmp,
        dry_run=args.dry_run,
        confirm_delete=args.confirm_delete,
        batch=args.batch,
        interactive=enter_interactive,
        tui=args.tui,
        resume_manifest=args.resume.expanduser() if args.resume else None,
        resume_skip_all=args.resume_skip_all,
        manifest_out=args.manifest.expanduser() if args.manifest else None,
        json_out=args.json_out.expanduser() if args.json_out else None,
        json_summary=args.json_summary,
        report_dir=args.report_dir.expanduser() if args.report_dir else None,
        log_file=args.log_file.expanduser() if args.log_file else None,
        verbosity=args.verbose,
        quiet=args.quiet,
        no_isolation=args.no_isolation,
    )

    # Safety interlock: never delete in non-interactive mode without --confirm-delete (unless --dry-run)
    wants_delete = cfg.action == "delete" or cfg.dedupe_action == "delete"
    if wants_delete and not cfg.dry_run and not cfg.interactive and not cfg.confirm_delete:
        parser.error(
            "Refusing to delete files without --confirm-delete (or pass --dry-run to preview)."
        )

    return cfg


def run_validation(cfg: RunConfig) -> int:
    logger = setup_logging(cfg.verbosity, cfg.quiet, cfg.log_file)

    if cfg.interactive:
        cfg = configure_interactive(cfg)

    missing_targets = [t for t in cfg.targets if not t.exists()]
    if missing_targets:
        for t in missing_targets:
            logger.error("Target does not exist: %s", t)
        return EXIT_USAGE_ERROR

    if fitz is None and cfg.mode != MODE_BASIC:
        logger.warning("PyMuPDF (fitz) is not installed; falling back to 'basic' header validation.")

    # Optional leftover `.tmp` download cleanup
    if cfg.cleanup_tmp:
        tmp_files = discover_tmp_files(cfg.targets, recursive=cfg.recursive, include_hidden=cfg.include_hidden)
        if tmp_files:
            safe_print(f"Found {len(tmp_files)} leftover .tmp file(s).")
            allow_tmp_delete = cfg.dry_run or cfg.confirm_delete or (
                cfg.interactive and _prompt_bool(f"Delete {len(tmp_files)} .tmp file(s)?", default=False)
            )
            if allow_tmp_delete:
                ok_t, fail_t = execute_file_action(
                    tmp_files, action="delete", dry_run=cfg.dry_run, force_writable=cfg.force_writable
                )
                safe_print(
                    f".tmp cleanup{' (DRY-RUN)' if cfg.dry_run else ''}: "
                    f"{len(ok_t)} removed, {len(fail_t)} failed."
                )
            else:
                safe_print("Skipped .tmp deletion (pass --confirm-delete or --dry-run).")

    t_start = time.monotonic()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    all_files = discover_pdfs(
        cfg.targets,
        recursive=cfg.recursive,
        follow_symlinks=cfg.follow_symlinks,
        include_hidden=cfg.include_hidden,
    )

    if not all_files:
        safe_print("No PDF files found.")
        return EXIT_OK

    # Resume support
    reused_records: list[ValidationRecord] = []
    files_to_scan = all_files
    if cfg.resume_manifest is not None:
        prior = load_resume_manifest(cfg.resume_manifest, skip_all=cfg.resume_skip_all)
        files_to_scan, reused_records = filter_resumable_files(all_files, prior)
        logger.info("Resume: %d reused, %d remaining to scan.", len(reused_records), len(files_to_scan))

    # Open streaming JSONL manifest if requested
    manifest_fp = None
    manifest_path = cfg.manifest_out
    if manifest_path is not None:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        # If resuming into the exact same manifest file, append; otherwise write fresh + reused
        same_as_resume = (
            cfg.resume_manifest is not None
            and os.path.abspath(str(manifest_path)) == os.path.abspath(str(cfg.resume_manifest))
        )
        mode = "a" if same_as_resume else "w"
        manifest_fp = manifest_path.open(mode, encoding="utf-8")
        if not same_as_resume:
            for prev_rec in reused_records:
                manifest_fp.write(json.dumps(prev_rec.to_dict(), ensure_ascii=False) + "\n")
            manifest_fp.flush()

    records: list[ValidationRecord] = list(reused_records)
    live_counts: Counter[str] = Counter(r.status for r in reused_records)
    interrupted = False
    sigint_count = 0
    pool: Optional[ResilientWorkerPool] = None

    def _handle_sigint(signum: int, frame: Any) -> None:
        nonlocal interrupted, sigint_count
        sigint_count += 1
        interrupted = True
        if sigint_count == 1:
            safe_print("\nInterrupt received — stopping gracefully and saving progress (Ctrl+C again to force exit)...")
            if pool is not None:
                pool.request_stop()
        else:
            if pool is not None:
                pool.close()
            sys.exit(EXIT_INTERRUPTED)

    prev_sigint = signal.signal(signal.SIGINT, _handle_sigint)
    progress = ProgressReporter(
        total=len(files_to_scan),
        desc=f"Validating ({cfg.mode})",
        disable=cfg.quiet or len(files_to_scan) == 0,
    )

    def _on_record(rec: ValidationRecord) -> None:
        records.append(rec)
        live_counts[rec.status] += 1
        if manifest_fp is not None:
            manifest_fp.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
            manifest_fp.flush()
        bad = sum(live_counts[s] for s in PROBLEM_STATUSES)
        progress.update(1, postfix={"ok": live_counts[STATUS_OK], "bad": bad})

    worker_cfg = cfg.to_worker_config()

    try:
        if files_to_scan:
            if cfg.no_isolation:
                _suppress_mupdf_noise()
                for p in files_to_scan:
                    if interrupted:
                        break
                    rec = validate_single_file(str(p), worker_cfg)
                    _on_record(rec)
            else:
                effective_workers = min(cfg.workers, len(files_to_scan))
                pool = ResilientWorkerPool(
                    num_workers=effective_workers,
                    worker_cfg=worker_cfg,
                    timeout_seconds=cfg.timeout_seconds,
                    max_tasks_per_worker=cfg.max_tasks_per_worker,
                    mem_limit_pct=cfg.mem_limit_pct,
                    logger=logger,
                )
                for _ in pool.run(files_to_scan, on_record=_on_record):
                    pass
    finally:
        progress.close()
        signal.signal(signal.SIGINT, prev_sigint)
        if manifest_fp is not None:
            manifest_fp.close()

    # Duplicate detection (global exact SHA-256)
    dup_groups: list[dict[str, Any]] = []
    if cfg.detect_duplicates and not interrupted:
        dup_groups = detect_exact_duplicates(records)

    # Determine actionable broken files (strictly unrecoverable unless user opted into crashed/timeouts)
    actionable_statuses = {STATUS_UNRECOVERABLE}
    if cfg.action_include_crashed:
        actionable_statuses.add(STATUS_CRASHED)
    if cfg.action_include_timeouts:
        actionable_statuses.add(STATUS_TIMEOUT)

    actionable_paths = [
        Path(r.final_path) for r in records if r.status in actionable_statuses
    ]

    # Interactive deferred post-scan prompt if no action was pre-selected
    if cfg.interactive and cfg.action == "none" and not interrupted:
        chosen_action, chosen_qdir = interactive_post_scan_prompt(cfg, actionable_paths)
        cfg.action = chosen_action
        cfg.quarantine_dir = chosen_qdir

    action_ok: list[dict[str, str]] = []
    action_fail: list[dict[str, str]] = []
    if cfg.action != "none" and not interrupted:
        action_ok, action_fail = execute_file_action(
            actionable_paths,
            action=cfg.action,
            quarantine_dir=cfg.quarantine_dir,
            backup_dir=cfg.backup_dir,
            dry_run=cfg.dry_run,
            force_writable=cfg.force_writable,
        )

    dedupe_ok: list[dict[str, str]] = []
    dedupe_fail: list[dict[str, str]] = []
    if cfg.dedupe_action != "none" and dup_groups and not interrupted:
        dup_paths = [Path(p) for g in dup_groups for p in g["duplicates"]]
        dedupe_ok, dedupe_fail = execute_file_action(
            dup_paths,
            action=cfg.dedupe_action,
            quarantine_dir=cfg.dedupe_quarantine_dir,
            backup_dir=cfg.backup_dir,
            dry_run=cfg.dry_run,
            force_writable=cfg.force_writable,
        )

    elapsed_sec = time.monotonic() - t_start

    # Write optional reports
    if cfg.report_dir is not None:
        written = write_categorized_reports(
            cfg.report_dir, records, timestamp, postaction_failures=action_fail + dedupe_fail
        )
        if not cfg.quiet:
            safe_print(f"Reports written to: {cfg.report_dir} ({len(written)} files)")

    if cfg.json_out is not None:
        cfg.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = build_json_report(
            cfg=cfg,
            records=records,
            dup_groups=dup_groups,
            action_ok=action_ok,
            action_fail=action_fail,
            dedupe_ok=dedupe_ok,
            dedupe_fail=dedupe_fail,
            elapsed_sec=elapsed_sec,
            summary_only=cfg.json_summary,
        )
        with cfg.json_out.open("w", encoding="utf-8") as jf:
            json.dump(payload, jf, indent=2, ensure_ascii=False)
        if not cfg.quiet:
            safe_print(f"JSON report written to: {cfg.json_out}")

    if not cfg.quiet:
        print_summary(
            cfg=cfg,
            records=records,
            dup_groups=dup_groups,
            action_ok=action_ok,
            action_fail=action_fail,
            dedupe_ok=dedupe_ok,
            dedupe_fail=dedupe_fail,
            elapsed_sec=elapsed_sec,
            resumed_count=len(reused_records),
        )

    if interrupted:
        return EXIT_INTERRUPTED

    has_problems = any(r.status in PROBLEM_STATUSES for r in records)
    return EXIT_INVALID_FOUND if has_problems else EXIT_OK


def main(argv: Optional[list[str]] = None) -> int:
    try:
        cfg = parse_config(argv)
        if cfg.tui:
            import pdf_validator_tui

            has_targets = bool(cfg.targets)
            if not cfg.targets:
                cfg.targets = [Path.cwd()]
            return pdf_validator_tui.launch_tui(initial_cfg=cfg, auto_start=has_targets)
        return run_validation(cfg)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
