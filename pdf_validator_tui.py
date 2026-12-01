#!/usr/bin/env python3
"""
pdf_validator_tui.py — Zero-dependency full-screen Curses TUI for pdf_validator.py.

Features:
  - Works out of the box in standard Python 3.10+ (stdlib `curses`, no external TUI packages).
  - 4 interactive tabs: Configure, Live Scan & Results, Duplicates, Actions & Export.
  - Built-in interactive Directory Browser modal (`b` on Configure tab).
  - Non-blocking background `ResilientWorkerPool` execution with live progress bar,
    throughput (pdf/s), ETA, system RAM %, and live color-coded status counters.
  - Filterable, searchable, sortable results table with file inspector drawer and
    on-demand single-file atomic repair (`r`).
  - Safe deferred Quarantine / Delete (typed DELETE confirmation) / Backup / Export / `.tmp` cleanup.
  - Full keyboard (arrows + vim j/k) and mouse click/scroll support, plus resize safety.
"""

from __future__ import annotations

import curses
import json
import os
import signal
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import pdf_validator as pv


TAB_CONFIGURE = 0
TAB_RESULTS = 1
TAB_DUPLICATES = 2
TAB_ACTIONS = 3

TAB_NAMES = (
    "1:Configure",
    "2:Scan & Results",
    "3:Duplicates",
    "4:Actions & Export",
)

FILTER_MODES = (
    "all",
    "problems",
    pv.STATUS_UNRECOVERABLE,
    pv.STATUS_CRASHED,
    pv.STATUS_TIMEOUT,
    pv.STATUS_SUSPECT,
    pv.STATUS_ENCRYPTED,
    "repaired",
    pv.STATUS_OK,
    pv.STATUS_SKIPPED,
    pv.STATUS_ERROR,
)

SORT_MODES = (
    "arrival",
    "status",
    "size_desc",
    "time_desc",
    "name",
)

REPAIR_TOOL_PRESETS = (
    ("pymupdf", "qpdf"),
    ("pymupdf",),
    ("pymupdf", "qpdf", "gs"),
    ("qpdf",),
)

STATUS_ORDER = {
    pv.STATUS_CRASHED: 0,
    pv.STATUS_UNRECOVERABLE: 1,
    pv.STATUS_TIMEOUT: 2,
    pv.STATUS_ERROR: 3,
    pv.STATUS_SUSPECT: 4,
    pv.STATUS_ENCRYPTED: 5,
    pv.STATUS_SKIPPED: 6,
    pv.STATUS_OK: 7,
}

STATUS_BADGE = {
    pv.STATUS_OK: "OK",
    pv.STATUS_ENCRYPTED: "ENCRYPTED",
    pv.STATUS_SUSPECT: "SUSPECT",
    pv.STATUS_SKIPPED: "SKIPPED",
    pv.STATUS_UNRECOVERABLE: "UNRECOV",
    pv.STATUS_TIMEOUT: "TIMEOUT",
    pv.STATUS_CRASHED: "CRASHED",
    pv.STATUS_ERROR: "ERROR",
}


# =============================================================================
# Formatting Helpers
# =============================================================================

def format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f}K"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f}M"
    return f"{n / (1024 * 1024 * 1024):.2f}G"


def format_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h:d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def truncate_middle(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    left = (max_len - 3) // 2
    right = max_len - 3 - left
    return f"{text[:left]}...{text[-right:]}" if right > 0 else f"{text[:max_len - 3]}..."


def truncate_end(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    """Safely write clipped text to a curses window without raising on boundary writes."""
    try:
        max_y, max_x = win.getmaxyx()
    except curses.error:
        return
    if y < 0 or y >= max_y or x >= max_x:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    avail = max_x - x
    if avail <= 0 or not text:
        return
    # Avoid writing into the absolute bottom-right cell which raises curses.error on some terminals
    if y == max_y - 1 and len(text) >= avail:
        text = text[: max(0, avail - 1)]
    else:
        text = text[:avail]
    if not text:
        return
    clean = text.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    try:
        win.addstr(y, x, clean, attr)
    except curses.error:
        pass


def draw_hline(win: Any, y: int, x: int, width: int, ch: str = "─", attr: int = 0) -> None:
    if width > 0:
        safe_addstr(win, y, x, ch * width, attr)


def draw_box(win: Any, y: int, x: int, h: int, w: int, title: str = "", attr: int = 0) -> None:
    if h < 2 or w < 2:
        return
    safe_addstr(win, y, x, "┌" + "─" * (w - 2) + "┐", attr)
    for row in range(y + 1, y + h - 1):
        safe_addstr(win, row, x, "│", attr)
        safe_addstr(win, row, x + w - 1, "│", attr)
    safe_addstr(win, y + h - 1, x, "└" + "─" * (w - 2) + "┘", attr)
    if title and w > 6:
        label = f" {truncate_end(title, w - 6)} "
        safe_addstr(win, y, x + 2, label, attr | curses.A_BOLD)


# =============================================================================
# Background Scan Engine Controller
# =============================================================================

@dataclass
class ScanState:
    phase: str = "idle"  # idle, discovering, scanning, deduping, done, cancelled, error
    error_message: str = ""
    total_files: int = 0
    reused_count: int = 0
    completed_files: int = 0
    start_time: float = 0.0
    end_time: float = 0.0
    records: list[pv.ValidationRecord] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    repaired_count: int = 0
    renamed_count: int = 0
    dup_groups: list[dict[str, Any]] = field(default_factory=list)
    revision: int = 0


class ScanController:
    """Manages non-blocking background PDF validation and duplicate detection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = ScanState()
        self._thread: Optional[threading.Thread] = None
        self._pool: Optional[pv.ResilientWorkerPool] = None
        self._stop_flag = threading.Event()

    def is_running(self) -> bool:
        with self._lock:
            return self.state.phase in ("discovering", "scanning", "deduping")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            st = self.state
            elapsed = (
                (st.end_time - st.start_time)
                if st.end_time > 0
                else (time.monotonic() - st.start_time if st.start_time > 0 else 0.0)
            )
            return {
                "phase": st.phase,
                "error_message": st.error_message,
                "total_files": st.total_files,
                "reused_count": st.reused_count,
                "completed_files": st.completed_files,
                "elapsed": max(0.0, elapsed),
                "counts": dict(st.counts),
                "repaired_count": st.repaired_count,
                "renamed_count": st.renamed_count,
                "records_len": len(st.records),
                "dup_groups_len": len(st.dup_groups),
                "revision": st.revision,
            }

    def get_records_copy(self) -> list[pv.ValidationRecord]:
        with self._lock:
            return list(self.state.records)

    def get_dup_groups_copy(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.state.dup_groups)

    def replace_record(self, original_path: str, new_rec: pv.ValidationRecord) -> None:
        with self._lock:
            for idx, r in enumerate(self.state.records):
                if r.original_path == original_path or r.final_path == original_path:
                    old = self.state.records[idx]
                    self.state.counts[old.status] = max(0, self.state.counts[old.status] - 1)
                    self.state.records[idx] = new_rec
                    self.state.counts[new_rec.status] += 1
                    if new_rec.repaired and not old.repaired:
                        self.state.repaired_count += 1
                    self.state.revision += 1
                    break

    def start_scan(self, cfg: pv.RunConfig) -> bool:
        if self.is_running():
            return False
        self._stop_flag.clear()
        with self._lock:
            self.state = ScanState(
                phase="discovering",
                start_time=time.monotonic(),
                revision=self.state.revision + 1,
            )
        self._thread = threading.Thread(
            target=self._run_worker,
            args=(cfg,),
            daemon=True,
            name="pdfval-tui-scan",
        )
        self._thread.start()
        return True

    def start_dedupe_only(self) -> bool:
        if self.is_running():
            return False
        with self._lock:
            if not self.state.records:
                return False
            self.state.phase = "deduping"
            self.state.revision += 1
        self._thread = threading.Thread(
            target=self._run_dedupe_worker,
            daemon=True,
            name="pdfval-tui-dedupe",
        )
        self._thread.start()
        return True

    def cancel(self) -> None:
        self._stop_flag.set()
        pool = self._pool
        if pool is not None:
            pool.request_stop()

    def shutdown(self) -> None:
        self.cancel()
        pool = self._pool
        if pool is not None:
            try:
                pool.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_dedupe_worker(self) -> None:
        try:
            recs = self.get_records_copy()
            groups = pv.detect_exact_duplicates(recs)
            with self._lock:
                self.state.dup_groups = groups
                self.state.phase = "done"
                self.state.revision += 1
        except Exception as exc:
            with self._lock:
                self.state.phase = "error"
                self.state.error_message = f"Dedupe failed: {exc}"
                self.state.revision += 1

    def _run_worker(self, cfg: pv.RunConfig) -> None:
        manifest_fp = None
        try:
            missing = [t for t in cfg.targets if not t.exists()]
            if missing:
                with self._lock:
                    self.state.phase = "error"
                    self.state.error_message = f"Target does not exist: {missing[0]}"
                    self.state.end_time = time.monotonic()
                    self.state.revision += 1
                return

            all_files = pv.discover_pdfs(
                cfg.targets,
                recursive=cfg.recursive,
                follow_symlinks=cfg.follow_symlinks,
                include_hidden=cfg.include_hidden,
            )

            reused_records: list[pv.ValidationRecord] = []
            files_to_scan = all_files
            if cfg.resume_manifest is not None and cfg.resume_manifest.exists():
                prior = pv.load_resume_manifest(cfg.resume_manifest, skip_all=cfg.resume_skip_all)
                files_to_scan, reused_records = pv.filter_resumable_files(all_files, prior)

            if cfg.manifest_out is not None:
                cfg.manifest_out.parent.mkdir(parents=True, exist_ok=True)
                same_as_resume = (
                    cfg.resume_manifest is not None
                    and os.path.abspath(str(cfg.manifest_out))
                    == os.path.abspath(str(cfg.resume_manifest))
                )
                manifest_fp = cfg.manifest_out.open("a" if same_as_resume else "w", encoding="utf-8")
                if not same_as_resume:
                    for r in reused_records:
                        manifest_fp.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")
                    manifest_fp.flush()

            with self._lock:
                self.state.phase = "scanning"
                self.state.total_files = len(all_files)
                self.state.reused_count = len(reused_records)
                self.state.completed_files = len(reused_records)
                self.state.records = list(reused_records)
                self.state.counts = Counter(r.status for r in reused_records)
                self.state.repaired_count = sum(1 for r in reused_records if r.repaired)
                self.state.renamed_count = sum(1 for r in reused_records if r.renamed)
                self.state.revision += 1

            def _record_cb(rec: pv.ValidationRecord) -> None:
                if manifest_fp is not None:
                    manifest_fp.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
                    manifest_fp.flush()
                with self._lock:
                    self.state.records.append(rec)
                    self.state.completed_files += 1
                    self.state.counts[rec.status] += 1
                    if rec.repaired:
                        self.state.repaired_count += 1
                    if rec.renamed:
                        self.state.renamed_count += 1
                    self.state.revision += 1

            worker_cfg = cfg.to_worker_config()

            if files_to_scan and not self._stop_flag.is_set():
                if cfg.no_isolation:
                    pv._suppress_mupdf_noise()
                    for p in files_to_scan:
                        if self._stop_flag.is_set():
                            break
                        _record_cb(pv.validate_single_file(str(p), worker_cfg))
                else:
                    eff_workers = min(cfg.workers, len(files_to_scan))
                    pool = pv.ResilientWorkerPool(
                        num_workers=eff_workers,
                        worker_cfg=worker_cfg,
                        timeout_seconds=cfg.timeout_seconds,
                        max_tasks_per_worker=cfg.max_tasks_per_worker,
                        mem_limit_pct=cfg.mem_limit_pct,
                    )
                    self._pool = pool
                    try:
                        for _ in pool.run(files_to_scan, on_record=_record_cb):
                            if self._stop_flag.is_set():
                                pool.request_stop()
                    finally:
                        self._pool = None

            if cfg.detect_duplicates and not self._stop_flag.is_set():
                with self._lock:
                    self.state.phase = "deduping"
                    self.state.revision += 1
                groups = pv.detect_exact_duplicates(self.get_records_copy())
                with self._lock:
                    self.state.dup_groups = groups
                    self.state.revision += 1

            with self._lock:
                self.state.phase = "cancelled" if self._stop_flag.is_set() else "done"
                self.state.end_time = time.monotonic()
                self.state.revision += 1
        except Exception as exc:
            with self._lock:
                self.state.phase = "error"
                self.state.error_message = f"{type(exc).__name__}: {exc}"
                self.state.end_time = time.monotonic()
                self.state.revision += 1
        finally:
            if manifest_fp is not None:
                try:
                    manifest_fp.close()
                except Exception:
                    pass


# =============================================================================
# Curses TUI Application
# =============================================================================

class PDFValidatorTUI:
    def __init__(self, initial_cfg: Optional[pv.RunConfig] = None) -> None:
        if initial_cfg is not None:
            self.cfg = initial_cfg
        else:
            self.cfg = pv.RunConfig(targets=[Path.cwd()])
        if not self.cfg.targets:
            self.cfg.targets = [Path.cwd()]

        self.controller = ScanController()
        self.active_tab = TAB_CONFIGURE
        self.running = True

        # Configure tab cursor
        self.cfg_cursor = 0
        self.cfg_scroll = 0

        # Results tab state
        self.filter_idx = 0  # "all"
        self.sort_idx = 0  # "arrival"
        self.search_query = ""
        self.res_cursor = 0
        self.res_scroll = 0
        self.show_inspector = True
        self.marked_paths: set[str] = set()
        self._cached_rev = -1
        self._cached_filter_key: tuple[Any, ...] = ()
        self._filtered_records: list[pv.ValidationRecord] = []

        # Duplicates tab state
        self.dup_cursor = 0
        self.dup_scroll = 0

        # Actions tab state
        self.act_cursor = 0
        self.action_include_crashed = self.cfg.action_include_crashed
        self.action_include_timeouts = self.cfg.action_include_timeouts
        self.activity_log: list[str] = []

        # Toast banner & RAM telemetry cache
        self.toast_msg = ""
        self.toast_until = 0.0
        self._last_ram_check = 0.0
        self._ram_pct: Optional[float] = None

        # Color pair IDs initialized in _init_colors
        self.C_ACCENT = 0
        self.C_OK = 0
        self.C_WARN = 0
        self.C_ERR = 0
        self.C_MAG = 0
        self.C_SEL = 0
        self.C_DIM = 0

    def _log_activity(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.activity_log.append(f"[{ts}] {msg}")
        if len(self.activity_log) > 200:
            self.activity_log = self.activity_log[-200:]

    def _set_toast(self, msg: str, duration: float = 4.0) -> None:
        self.toast_msg = msg
        self.toast_until = time.monotonic() + duration
        self._log_activity(msg)

    def _init_colors(self) -> None:
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK

        curses.init_pair(1, curses.COLOR_CYAN, bg)
        curses.init_pair(2, curses.COLOR_GREEN, bg)
        curses.init_pair(3, curses.COLOR_YELLOW, bg)
        curses.init_pair(4, curses.COLOR_RED, bg)
        curses.init_pair(5, curses.COLOR_MAGENTA, bg)
        curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_BLUE)
        curses.init_pair(7, curses.COLOR_WHITE, bg)

        self.C_ACCENT = curses.color_pair(1) | curses.A_BOLD
        self.C_OK = curses.color_pair(2)
        self.C_WARN = curses.color_pair(3)
        self.C_ERR = curses.color_pair(4) | curses.A_BOLD
        self.C_MAG = curses.color_pair(5) | curses.A_BOLD
        self.C_SEL = curses.color_pair(6) | curses.A_BOLD
        self.C_DIM = curses.color_pair(7) | curses.A_DIM

    def _status_attr(self, status: str) -> int:
        if status == pv.STATUS_OK:
            return self.C_OK
        if status in (pv.STATUS_ENCRYPTED, pv.STATUS_SUSPECT, pv.STATUS_SKIPPED, pv.STATUS_TIMEOUT):
            return self.C_WARN
        if status == pv.STATUS_CRASHED:
            return self.C_MAG
        if status in (pv.STATUS_UNRECOVERABLE, pv.STATUS_ERROR):
            return self.C_ERR
        return 0

    # -------------------------------------------------------------------------
    # Configuration Items Definition
    # -------------------------------------------------------------------------

    def _config_items(self) -> list[dict[str, Any]]:
        target_str = str(self.cfg.targets[0]) if self.cfg.targets else str(Path.cwd())
        return [
            {
                "key": "target",
                "label": "Target Path",
                "value": target_str,
                "type": "path",
                "hint": "Directory or PDF file (Enter=edit, b=browse folder)",
            },
            {
                "key": "recursive",
                "label": "Recursive Scan",
                "value": self.cfg.recursive,
                "type": "bool",
                "hint": "Traverse subdirectories recursively",
            },
            {
                "key": "include_hidden",
                "label": "Include Hidden Files",
                "value": self.cfg.include_hidden,
                "type": "bool",
                "hint": "Scan hidden files/directories starting with '.'",
            },
            {
                "key": "mode",
                "label": "Validation Mode",
                "value": self.cfg.mode,
                "type": "cycle",
                "choices": pv.ALL_MODES,
                "hint": "basic | fast | standard (first+last render) | thorough (multi-page+text)",
            },
            {
                "key": "strict",
                "label": "Strict Audit Mode",
                "value": self.cfg.strict,
                "type": "bool",
                "hint": "Flag MuPDF warnings or in-memory auto-repairs as 'suspect'",
            },
            {
                "key": "attempt_repair",
                "label": "Atomic Repair-First",
                "value": self.cfg.attempt_repair,
                "type": "bool",
                "hint": "Attempt verified atomic repair before marking PDFs unrecoverable",
            },
            {
                "key": "repair_tools",
                "label": "Repair Tool Order",
                "value": ",".join(self.cfg.repair_tools),
                "type": "cycle_tools",
                "hint": "Order of repair tools: pymupdf, qpdf, gs",
            },
            {
                "key": "qpdf_check",
                "label": "Secondary qpdf --check",
                "value": self.cfg.qpdf_check,
                "type": "bool",
                "hint": "Run `qpdf --check` spec audit (flags violations as 'suspect')",
            },
            {
                "key": "workers",
                "label": "Worker Processes",
                "value": self.cfg.workers,
                "type": "int",
                "min": 1,
                "max": 128,
                "hint": "Isolated spawn worker processes (-/+ or Enter to edit)",
            },
            {
                "key": "timeout_seconds",
                "label": "Per-File Timeout (s)",
                "value": int(self.cfg.timeout_seconds),
                "type": "int",
                "min": 2,
                "max": 600,
                "hint": "Hard wall-clock timeout; kills hung workers (-/+ or Enter)",
            },
            {
                "key": "max_size_mb",
                "label": "Max Size Skip (MB)",
                "value": self.cfg.max_size_mb,
                "type": "float",
                "hint": "Skip PDFs larger than N MB as 'skipped' (0 = unlimited; never deleted)",
            },
            {
                "key": "detect_duplicates",
                "label": "Detect Exact Duplicates",
                "value": self.cfg.detect_duplicates,
                "type": "bool",
                "hint": "Global two-pass size + SHA-256 duplicate detection",
            },
            {
                "key": "rename_messy",
                "label": "Sanitize Messy Names",
                "value": self.cfg.rename_messy,
                "type": "bool",
                "hint": "Shorten/sanitize long or illegal PDF filenames in place",
            },
            {
                "key": "dry_run",
                "label": "Dry-Run (Read-Only)",
                "value": self.cfg.dry_run,
                "type": "bool",
                "hint": "Preview renames, repairs, quarantine, and deletes without mutating disk",
            },
            {
                "key": "resume_manifest",
                "label": "Resume Manifest (.jsonl)",
                "value": str(self.cfg.resume_manifest) if self.cfg.resume_manifest else "",
                "type": "opt_path",
                "hint": "Optional existing manifest JSONL to skip unchanged validated PDFs",
            },
            {
                "key": "manifest_out",
                "label": "Stream Manifest Out",
                "value": str(self.cfg.manifest_out) if self.cfg.manifest_out else "",
                "type": "opt_path",
                "hint": "Optional JSONL path flushed line-by-line during scan",
            },
        ]

    # -------------------------------------------------------------------------
    # Filtered & Sorted Results Cache
    # -------------------------------------------------------------------------

    def _get_filtered_records(self) -> list[pv.ValidationRecord]:
        snap = self.controller.snapshot()
        filt = FILTER_MODES[self.filter_idx]
        sort_mode = SORT_MODES[self.sort_idx]
        fkey = (filt, sort_mode, self.search_query.lower())
        if snap["revision"] == self._cached_rev and fkey == self._cached_filter_key:
            return self._filtered_records

        recs = self.controller.get_records_copy()
        q = self.search_query.strip().lower()

        filtered: list[pv.ValidationRecord] = []
        for r in recs:
            if filt == "problems":
                if r.status not in pv.PROBLEM_STATUSES:
                    continue
            elif filt == "repaired":
                if not r.repaired:
                    continue
            elif filt != "all":
                if r.status != filt:
                    continue

            if q:
                hay = f"{r.final_path} {r.original_path} {r.reason} {r.status}".lower()
                if q not in hay:
                    continue
            filtered.append(r)

        if sort_mode == "status":
            filtered.sort(key=lambda r: (STATUS_ORDER.get(r.status, 99), r.final_path))
        elif sort_mode == "size_desc":
            filtered.sort(key=lambda r: (-r.file_size, r.final_path))
        elif sort_mode == "time_desc":
            filtered.sort(key=lambda r: (-r.elapsed_ms, r.final_path))
        elif sort_mode == "name":
            filtered.sort(key=lambda r: Path(r.final_path).name.lower())

        self._filtered_records = filtered
        self._cached_rev = snap["revision"]
        self._cached_filter_key = fkey
        if self._filtered_records:
            self.res_cursor = min(self.res_cursor, len(self._filtered_records) - 1)
        else:
            self.res_cursor = 0
            self.res_scroll = 0
        return self._filtered_records

    def _get_actionable_paths(self) -> list[Path]:
        if self.marked_paths:
            return [Path(p) for p in sorted(self.marked_paths)]
        statuses = {pv.STATUS_UNRECOVERABLE}
        if self.action_include_crashed:
            statuses.add(pv.STATUS_CRASHED)
        if self.action_include_timeouts:
            statuses.add(pv.STATUS_TIMEOUT)
        return [
            Path(r.final_path)
            for r in self.controller.get_records_copy()
            if r.status in statuses
        ]

    # -------------------------------------------------------------------------
    # Main Loop
    # -------------------------------------------------------------------------

    def run(self, auto_start: bool = False) -> int:
        return curses.wrapper(self._main, auto_start)

    def _main(self, stdscr: Any, auto_start: bool) -> int:
        self.stdscr = stdscr
        curses.curs_set(0)
        stdscr.keypad(True)
        stdscr.timeout(100)  # 10 Hz responsive redraw while scanning
        self._init_colors()

        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except Exception:
            pass

        self._log_activity(f"PDF Validator TUI v{pv.__version__} ready.")
        if auto_start:
            self._start_scan()

        try:
            while self.running:
                self._refresh_ram_if_due()
                self._render(stdscr)
                try:
                    ch = stdscr.getch()
                except KeyboardInterrupt:
                    if self.controller.is_running():
                        self.controller.cancel()
                        self._set_toast("Cancelling active scan...")
                    else:
                        self.running = False
                    continue

                if ch == -1:
                    continue
                self._handle_key(stdscr, ch)
        finally:
            self.controller.shutdown()

        return pv.EXIT_OK

    def _refresh_ram_if_due(self) -> None:
        now = time.monotonic()
        if now - self._last_ram_check >= 2.0:
            self._last_ram_check = now
            self._ram_pct = pv.get_system_memory_percent()

    def _start_scan(self) -> None:
        if self.controller.is_running():
            self._set_toast("A scan is already running. Press 'c' to cancel it first.")
            return
        target = self.cfg.targets[0]
        if not target.exists():
            self._set_toast(f"Target path does not exist: {target}")
            return
        self.marked_paths.clear()
        self.res_cursor = 0
        self.res_scroll = 0
        self.dup_cursor = 0
        self.dup_scroll = 0
        self.active_tab = TAB_RESULTS
        self.controller.start_scan(self.cfg)
        self._set_toast(f"Started {self.cfg.mode} scan on {target}")

    # -------------------------------------------------------------------------
    # Rendering
    # -------------------------------------------------------------------------

    def _render(self, stdscr: Any) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 12 or w < 50:
            safe_addstr(stdscr, 0, 0, f"Terminal too small ({w}x{h}). Resize to >= 50x12.", self.C_ERR)
            stdscr.refresh()
            return

        snap = self.controller.snapshot()
        self._render_header(stdscr, w, snap)

        body_y = 2
        body_h = h - 4  # Reserve row 0-1 header, row h-2 toast/status, row h-1 footer
        if self.active_tab == TAB_CONFIGURE:
            self._render_configure_tab(stdscr, body_y, body_h, w, snap)
        elif self.active_tab == TAB_RESULTS:
            self._render_results_tab(stdscr, body_y, body_h, w, snap)
        elif self.active_tab == TAB_DUPLICATES:
            self._render_duplicates_tab(stdscr, body_y, body_h, w, snap)
        elif self.active_tab == TAB_ACTIONS:
            self._render_actions_tab(stdscr, body_y, body_h, w, snap)

        self._render_footer(stdscr, h, w, snap)
        stdscr.refresh()

    def _render_header(self, stdscr: Any, w: int, snap: dict[str, Any]) -> None:
        title = f" PDF VALIDATOR v{pv.__version__} "
        safe_addstr(stdscr, 0, 0, title, self.C_SEL)
        x = len(title) + 1

        for idx, name in enumerate(TAB_NAMES):
            label = f" {name} "
            attr = self.C_SEL if idx == self.active_tab else self.C_ACCENT
            safe_addstr(stdscr, 0, x, label, attr)
            x += len(label) + 1

        # Right-aligned live phase pill
        phase = snap["phase"]
        if phase == "scanning":
            tot = max(1, snap["total_files"])
            pct = snap["completed_files"] / tot * 100.0
            pill = f" SCANNING {pct:4.1f}% "
            p_attr = self.C_WARN | curses.A_BOLD
        elif phase == "discovering":
            pill = " DISCOVERING... "
            p_attr = self.C_WARN | curses.A_BOLD
        elif phase == "deduping":
            pill = " DEDUPING... "
            p_attr = self.C_MAG
        elif phase == "done":
            pill = " DONE "
            p_attr = self.C_OK | curses.A_BOLD
        elif phase == "cancelled":
            pill = " STOPPED "
            p_attr = self.C_WARN | curses.A_BOLD
        elif phase == "error":
            pill = " ERROR "
            p_attr = self.C_ERR
        else:
            pill = " IDLE "
            p_attr = self.C_DIM

        help_hint = " [?] Help "
        rx = w - len(help_hint) - len(pill) - 1
        if rx > x:
            safe_addstr(stdscr, 0, rx, pill, p_attr)
            safe_addstr(stdscr, 0, w - len(help_hint), help_hint, self.C_DIM)

        draw_hline(stdscr, 1, 0, w, "─", self.C_DIM)

    def _render_configure_tab(
        self, stdscr: Any, y: int, h: int, w: int, snap: dict[str, Any]
    ) -> None:
        items = self._config_items()
        box_h = max(6, h - 3)
        draw_box(stdscr, y, 0, box_h, w, "Scan Configuration (Enter/Space=Edit, b=Browse, S/F5=Start Scan)", self.C_ACCENT)

        inner_h = box_h - 2
        if self.cfg_cursor < self.cfg_scroll:
            self.cfg_scroll = self.cfg_cursor
        elif self.cfg_cursor >= self.cfg_scroll + inner_h:
            self.cfg_scroll = self.cfg_cursor - inner_h + 1

        label_w = min(26, w // 3)
        val_w = max(16, w - label_w - 8)

        for row_idx in range(inner_h):
            item_idx = self.cfg_scroll + row_idx
            if item_idx >= len(items):
                break
            item = items[item_idx]
            ry = y + 1 + row_idx
            selected = item_idx == self.cfg_cursor

            if item["type"] == "bool":
                val_str = "[x] Enabled" if item["value"] else "[ ] Disabled"
                val_attr = self.C_OK if item["value"] else self.C_DIM
            else:
                raw_v = str(item["value"]) if item["value"] != "" else "(none)"
                val_str = truncate_middle(raw_v, val_w)
                val_attr = self.C_ACCENT if item["value"] != "" else self.C_DIM

            prefix = "▸ " if selected else "  "
            line_text = f"{prefix}{item['label']:<{label_w}} : {val_str}"
            if selected:
                safe_addstr(stdscr, ry, 2, line_text.ljust(w - 4), self.C_SEL)
            else:
                safe_addstr(stdscr, ry, 2, f"{prefix}{item['label']:<{label_w}} : ", 0)
                safe_addstr(stdscr, ry, 2 + len(prefix) + label_w + 3, val_str, val_attr)

        # Hint box at bottom of configure tab
        hint_y = y + box_h
        cur_item = items[self.cfg_cursor]
        draw_box(stdscr, hint_y, 0, 3, w, "Option Details", self.C_DIM)
        safe_addstr(stdscr, hint_y + 1, 2, truncate_end(cur_item["hint"], w - 4), 0)

    def _render_results_tab(
        self, stdscr: Any, y: int, h: int, w: int, snap: dict[str, Any]
    ) -> None:
        # 1. Telemetry & Progress Panel (5 rows)
        tel_h = 5
        draw_box(stdscr, y, 0, tel_h, w, "Live Telemetry & Status", self.C_ACCENT)

        tot = snap["total_files"]
        done = snap["completed_files"]
        elapsed = snap["elapsed"]
        rate = done / max(elapsed, 1e-6) if done > 0 else 0.0
        pct = (done / tot) if tot > 0 else (1.0 if snap["phase"] == "done" else 0.0)
        eta_str = format_duration((tot - done) / rate) if (rate > 0 and tot > done) else "--:--"
        ram_str = f"RAM:{self._ram_pct:4.0f}%" if self._ram_pct is not None else ""

        stats_right = f" {done:,}/{tot:,} ({pct * 100:5.1f}%) | {rate:5.1f} pdf/s | {format_duration(elapsed)} ETA {eta_str} {ram_str}"
        bar_w = max(10, w - len(stats_right) - 6)
        filled = int(round(pct * bar_w))
        bar = "█" * filled + "░" * (bar_w - filled)
        safe_addstr(stdscr, y + 1, 2, bar, self.C_OK if snap["phase"] == "done" else self.C_ACCENT)
        safe_addstr(stdscr, y + 1, 2 + bar_w, stats_right, 0)

        # Row y+2: Status chips
        counts = snap["counts"]
        chips = [
            (f"OK:{counts.get(pv.STATUS_OK, 0)}", self.C_OK),
            (f"REPAIRED:{snap['repaired_count']}", self.C_OK | curses.A_BOLD),
            (f"ENC:{counts.get(pv.STATUS_ENCRYPTED, 0)}", self.C_WARN),
            (f"SUSP:{counts.get(pv.STATUS_SUSPECT, 0)}", self.C_WARN),
            (f"SKIP:{counts.get(pv.STATUS_SKIPPED, 0)}", self.C_DIM),
            (f"UNRECOV:{counts.get(pv.STATUS_UNRECOVERABLE, 0)}", self.C_ERR),
            (f"TO:{counts.get(pv.STATUS_TIMEOUT, 0)}", self.C_WARN),
            (f"CRASH:{counts.get(pv.STATUS_CRASHED, 0)}", self.C_MAG),
            (f"ERR:{counts.get(pv.STATUS_ERROR, 0)}", self.C_ERR),
        ]
        cx = 2
        for label, attr in chips:
            if cx + len(label) + 2 >= w - 1:
                break
            safe_addstr(stdscr, y + 2, cx, label, attr)
            cx += len(label) + 2

        # Row y+3: Filter / Search / Sort bar
        filt_name = FILTER_MODES[self.filter_idx]
        sort_name = SORT_MODES[self.sort_idx]
        marked_n = len(self.marked_paths)
        ctrl_line = (
            f"Filter[f]: {filt_name}  |  Sort[o]: {sort_name}  |  "
            f"Search[/]: {self.search_query or '(none)'}  |  Marked[Space]: {marked_n}"
        )
        if snap["error_message"]:
            safe_addstr(stdscr, y + 3, 2, f"ERROR: {snap['error_message']}", self.C_ERR)
        else:
            safe_addstr(stdscr, y + 3, 2, truncate_end(ctrl_line, w - 4), self.C_DIM)

        # 2. Results Table + Optional Inspector Drawer
        inspector_h = 6 if (self.show_inspector and h >= 18) else 0
        table_y = y + tel_h
        table_h = max(5, h - tel_h - inspector_h)

        records = self._get_filtered_records()
        draw_box(
            stdscr,
            table_y,
            0,
            table_h,
            w,
            f"Results ({len(records):,} shown)",
            self.C_ACCENT,
        )

        # Column header
        col_y = table_y + 1
        name_w = max(18, (w - 42) // 2)
        reason_w = max(12, w - 40 - name_w)
        hdr = f" {'M':<1} {'STATUS':<10} {'PG':>4} {'SIZE':>7} {'MS':>6}  {'FILE':<{name_w}}  {'REASON'}"
        safe_addstr(stdscr, col_y, 1, truncate_end(hdr, w - 2), curses.A_BOLD | self.C_DIM)

        list_h = max(1, table_h - 3)
        if self.res_cursor < self.res_scroll:
            self.res_scroll = self.res_cursor
        elif self.res_cursor >= self.res_scroll + list_h:
            self.res_scroll = self.res_cursor - list_h + 1

        if not records:
            msg = "No scan results yet. Configure target on Tab 1 and press 'S' to start." if snap["records_len"] == 0 else "No records match the current filter/search."
            safe_addstr(stdscr, col_y + 1, 3, truncate_end(msg, w - 6), self.C_DIM)
        else:
            for i in range(list_h):
                ridx = self.res_scroll + i
                if ridx >= len(records):
                    break
                rec = records[ridx]
                ry = col_y + 1 + i
                selected = ridx == self.res_cursor
                marked = rec.final_path in self.marked_paths
                m_ch = "●" if marked else " "
                badge = "REPAIRED" if rec.repaired else STATUS_BADGE.get(rec.status, rec.status.upper())
                pg_str = str(rec.page_count) if rec.page_count is not None else "-"
                sz_str = format_bytes(rec.file_size)
                ms_str = f"{rec.elapsed_ms}"
                fname = truncate_middle(Path(rec.final_path).name, name_w)
                reason = truncate_end(rec.reason or "", reason_w)
                row_txt = f" {m_ch} {badge:<10} {pg_str:>4} {sz_str:>7} {ms_str:>6}  {fname:<{name_w}}  {reason}"

                if selected:
                    safe_addstr(stdscr, ry, 1, row_txt.ljust(w - 2)[: w - 2], self.C_SEL)
                else:
                    safe_addstr(stdscr, ry, 1, f" {m_ch} ", self.C_MAG if marked else 0)
                    safe_addstr(stdscr, ry, 4, f"{badge:<10}", self._status_attr(rec.status))
                    rest = f" {pg_str:>4} {sz_str:>7} {ms_str:>6}  {fname:<{name_w}}  {reason}"
                    safe_addstr(stdscr, ry, 14, truncate_end(rest, w - 15), 0)

        # 3. Inspector Drawer
        if inspector_h > 0:
            ins_y = table_y + table_h
            draw_box(stdscr, ins_y, 0, inspector_h, w, "File Inspector (Enter=Toggle, r=Repair File)", self.C_DIM)
            if records and 0 <= self.res_cursor < len(records):
                rec = records[self.res_cursor]
                safe_addstr(stdscr, ins_y + 1, 2, f"Path   : {truncate_middle(rec.final_path, w - 13)}", 0)
                meta = (
                    f"Status : {rec.status.upper()} | Pages: {rec.page_count} | Size: {format_bytes(rec.file_size)} "
                    f"| Time: {rec.elapsed_ms}ms | MuPDF-AutoFix: {rec.mupdf_repaired} | Disk-Repaired: {rec.repaired}"
                )
                safe_addstr(stdscr, ins_y + 2, 2, truncate_end(meta, w - 4), self._status_attr(rec.status))
                safe_addstr(stdscr, ins_y + 3, 2, f"Reason : {truncate_end(rec.reason or '(none)', w - 13)}", 0)
                extra_parts = []
                if rec.warnings_count:
                    extra_parts.append(f"Warnings({rec.warnings_count}): {rec.warnings_sample[0] if rec.warnings_sample else ''}")
                if rec.filename_issues:
                    extra_parts.append(f"NameIssues: {','.join(rec.filename_issues)}")
                if rec.file_hash:
                    extra_parts.append(f"{rec.hash_algo}:{rec.file_hash[:16]}...")
                if rec.renamed:
                    extra_parts.append(f"Renamed from: {Path(rec.original_path).name}")
                safe_addstr(stdscr, ins_y + 4, 2, truncate_end(" | ".join(extra_parts) or "No extra diagnostics.", w - 4), self.C_DIM)
            else:
                safe_addstr(stdscr, ins_y + 1, 2, "Select a file to inspect full metadata and diagnostics.", self.C_DIM)

    def _render_duplicates_tab(
        self, stdscr: Any, y: int, h: int, w: int, snap: dict[str, Any]
    ) -> None:
        groups = self.controller.get_dup_groups_copy()
        dup_total = sum(len(g["duplicates"]) for g in groups)
        reclaim_bytes = sum(g["file_size"] * len(g["duplicates"]) for g in groups)
        title = (
            f"Exact Duplicates — {dup_total:,} duplicate files in {len(groups):,} groups "
            f"(Reclaimable: {format_bytes(reclaim_bytes)})"
        )
        draw_box(stdscr, y, 0, h, w, title, self.C_ACCENT)

        if not groups:
            msg = (
                "No duplicate groups loaded. Press 'd' to run global exact SHA-256 duplicate detection "
                "on scanned PDFs (or enable 'Detect Exact Duplicates' on Tab 1)."
            )
            safe_addstr(stdscr, y + 2, 3, truncate_end(msg, w - 6), self.C_DIM)
            return

        # Flatten into display rows: (is_keeper, group_idx, path, size, sha_prefix)
        rows: list[tuple[bool, int, str, int, str]] = []
        for gi, g in enumerate(groups, start=1):
            rows.append((True, gi, g["keeper"], g["file_size"], g["sha256"][:12]))
            for dp in g["duplicates"]:
                rows.append((False, gi, dp, g["file_size"], g["sha256"][:12]))

        list_h = max(1, h - 3)
        self.dup_cursor = min(self.dup_cursor, max(0, len(rows) - 1))
        if self.dup_cursor < self.dup_scroll:
            self.dup_scroll = self.dup_cursor
        elif self.dup_cursor >= self.dup_scroll + list_h:
            self.dup_scroll = self.dup_cursor - list_h + 1

        safe_addstr(stdscr, y + 1, 2, f"{'GRP':>4}  {'ROLE':<10} {'SIZE':>8}  {'SHA256':<12}  PATH", curses.A_BOLD | self.C_DIM)
        for i in range(list_h):
            ridx = self.dup_scroll + i
            if ridx >= len(rows):
                break
            is_keeper, gi, fpath, fsize, sha = rows[ridx]
            ry = y + 2 + i
            sel = ridx == self.dup_cursor
            role = "KEEPER" if is_keeper else "DUPLICATE"
            p_str = truncate_middle(fpath, max(12, w - 44))
            line = f"{gi:>4}  {role:<10} {format_bytes(fsize):>8}  {sha:<12}  {p_str}"
            if sel:
                safe_addstr(stdscr, ry, 2, line.ljust(w - 4)[: w - 4], self.C_SEL)
            else:
                safe_addstr(stdscr, ry, 2, f"{gi:>4}  ", self.C_DIM)
                safe_addstr(stdscr, ry, 8, f"{role:<10}", self.C_OK if is_keeper else self.C_MAG)
                safe_addstr(stdscr, ry, 18, f" {format_bytes(fsize):>8}  {sha:<12}  {p_str}", 0)

    def _actions_menu_items(self, snap: dict[str, Any]) -> list[dict[str, Any]]:
        actionable = self._get_actionable_paths()
        dup_groups = self.controller.get_dup_groups_copy()
        dup_count = sum(len(g["duplicates"]) for g in dup_groups)
        scope_label = f"{len(actionable)} marked" if self.marked_paths else f"{len(actionable)} unrecoverable"
        dry_tag = " [DRY-RUN]" if self.cfg.dry_run else ""

        return [
            {
                "id": "toggle_crashed",
                "label": f"[{'x' if self.action_include_crashed else ' '}] Include C-level Crashed ('killer') PDFs in actions",
                "attr": self.C_MAG,
            },
            {
                "id": "toggle_timeouts",
                "label": f"[{'x' if self.action_include_timeouts else ' '}] Include Timed-Out PDFs in actions",
                "attr": self.C_WARN,
            },
            {
                "id": "quarantine_bad",
                "label": f"Quarantine {scope_label} PDF(s) to a folder{dry_tag}",
                "attr": self.C_WARN | curses.A_BOLD,
            },
            {
                "id": "delete_bad",
                "label": f"Permanently DELETE {scope_label} PDF(s) (requires typing DELETE){dry_tag}",
                "attr": self.C_ERR,
            },
            {
                "id": "quarantine_dups",
                "label": f"Quarantine {dup_count} duplicate copy file(s) (keepers protected){dry_tag}",
                "attr": self.C_MAG,
            },
            {
                "id": "export_reports",
                "label": "Export categorized .txt reports + .jsonl manifest to a directory",
                "attr": self.C_ACCENT,
            },
            {
                "id": "export_json",
                "label": "Export consolidated JSON report",
                "attr": self.C_ACCENT,
            },
            {
                "id": "cleanup_tmp",
                "label": f"Scan & remove leftover .tmp download artifacts{dry_tag}",
                "attr": self.C_WARN,
            },
        ]

    def _render_actions_tab(
        self, stdscr: Any, y: int, h: int, w: int, snap: dict[str, Any]
    ) -> None:
        menu = self._actions_menu_items(snap)
        menu_h = min(len(menu) + 3, max(8, h // 2 + 2))
        draw_box(stdscr, y, 0, menu_h, w, "Post-Scan Actions & Export (Enter=Run)", self.C_ACCENT)

        for idx, item in enumerate(menu):
            if idx >= menu_h - 2:
                break
            ry = y + 1 + idx
            sel = idx == self.act_cursor
            prefix = "▸ " if sel else "  "
            txt = truncate_end(f"{prefix}{item['label']}", w - 4)
            if sel:
                safe_addstr(stdscr, ry, 2, txt.ljust(w - 4), self.C_SEL)
            else:
                safe_addstr(stdscr, ry, 2, txt, item["attr"])

        # Activity Log Panel
        log_y = y + menu_h
        log_h = max(4, h - menu_h)
        draw_box(stdscr, log_y, 0, log_h, w, "Activity Log", self.C_DIM)
        visible = log_h - 2
        tail = self.activity_log[-visible:] if visible > 0 else []
        for i, line in enumerate(tail):
            safe_addstr(stdscr, log_y + 1 + i, 2, truncate_end(line, w - 4), self.C_DIM)

    def _render_footer(self, stdscr: Any, h: int, w: int, snap: dict[str, Any]) -> None:
        # Row h-2: Toast or quick context
        now = time.monotonic()
        if self.toast_msg and now < self.toast_until:
            safe_addstr(stdscr, h - 2, 1, truncate_end(f"► {self.toast_msg}", w - 2), self.C_WARN | curses.A_BOLD)
        else:
            mode_info = (
                f"Target: {truncate_middle(str(self.cfg.targets[0]), max(20, w - 48))} | "
                f"Mode: {self.cfg.mode} | DryRun: {'ON' if self.cfg.dry_run else 'OFF'}"
            )
            safe_addstr(stdscr, h - 2, 1, truncate_end(mode_info, w - 2), self.C_DIM)

        # Row h-1: Contextual keybinding hints
        if self.active_tab == TAB_CONFIGURE:
            hints = " [S/F5] Start Scan  [b] Browse Dir  [Enter/Space] Edit/Toggle  [-/+] Adjust  [Tab] Next Tab  [q] Quit"
        elif self.active_tab == TAB_RESULTS:
            hints = " [f] Filter  [/] Search  [o] Sort  [Space] Mark  [r] Repair  [c] Cancel  [S] Rescan  [Tab] Next  [q] Quit"
        elif self.active_tab == TAB_DUPLICATES:
            hints = " [d] Detect Duplicates Now  [↑/↓] Scroll  [Tab] Actions & Export  [q] Quit"
        else:
            hints = " [Enter] Execute Action  [↑/↓] Select  [Tab] Switch Tab  [?] Help  [q] Quit"

        safe_addstr(stdscr, h - 1, 0, hints.ljust(w - 1)[: w - 1], self.C_SEL)

    # -------------------------------------------------------------------------
    # Input Handling
    # -------------------------------------------------------------------------

    def _handle_key(self, stdscr: Any, ch: int) -> None:
        if ch == curses.KEY_RESIZE:
            return
        if ch == curses.KEY_MOUSE:
            self._handle_mouse()
            return

        # Global keys
        if ch in (ord("q"), ord("Q")):
            if self.controller.is_running():
                if self._modal_confirm(stdscr, "Scan is still running. Cancel scan and quit?"):
                    self.controller.cancel()
                    self.running = False
            else:
                self.running = False
            return
        if ch == ord("?"):
            self._modal_help(stdscr)
            return
        if ch == ord("\t"):
            self.active_tab = (self.active_tab + 1) % len(TAB_NAMES)
            return
        if ch == curses.KEY_BTAB:
            self.active_tab = (self.active_tab - 1) % len(TAB_NAMES)
            return
        if ch in (ord("1"), ord("2"), ord("3"), ord("4")):
            self.active_tab = ch - ord("1")
            return
        if ch in (ord("S"), curses.KEY_F5):
            self._start_scan()
            return
        if ch == ord("c") and self.controller.is_running():
            self.controller.cancel()
            self._set_toast("Cancellation requested — stopping workers cleanly...")
            return

        if self.active_tab == TAB_CONFIGURE:
            self._handle_configure_key(stdscr, ch)
        elif self.active_tab == TAB_RESULTS:
            self._handle_results_key(stdscr, ch)
        elif self.active_tab == TAB_DUPLICATES:
            self._handle_duplicates_key(stdscr, ch)
        elif self.active_tab == TAB_ACTIONS:
            self._handle_actions_key(stdscr, ch)

    def _handle_mouse(self) -> None:
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return

        # Click on top tab bar (row 0)
        if my == 0 and (bstate & curses.BUTTON1_CLICKED):
            x = len(f" PDF VALIDATOR v{pv.__version__} ") + 1
            for idx, name in enumerate(TAB_NAMES):
                span = len(f" {name} ")
                if x <= mx < x + span:
                    self.active_tab = idx
                    return
                x += span + 1
            return

        # Scroll wheel support
        wheel_up = bool(bstate & getattr(curses, "BUTTON4_PRESSED", 0))
        wheel_down = bool(bstate & getattr(curses, "BUTTON5_PRESSED", 0))
        if wheel_up:
            if self.active_tab == TAB_RESULTS:
                self.res_cursor = max(0, self.res_cursor - 3)
            elif self.active_tab == TAB_CONFIGURE:
                self.cfg_cursor = max(0, self.cfg_cursor - 1)
            elif self.active_tab == TAB_DUPLICATES:
                self.dup_cursor = max(0, self.dup_cursor - 3)
        elif wheel_down:
            if self.active_tab == TAB_RESULTS:
                recs = self._get_filtered_records()
                self.res_cursor = min(max(0, len(recs) - 1), self.res_cursor + 3)
            elif self.active_tab == TAB_CONFIGURE:
                self.cfg_cursor = min(len(self._config_items()) - 1, self.cfg_cursor + 1)
            elif self.active_tab == TAB_DUPLICATES:
                self.dup_cursor += 3

    def _handle_configure_key(self, stdscr: Any, ch: int) -> None:
        items = self._config_items()
        if ch in (curses.KEY_UP, ord("k")):
            self.cfg_cursor = (self.cfg_cursor - 1) % len(items)
            return
        if ch in (curses.KEY_DOWN, ord("j")):
            self.cfg_cursor = (self.cfg_cursor + 1) % len(items)
            return
        if ch == ord("b"):
            start_dir = self.cfg.targets[0] if self.cfg.targets[0].is_dir() else self.cfg.targets[0].parent
            chosen = self._modal_dir_browser(stdscr, start_dir)
            if chosen is not None:
                self.cfg.targets = [chosen]
                self._set_toast(f"Target set to: {chosen}")
            return

        item = items[self.cfg_cursor]
        key = item["key"]
        itype = item["type"]

        if ch in (ord("+"), ord("="), curses.KEY_RIGHT) and itype == "int":
            step = 5 if key == "timeout_seconds" else 1
            new_val = min(item["max"], int(item["value"]) + step)
            setattr(self.cfg, key, float(new_val) if key == "timeout_seconds" else new_val)
            return
        if ch in (ord("-"), curses.KEY_LEFT) and itype == "int":
            step = 5 if key == "timeout_seconds" else 1
            new_val = max(item["min"], int(item["value"]) - step)
            setattr(self.cfg, key, float(new_val) if key == "timeout_seconds" else new_val)
            return

        if ch in (ord(" "), ord("\n"), curses.KEY_ENTER):
            if itype == "bool":
                setattr(self.cfg, key, not bool(getattr(self.cfg, key)))
            elif itype == "cycle":
                choices = item["choices"]
                cur = choices.index(item["value"])
                setattr(self.cfg, key, choices[(cur + 1) % len(choices)])
            elif itype == "cycle_tools":
                cur_tuple = self.cfg.repair_tools
                idx = REPAIR_TOOL_PRESETS.index(cur_tuple) if cur_tuple in REPAIR_TOOL_PRESETS else 0
                self.cfg.repair_tools = REPAIR_TOOL_PRESETS[(idx + 1) % len(REPAIR_TOOL_PRESETS)]
            elif itype == "path":
                edited = self._modal_input(stdscr, "Target directory or PDF path", str(item["value"]))
                if edited is not None and edited.strip():
                    self.cfg.targets = [Path(edited.strip()).expanduser()]
            elif itype == "opt_path":
                edited = self._modal_input(stdscr, f"{item['label']} (leave blank to clear)", str(item["value"]))
                if edited is not None:
                    val = edited.strip()
                    setattr(self.cfg, key, Path(val).expanduser() if val else None)
            elif itype == "int":
                edited = self._modal_input(stdscr, item["label"], str(item["value"]))
                if edited is not None:
                    try:
                        v = max(item["min"], min(item["max"], int(edited.strip())))
                        setattr(self.cfg, key, float(v) if key == "timeout_seconds" else v)
                    except ValueError:
                        self._set_toast("Invalid integer value.")
            elif itype == "float":
                edited = self._modal_input(stdscr, item["label"], str(item["value"]))
                if edited is not None:
                    try:
                        v = max(0.0, float(edited.strip()))
                        setattr(self.cfg, key, v)
                    except ValueError:
                        self._set_toast("Invalid number.")

    def _handle_results_key(self, stdscr: Any, ch: int) -> None:
        recs = self._get_filtered_records()
        n = len(recs)
        if ch in (curses.KEY_UP, ord("k")) and n:
            self.res_cursor = max(0, self.res_cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")) and n:
            self.res_cursor = min(n - 1, self.res_cursor + 1)
        elif ch == curses.KEY_PPAGE and n:
            self.res_cursor = max(0, self.res_cursor - 15)
        elif ch == curses.KEY_NPAGE and n:
            self.res_cursor = min(n - 1, self.res_cursor + 15)
        elif ch in (ord("g"), curses.KEY_HOME) and n:
            self.res_cursor = 0
        elif ch in (ord("G"), curses.KEY_END) and n:
            self.res_cursor = n - 1
        elif ch == ord("f"):
            self.filter_idx = (self.filter_idx + 1) % len(FILTER_MODES)
            self.res_cursor = 0
            self.res_scroll = 0
        elif ch == ord("F"):
            self.filter_idx = (self.filter_idx - 1) % len(FILTER_MODES)
            self.res_cursor = 0
            self.res_scroll = 0
        elif ch == ord("o"):
            self.sort_idx = (self.sort_idx + 1) % len(SORT_MODES)
        elif ch == ord("/"):
            edited = self._modal_input(stdscr, "Search filename / path / reason (blank clears)", self.search_query)
            if edited is not None:
                self.search_query = edited.strip()
                self.res_cursor = 0
                self.res_scroll = 0
        elif ch == 27:  # Esc clears active search
            if self.search_query:
                self.search_query = ""
                self._set_toast("Cleared search filter.")
        elif ch in (ord("\n"), curses.KEY_ENTER):
            self.show_inspector = not self.show_inspector
        elif ch == ord(" ") and n:
            fp = recs[self.res_cursor].final_path
            if fp in self.marked_paths:
                self.marked_paths.remove(fp)
            else:
                self.marked_paths.add(fp)
        elif ch == ord("a") and n:
            added = 0
            for r in recs:
                if r.status == pv.STATUS_UNRECOVERABLE:
                    self.marked_paths.add(r.final_path)
                    added += 1
            self._set_toast(f"Marked {added} unrecoverable file(s) from current view.")
        elif ch == ord("u"):
            self.marked_paths.clear()
            self._set_toast("Cleared all file marks.")
        elif ch == ord("r") and n:
            self._repair_single_selected(stdscr, recs[self.res_cursor])

    def _repair_single_selected(self, stdscr: Any, rec: pv.ValidationRecord) -> None:
        if self.controller.is_running():
            self._set_toast("Wait for active scan to finish before single-file repair.")
            return
        if rec.status == pv.STATUS_ENCRYPTED:
            self._set_toast("Encrypted PDFs cannot be auto-repaired without a password.")
            return
        if self.cfg.dry_run:
            self._set_toast("Dry-Run is ON — disable Dry-Run on Tab 1 to repair files on disk.")
            return
        p = Path(rec.final_path)
        if not p.exists():
            self._set_toast(f"File no longer exists: {p.name}")
            return
        if not self._modal_confirm(stdscr, f"Attempt atomic repair on {p.name} using {','.join(self.cfg.repair_tools)}?"):
            return

        wcfg = self.cfg.to_worker_config()
        wcfg.attempt_repair = True
        ok, method, pages, detail = pv.attempt_atomic_repair(p, cfg=wcfg, remaining_timeout=self.cfg.timeout_seconds)
        if ok:
            new_rec = pv.validate_single_file(str(p), self.cfg.to_worker_config())
            new_rec.repaired = True
            new_rec.repair_method = method
            new_rec.reason = f"{detail} (manual TUI repair)"
            self.controller.replace_record(rec.original_path, new_rec)
            self._set_toast(f"Repaired {p.name} via {method} ({pages} pages)!")
        else:
            self._set_toast(f"Repair failed for {p.name}: {detail}")

    def _handle_duplicates_key(self, stdscr: Any, ch: int) -> None:
        if ch in (curses.KEY_UP, ord("k")):
            self.dup_cursor = max(0, self.dup_cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            self.dup_cursor += 1
        elif ch == curses.KEY_PPAGE:
            self.dup_cursor = max(0, self.dup_cursor - 15)
        elif ch == curses.KEY_NPAGE:
            self.dup_cursor += 15
        elif ch == ord("d"):
            if self.controller.start_dedupe_only():
                self._set_toast("Running global exact SHA-256 duplicate detection...")
            else:
                self._set_toast("Run a scan first (or wait for current task to finish).")

    def _handle_actions_key(self, stdscr: Any, ch: int) -> None:
        snap = self.controller.snapshot()
        menu = self._actions_menu_items(snap)
        if ch in (curses.KEY_UP, ord("k")):
            self.act_cursor = (self.act_cursor - 1) % len(menu)
            return
        if ch in (curses.KEY_DOWN, ord("j")):
            self.act_cursor = (self.act_cursor + 1) % len(menu)
            return
        if ch not in (ord("\n"), curses.KEY_ENTER, ord(" ")):
            return

        action_id = menu[self.act_cursor]["id"]
        if action_id == "toggle_crashed":
            self.action_include_crashed = not self.action_include_crashed
            return
        if action_id == "toggle_timeouts":
            self.action_include_timeouts = not self.action_include_timeouts
            return

        if self.controller.is_running():
            self._set_toast("Wait for active scan to finish before running post-scan actions.")
            return

        if action_id == "quarantine_bad":
            paths = self._get_actionable_paths()
            if not paths:
                self._set_toast("No actionable broken PDFs to quarantine.")
                return
            q_str = self._modal_input(stdscr, f"Quarantine {len(paths)} file(s) into folder", "./quarantined_pdfs")
            if not q_str or not q_str.strip():
                return
            q_dir = Path(q_str.strip()).expanduser()
            ok, fail = pv.execute_file_action(
                paths, action="quarantine", quarantine_dir=q_dir, dry_run=self.cfg.dry_run
            )
            tag = " (DRY-RUN)" if self.cfg.dry_run else ""
            self._set_toast(f"Quarantine{tag}: {len(ok)} moved, {len(fail)} failed -> {q_dir}")
            if not self.cfg.dry_run and ok:
                self.marked_paths.clear()

        elif action_id == "delete_bad":
            paths = self._get_actionable_paths()
            if not paths:
                self._set_toast("No actionable broken PDFs to delete.")
                return
            backup_str = self._modal_input(stdscr, "Optional backup directory before delete (blank = none)", "")
            if backup_str is None:
                return
            backup_dir = Path(backup_str.strip()).expanduser() if backup_str.strip() else None

            if not self.cfg.dry_run:
                typed = self._modal_input(
                    stdscr,
                    f"DANGER: Permanently delete {len(paths)} PDF(s)? Type DELETE to confirm",
                    "",
                )
                if typed != "DELETE":
                    self._set_toast("Deletion cancelled.")
                    return

            ok, fail = pv.execute_file_action(
                paths,
                action="delete",
                backup_dir=backup_dir,
                dry_run=self.cfg.dry_run,
                force_writable=self.cfg.force_writable,
            )
            tag = " (DRY-RUN)" if self.cfg.dry_run else ""
            self._set_toast(f"Delete{tag}: {len(ok)} deleted, {len(fail)} failed.")
            if not self.cfg.dry_run and ok:
                self.marked_paths.clear()

        elif action_id == "quarantine_dups":
            groups = self.controller.get_dup_groups_copy()
            dup_paths = [Path(p) for g in groups for p in g["duplicates"]]
            if not dup_paths:
                self._set_toast("No duplicate copies found (run duplicate detection on Tab 3 first).")
                return
            q_str = self._modal_input(
                stdscr, f"Quarantine {len(dup_paths)} duplicate copies into folder", "./duplicate_pdfs"
            )
            if not q_str or not q_str.strip():
                return
            q_dir = Path(q_str.strip()).expanduser()
            ok, fail = pv.execute_file_action(
                dup_paths, action="quarantine", quarantine_dir=q_dir, dry_run=self.cfg.dry_run
            )
            tag = " (DRY-RUN)" if self.cfg.dry_run else ""
            self._set_toast(f"Duplicate quarantine{tag}: {len(ok)} moved, {len(fail)} failed -> {q_dir}")

        elif action_id == "export_reports":
            recs = self.controller.get_records_copy()
            if not recs:
                self._set_toast("No scan results to export yet.")
                return
            r_str = self._modal_input(stdscr, "Report output directory", "./pdf_reports")
            if not r_str or not r_str.strip():
                return
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            written = pv.write_categorized_reports(Path(r_str.strip()).expanduser(), recs, ts, [])
            self._set_toast(f"Exported {len(written)} report file(s) to {r_str.strip()}")

        elif action_id == "export_json":
            recs = self.controller.get_records_copy()
            if not recs:
                self._set_toast("No scan results to export yet.")
                return
            j_str = self._modal_input(stdscr, "Consolidated JSON output path", "./pdf_report.json")
            if not j_str or not j_str.strip():
                return
            j_path = Path(j_str.strip()).expanduser()
            j_path.parent.mkdir(parents=True, exist_ok=True)
            payload = pv.build_json_report(
                cfg=self.cfg,
                records=recs,
                dup_groups=self.controller.get_dup_groups_copy(),
                action_ok=[],
                action_fail=[],
                dedupe_ok=[],
                dedupe_fail=[],
                elapsed_sec=snap["elapsed"],
                summary_only=False,
            )
            j_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            self._set_toast(f"Wrote JSON report to {j_path}")

        elif action_id == "cleanup_tmp":
            tmp_files = pv.discover_tmp_files(
                self.cfg.targets, recursive=self.cfg.recursive, include_hidden=self.cfg.include_hidden
            )
            if not tmp_files:
                self._set_toast("No leftover .tmp files found in target directory.")
                return
            if not self.cfg.dry_run:
                if not self._modal_confirm(stdscr, f"Found {len(tmp_files)} leftover .tmp file(s). Delete them?"):
                    self._set_toast(".tmp cleanup cancelled.")
                    return
            ok, fail = pv.execute_file_action(
                tmp_files, action="delete", dry_run=self.cfg.dry_run, force_writable=self.cfg.force_writable
            )
            tag = " (DRY-RUN)" if self.cfg.dry_run else ""
            self._set_toast(f".tmp cleanup{tag}: {len(ok)} removed, {len(fail)} failed.")

    # -------------------------------------------------------------------------
    # Modal Dialogs
    # -------------------------------------------------------------------------

    def _modal_input(self, stdscr: Any, prompt: str, initial: str = "") -> Optional[str]:
        h, w = stdscr.getmaxyx()
        mw = min(max(50, w - 8), 90)
        mh = 7
        my = max(0, (h - mh) // 2)
        mx = max(0, (w - mw) // 2)

        buf = list(initial)
        pos = len(buf)
        stdscr.timeout(-1)
        try:
            curses.curs_set(1)
        except curses.error:
            pass

        try:
            while True:
                win = curses.newwin(mh, mw, my, mx)
                win.keypad(True)
                win.erase()
                draw_box(win, 0, 0, mh, mw, prompt, self.C_ACCENT)
                inner_w = mw - 4
                text = "".join(buf)
                offset = max(0, pos - inner_w + 1)
                shown = text[offset : offset + inner_w]
                safe_addstr(win, 2, 2, shown.ljust(inner_w), curses.A_REVERSE)
                safe_addstr(win, 4, 2, "Enter=Confirm   Esc=Cancel", self.C_DIM)
                try:
                    win.move(2, 2 + (pos - offset))
                except curses.error:
                    pass
                win.refresh()

                ch = win.getch()
                if ch in (10, 13, curses.KEY_ENTER):
                    return "".join(buf)
                if ch == 27:  # Esc
                    return None
                if ch in (curses.KEY_BACKSPACE, 127, 8):
                    if pos > 0:
                        buf.pop(pos - 1)
                        pos -= 1
                elif ch == curses.KEY_DC:
                    if pos < len(buf):
                        buf.pop(pos)
                elif ch == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif ch == curses.KEY_RIGHT:
                    pos = min(len(buf), pos + 1)
                elif ch == curses.KEY_HOME:
                    pos = 0
                elif ch == curses.KEY_END:
                    pos = len(buf)
                elif ch == 21:  # Ctrl+U clears line
                    buf.clear()
                    pos = 0
                elif 32 <= ch <= 126:
                    buf.insert(pos, chr(ch))
                    pos += 1
        finally:
            stdscr.timeout(100)
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def _modal_confirm(self, stdscr: Any, message: str) -> bool:
        h, w = stdscr.getmaxyx()
        mw = min(max(48, len(message) + 8), w - 4)
        mh = 7
        my = max(0, (h - mh) // 2)
        mx = max(0, (w - mw) // 2)

        stdscr.timeout(-1)
        try:
            win = curses.newwin(mh, mw, my, mx)
            win.keypad(True)
            win.erase()
            draw_box(win, 0, 0, mh, mw, "Confirm Action", self.C_WARN | curses.A_BOLD)
            safe_addstr(win, 2, 2, truncate_end(message, mw - 4), 0)
            safe_addstr(win, 4, 2, "[y] Yes    [n / Esc] No (default)", self.C_DIM)
            win.refresh()
            while True:
                ch = win.getch()
                if ch in (ord("y"), ord("Y")):
                    return True
                if ch in (ord("n"), ord("N"), 27, 10, 13):
                    return False
        finally:
            stdscr.timeout(100)

    def _modal_dir_browser(self, stdscr: Any, start_dir: Path) -> Optional[Path]:
        cur = start_dir.resolve() if start_dir.exists() else Path.cwd().resolve()
        if cur.is_file():
            cur = cur.parent
        cursor = 0
        scroll = 0
        stdscr.timeout(-1)

        try:
            while True:
                h, w = stdscr.getmaxyx()
                mw = min(max(54, w - 8), 96)
                mh = min(max(14, h - 6), 28)
                my = max(0, (h - mh) // 2)
                mx = max(0, (w - mw) // 2)

                entries: list[tuple[str, Path]] = []
                if cur.parent != cur:
                    entries.append(("../ (parent directory)", cur.parent))
                try:
                    subdirs = sorted(
                        (p for p in cur.iterdir() if p.is_dir()),
                        key=lambda p: p.name.lower(),
                    )
                    for d in subdirs:
                        entries.append((f"{d.name}/", d))
                except OSError:
                    pass

                cursor = min(cursor, max(0, len(entries) - 1))
                list_h = mh - 5
                if cursor < scroll:
                    scroll = cursor
                elif cursor >= scroll + list_h:
                    scroll = cursor - list_h + 1

                win = curses.newwin(mh, mw, my, mx)
                win.keypad(True)
                win.erase()
                draw_box(win, 0, 0, mh, mw, "Directory Browser", self.C_ACCENT)
                safe_addstr(win, 1, 2, f"Current: {truncate_middle(str(cur), mw - 13)}", curses.A_BOLD)
                draw_hline(win, 2, 1, mw - 2, "─", self.C_DIM)

                for i in range(list_h):
                    eidx = scroll + i
                    if eidx >= len(entries):
                        break
                    label, _ = entries[eidx]
                    ry = 3 + i
                    if eidx == cursor:
                        safe_addstr(win, ry, 2, truncate_end(f"▸ {label}", mw - 4).ljust(mw - 4), self.C_SEL)
                    else:
                        safe_addstr(win, ry, 2, truncate_end(f"  {label}", mw - 4), 0)

                safe_addstr(win, mh - 2, 2, "[Enter] Open  [Backspace] Up  [s] Select Current  [Esc] Cancel", self.C_DIM)
                win.refresh()

                ch = win.getch()
                if ch == 27:
                    return None
                if ch in (ord("s"), ord("S")):
                    return cur
                if ch in (curses.KEY_UP, ord("k")) and entries:
                    cursor = max(0, cursor - 1)
                elif ch in (curses.KEY_DOWN, ord("j")) and entries:
                    cursor = min(len(entries) - 1, cursor + 1)
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    cur = cur.parent
                    cursor = 0
                    scroll = 0
                elif ch in (10, 13, curses.KEY_ENTER) and entries:
                    cur = entries[cursor][1]
                    cursor = 0
                    scroll = 0
        finally:
            stdscr.timeout(100)

    def _modal_help(self, stdscr: Any) -> None:
        lines = [
            "GLOBAL SHORTCUTS",
            "  1-4 / Tab / Shift+Tab   Switch between tabs",
            "  S / F5                  Start PDF validation scan",
            "  c                       Cancel active scan gracefully",
            "  ?                       Show this help overlay",
            "  q                       Quit TUI",
            "",
            "CONFIGURE TAB (1)",
            "  ↑/↓ or j/k              Move selection",
            "  Enter / Space           Edit value or toggle option",
            "  - / +                   Adjust workers or timeout",
            "  b                       Open interactive Directory Browser",
            "",
            "RESULTS TAB (2)",
            "  f / F                   Cycle status filter (all/problems/unrecoverable/...)",
            "  /  (Esc to clear)       Search by filename, path, or failure reason",
            "  o                       Cycle sort order (arrival/status/size/time/name)",
            "  Space / a / u           Mark file / Mark filtered bad / Clear marks",
            "  Enter                   Toggle bottom File Inspector drawer",
            "  r                       Attempt on-demand atomic repair on highlighted PDF",
            "",
            "DUPLICATES (3) & ACTIONS (4)",
            "  d                       Run global exact SHA-256 duplicate scan",
            "  Enter                   Execute highlighted quarantine/delete/export action",
        ]
        h, w = stdscr.getmaxyx()
        mw = min(82, w - 4)
        mh = min(len(lines) + 4, h - 2)
        my = max(0, (h - mh) // 2)
        mx = max(0, (w - mw) // 2)

        stdscr.timeout(-1)
        try:
            win = curses.newwin(mh, mw, my, mx)
            win.keypad(True)
            win.erase()
            draw_box(win, 0, 0, mh, mw, "PDF Validator TUI — Keyboard Shortcuts", self.C_ACCENT)
            for idx, line in enumerate(lines[: mh - 3]):
                attr = self.C_ACCENT if line.isupper() and line.strip() else 0
                safe_addstr(win, 1 + idx, 2, truncate_end(line, mw - 4), attr)
            safe_addstr(win, mh - 2, 2, "Press any key to close...", self.C_DIM)
            win.refresh()
            win.getch()
        finally:
            stdscr.timeout(100)


def launch_tui(initial_cfg: Optional[pv.RunConfig] = None, auto_start: bool = False) -> int:
    app = PDFValidatorTUI(initial_cfg=initial_cfg)
    return app.run(auto_start=auto_start)


def main(argv: Optional[list[str]] = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    cfg: Optional[pv.RunConfig] = None
    auto_start = False

    if args:
        # Allow passing any standard pdf_validator.py CLI flags directly to pre-populate the TUI
        cfg = pv.parse_config(args)
        auto_start = bool(cfg.targets)

    return launch_tui(initial_cfg=cfg, auto_start=auto_start)


if __name__ == "__main__":
    sys.exit(main())
