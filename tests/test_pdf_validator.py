#!/usr/bin/env python3
"""
Automated unit, integration, crash-isolation, and PTY Curses TUI tests for pdf_validator.

Run with:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import pdf_validator as pv
import pdf_validator_tui as tui

HAS_PYMUPDF = pv.fitz is not None


def make_valid_pdf(path: Path, pages: int = 2, text: str = "Hello PDF") -> None:
    doc = pv.fitz.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"{text} - Page {i + 1}")
    doc.save(str(path))
    doc.close()


def make_owner_pass_pdf(path: Path) -> None:
    doc = pv.fitz.open()
    doc.new_page().insert_text((72, 72), "Owner-locked readable PDF")
    doc.save(
        str(path),
        encryption=pv.fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner_secret",
        user_pw="",
    )
    doc.close()


def make_user_pass_pdf(path: Path) -> None:
    doc = pv.fitz.open()
    doc.new_page().insert_text((72, 72), "User-locked encrypted PDF")
    doc.save(
        str(path),
        encryption=pv.fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner_secret",
        user_pw="user_secret",
    )
    doc.close()


def _evil_worker_loop(conn, cfg):
    """Test worker that simulates a C-level SIGSEGV and a hung C loop."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    pv._disable_core_dumps()
    try:
        conn.send("READY")
    except (BrokenPipeError, OSError):
        return
    while True:
        try:
            path_str = conn.recv()
        except EOFError:
            break
        if path_str is None:
            break
        name = Path(path_str).name
        if name == "killer_segfault.pdf":
            os.kill(os.getpid(), signal.SIGSEGV)
        elif name == "killer_hang.pdf":
            time.sleep(30)
        else:
            conn.send(pv.validate_single_file(path_str, cfg))


def run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT_DIR / "pdf_validator.py"), *args],
        capture_output=True,
        text=True,
    )


@unittest.skipUnless(HAS_PYMUPDF, "PyMuPDF (fitz) is required for full PDF tests")
class TestPDFValidatorPipeline(unittest.TestCase):
    def test_forensics_encryption_duplicates_resume_and_actions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdfval_ci_") as tmp:
            root = Path(tmp) / "corpus"
            root.mkdir()
            sub = root / "nested"
            sub.mkdir()
            hidden = root / ".hidden"
            hidden.mkdir()

            make_valid_pdf(root / "good_1.pdf", pages=3, text="Good One")
            make_valid_pdf(sub / "GOOD_UPPER.PDF", pages=2, text="Upper Ext")
            make_valid_pdf(root / "paper%20with%20percent.pdf", pages=1, text="Percent")
            shutil.copy2(root / "good_1.pdf", sub / "good_1_copy.pdf")
            make_owner_pass_pdf(root / "owner_only.pdf")
            make_user_pass_pdf(root / "user_locked.pdf")
            make_valid_pdf(hidden / "secret.pdf", pages=1, text="Hidden")

            (root / "empty.pdf").write_bytes(b"")
            (root / "fake_html.pdf").write_bytes(b"<!DOCTYPE html><html><body>404</body></html>")
            (root / "fake_jpeg.pdf").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01")
            (root / "fake_png.pdf").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            (root / "fake_zip.pdf").write_bytes(b"PK\x03\x04\x14\x00\x00\x00")
            (root / "corrupt.pdf").write_bytes(b"%PDF-1.7\n%broken\x00\xff" * 20)
            (root / "download.tmp").write_bytes(b"partial")

            manifest = Path(tmp) / "manifest.jsonl"
            json_out = Path(tmp) / "report.json"

            res = run_cli([
                str(root),
                "--mode", "standard",
                "--workers", "2",
                "--detect-duplicates",
                "--manifest", str(manifest),
                "--json-out", str(json_out),
            ])
            self.assertEqual(res.returncode, pv.EXIT_INVALID_FOUND)

            data = json.loads(json_out.read_text(encoding="utf-8"))
            by_name = {Path(r["original_path"]).name: r for r in data["records"]}

            self.assertEqual(by_name["good_1.pdf"]["status"], pv.STATUS_OK)
            self.assertEqual(by_name["GOOD_UPPER.PDF"]["status"], pv.STATUS_OK)
            self.assertEqual(by_name["paper%20with%20percent.pdf"]["status"], pv.STATUS_OK)
            self.assertEqual(by_name["owner_only.pdf"]["status"], pv.STATUS_OK)
            self.assertEqual(by_name["user_locked.pdf"]["status"], pv.STATUS_ENCRYPTED)
            self.assertEqual(by_name["empty.pdf"]["reason"], "empty_file")
            self.assertEqual(by_name["fake_html.pdf"]["reason"], "disguised_html")
            self.assertEqual(by_name["fake_jpeg.pdf"]["reason"], "disguised_jpeg")
            self.assertEqual(by_name["fake_png.pdf"]["reason"], "disguised_png")
            self.assertEqual(by_name["fake_zip.pdf"]["reason"], "disguised_zip_or_office")
            self.assertEqual(by_name["corrupt.pdf"]["status"], pv.STATUS_UNRECOVERABLE)
            self.assertNotIn("secret.pdf", by_name)

            self.assertEqual(data["duplicate_groups_count"], 1)
            self.assertEqual(Path(data["duplicate_groups"][0]["keeper"]).name, "good_1.pdf")
            self.assertEqual(
                [Path(p).name for p in data["duplicate_groups"][0]["duplicates"]],
                ["good_1_copy.pdf"],
            )

            # Resume reuses all 12 records
            res_resume = run_cli([
                str(root),
                "--resume", str(manifest),
                "--manifest", str(manifest),
                "--workers", "2",
            ])
            self.assertEqual(res_resume.returncode, pv.EXIT_INVALID_FOUND)
            self.assertIn("Reused (resume) : 12", res_resume.stdout)

            # Delete safety interlock rejects without --confirm-delete
            res_block = run_cli([str(root), "--delete"])
            self.assertEqual(res_block.returncode, pv.EXIT_USAGE_ERROR)
            self.assertTrue((root / "empty.pdf").exists())

            # Quarantine unrecoverable + dedupe quarantine + cleanup-tmp
            q_dir = Path(tmp) / "quarantine"
            dq_dir = Path(tmp) / "dup_quarantine"
            res_q = run_cli([
                str(root),
                "--quarantine", str(q_dir),
                "--dedupe-action", "quarantine",
                "--dedupe-quarantine-dir", str(dq_dir),
                "--cleanup-tmp",
                "--confirm-delete",
                "--workers", "2",
            ])
            self.assertEqual(res_q.returncode, pv.EXIT_INVALID_FOUND)
            self.assertTrue((root / "user_locked.pdf").exists())
            self.assertTrue((root / "good_1.pdf").exists())
            self.assertTrue((dq_dir / "good_1_copy.pdf").exists())
            self.assertFalse((root / "download.tmp").exists())

            # Re-scan clean corpus -> EXIT_OK
            res_ok = run_cli([str(root), "--workers", "2"])
            self.assertEqual(res_ok.returncode, pv.EXIT_OK)

    def test_atomic_repair(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdfval_rep_") as tmp:
            p = Path(tmp) / "broken_xref.pdf"
            make_valid_pdf(p, pages=1, text="Repairable")
            raw = p.read_bytes()
            p.write_bytes(raw[: raw.rfind(b"xref")])

            ok, method, pages, _ = pv.attempt_atomic_repair(
                p, pv.WorkerConfig(repair_tools=("pymupdf", "qpdf")), 10.0
            )
            self.assertTrue(ok)
            self.assertEqual(method, "pymupdf")
            self.assertEqual(pages, 1)
            self.assertFalse(list(Path(tmp).glob("*.tmp")))

    def test_crash_and_timeout_isolation(self) -> None:
        orig_loop = pv._worker_loop
        pv._worker_loop = _evil_worker_loop
        try:
            with tempfile.TemporaryDirectory(prefix="pdfval_crash_") as tmp:
                d = Path(tmp)
                files = [
                    d / "ok_1.pdf",
                    d / "killer_segfault.pdf",
                    d / "ok_2.pdf",
                    d / "killer_hang.pdf",
                    d / "ok_3.pdf",
                ]
                for f in files:
                    make_valid_pdf(f, pages=1, text=f.name)

                pool = pv.ResilientWorkerPool(
                    num_workers=2,
                    worker_cfg=pv.WorkerConfig(mode=pv.MODE_STANDARD),
                    timeout_seconds=2.0,
                )
                results = list(pool.run(files))
                by_name = {Path(r.original_path).name: r for r in results}

                self.assertEqual(len(results), 5)
                self.assertEqual(by_name["ok_1.pdf"].status, pv.STATUS_OK)
                self.assertEqual(by_name["ok_2.pdf"].status, pv.STATUS_OK)
                self.assertEqual(by_name["ok_3.pdf"].status, pv.STATUS_OK)
                self.assertEqual(by_name["killer_segfault.pdf"].status, pv.STATUS_CRASHED)
                self.assertIn("SIGSEGV", by_name["killer_segfault.pdf"].reason)
                self.assertEqual(by_name["killer_hang.pdf"].status, pv.STATUS_TIMEOUT)
        finally:
            pv._worker_loop = orig_loop

    def test_curses_tui_pty_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdfval_tui_") as tmp:
            corpus = Path(tmp) / "pdfs"
            corpus.mkdir()
            make_valid_pdf(corpus / "ok.pdf", pages=1, text="TUI")
            (corpus / "bad.pdf").write_bytes(b"")

            master_fd, slave_fd = pty.openpty()
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 110, 0, 0))
            proc = subprocess.Popen(
                [sys.executable, str(ROOT_DIR / "pdf_validator.py"), "--tui", str(corpus), "--workers", "2"],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=dict(os.environ, TERM="xterm-256color"),
                close_fds=True,
            )
            os.close(slave_fd)

            captured = bytearray()

            def drain(sec: float) -> None:
                end = time.monotonic() + sec
                while time.monotonic() < end:
                    r, _, _ = select.select([master_fd], [], [], 0.05)
                    if r:
                        try:
                            chunk = os.read(master_fd, 65536)
                            if not chunk:
                                break
                            captured.extend(chunk)
                        except OSError:
                            break

            drain(1.2)
            for key in (b"f", b"3", b"4", b"1", b"?", b" ", b"q"):
                os.write(master_fd, key)
                drain(0.12)

            os.close(master_fd)
            rc = proc.wait(timeout=5)
            out = captured.decode("utf-8", errors="replace")
            self.assertEqual(rc, 0)
            self.assertNotIn("Traceback", out)
            self.assertIn("PDF VALIDATOR", out)


if __name__ == "__main__":
    unittest.main()
