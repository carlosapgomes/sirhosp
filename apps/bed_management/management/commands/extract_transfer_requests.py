"""Management command to extract and reconcile AGHU transfer requests."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand

from apps.bed_management.reconciliation import (
    reconcile_from_xlsx,
    reconcile_transfer_requests,
)
from apps.bed_management.transfer_parser import TransferParserError
from apps.ingestion.extractors.subprocess_utils import (
    SubprocessError,
    SubprocessTimeoutError,
    run_subprocess,
)

SUMMARY_FILENAME = "transfer-extraction-summary.json"
EXPORT_XLSX_FILENAME = "transfer_requests.xlsx"
DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 300


class Command(BaseCommand):
    help = "Extract pending transfer requests from AGHU and reconcile locally."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--headless",
            action="store_true",
            default=True,
            help="Run Playwright in headless mode (default: True).",
        )
        parser.add_argument(
            "--no-headless",
            dest="headless",
            action="store_false",
            help="Run Playwright with visible browser.",
        )

    def handle(self, *args, **options) -> None:
        headless: bool = options["headless"]
        script_path = (
            Path(__file__).resolve().parents[4]
            / "automation"
            / "source_system"
            / "transfer_requests"
            / "extract_transfer_requests.py"
        )
        if not script_path.exists():
            self.stderr.write("Transfer extractor script missing.")
            sys.exit(1)

        with tempfile.TemporaryDirectory(prefix="sirhosp_transfer_cmd_") as tmpdir:
            tmpdir_path = Path(tmpdir)
            xlsx_path = tmpdir_path / EXPORT_XLSX_FILENAME
            summary_path = tmpdir_path / SUMMARY_FILENAME

            cmd = [
                sys.executable,
                str(script_path),
                "--output-dir",
                str(tmpdir_path),
                "--headless" if headless else "--no-headless",
            ]

            try:
                result = run_subprocess(
                    cmd,
                    timeout=DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
                )
            except SubprocessTimeoutError:
                self.stderr.write("Transfer request extraction failed: timeout.")
                sys.exit(1)
            except SubprocessError as exc:
                self.stderr.write(
                    f"Transfer request extraction failed: subprocess_exit_{exc.returncode}."
                )
                sys.exit(1)
            except Exception as exc:
                self.stderr.write(
                    f"Transfer request extraction failed: {type(exc).__name__}."
                )
                sys.exit(1)
            finally:
                if not summary_path.exists() and xlsx_path.exists():
                    xlsx_path.unlink(missing_ok=True)

            if result.returncode != 0:
                self.stderr.write(
                    f"Transfer request extraction failed: exit_{result.returncode}."
                )
                sys.exit(1)

            try:
                if not summary_path.exists():
                    raise TransferParserError("summary_missing")
                payload = json.loads(summary_path.read_text(encoding="utf-8"))
                expected_total = payload.get("expected_total")
                empty_confirmed = bool(payload.get("empty_confirmed", False))
                if not isinstance(expected_total, int) or expected_total < 0:
                    raise TransferParserError("invalid_summary_total")

                if empty_confirmed and expected_total == 0 and not xlsx_path.exists():
                    summary = reconcile_transfer_requests(
                        [], full_extraction_validated=True
                    )
                else:
                    if not xlsx_path.exists():
                        raise TransferParserError("xlsx_missing")
                    summary = reconcile_from_xlsx(
                        xlsx_path,
                        expected_total=expected_total,
                    )
            except TransferParserError as exc:
                self.stderr.write(
                    f"Transfer request validation failed: {exc.reason}."
                )
                sys.exit(1)
            except Exception as exc:
                self.stderr.write(
                    f"Transfer request reconciliation failed: {type(exc).__name__}."
                )
                sys.exit(1)
            finally:
                xlsx_path.unlink(missing_ok=True)
                summary_path.unlink(missing_ok=True)

            self.stdout.write(
                self.style.SUCCESS(
                    "Transfer requests reconciled: "
                    f"total_seen={summary.total_seen} "
                    f"created={summary.created} "
                    f"updated={summary.updated} "
                    f"reopened={summary.reopened} "
                    f"preserved={summary.preserved} "
                    f"closed_in_source={summary.closed_in_source}"
                )
            )
