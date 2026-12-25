#!/usr/bin/env python3
"""Standalone Playwright extractor for AGHU 'Atender Solicitação de Transferência'.

Strict PHI/PII hygiene:
- Never prints patient names, prontuários, or doctor names.
- Never stores downloaded files inside the repository.
- Always deletes temporary staging `.xlsx` files in a ``finally`` block.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openpyxl import load_workbook
from playwright.sync_api import Frame, Page, sync_playwright

_CURRENT_DIR = Path(__file__).resolve().parent
_SOURCE_SYSTEM_DIR = _CURRENT_DIR.parent
_PROJECT_ROOT = _CURRENT_DIR.parent.parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(_SOURCE_SYSTEM_DIR))

from proxy_config import get_playwright_proxy  # noqa: E402
from source_system import fechar_dialogos_iniciais  # noqa: E402

from apps.ingestion.extractors.legacy_session_bootstrap import (  # noqa: E402
    LegacyLoginCredentials,
    bootstrap_legacy_session,
)

DEFAULT_TIMEOUT_MS = 180_000
TRANSFER_TAB_ID = "20329"
TRANSFER_FRAME_NAME = "i_frame_atender_solicitação_de_transferência"
SUMMARY_FILENAME = "transfer-extraction-summary.json"
EXPORT_XLSX_FILENAME = "transfer_requests.xlsx"

_PAGINATOR_TOTAL_RE = re.compile(r"\bde\s+(\d+)\s+registros?\b", re.IGNORECASE)


class TransferExtractionError(RuntimeError):
    """Fixed, PHI-free extraction failure reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extrai solicitações pendentes de transferência do AGHU (PHI-free)."
    )
    parser.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Executa Chromium em modo headless (default: true).",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Diretório temporário de handoff gerenciado pelo chamador.",
    )
    return parser.parse_args()


def _parse_paginator_total(paginator_text: str | None) -> int | None:
    cleaned = " ".join((paginator_text or "").split())
    if not cleaned:
        return None
    match = _PAGINATOR_TOTAL_RE.search(cleaned)
    if match:
        return int(match.group(1))
    if "nenhum registro" in cleaned.casefold():
        return 0
    return None


def _wait_ajax_idle(frame: Frame, page: Page, timeout_ms: int = 30_000) -> bool:
    stable = 0
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        try:
            status = frame.evaluate(
                """() => {
                    const isVisible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        const ariaHidden = (
                            el.getAttribute('aria-hidden') || ''
                        ).toLowerCase() === 'true';
                        return (
                            !ariaHidden
                            && style.display !== 'none'
                            && style.visibility !== 'hidden'
                            && rect.width > 0
                            && rect.height > 0
                        );
                    };
                    const loading = document.querySelector('#form_loading');
                    let queueEmpty = true;
                    try {
                        if (window.PrimeFaces?.ajax?.Queue) {
                            if (typeof window.PrimeFaces.ajax.Queue.isEmpty === 'function') {
                                queueEmpty = window.PrimeFaces.ajax.Queue.isEmpty();
                            } else if (Array.isArray(window.PrimeFaces.ajax.Queue.requests)) {
                                queueEmpty = window.PrimeFaces.ajax.Queue.requests.length === 0;
                            }
                        }
                    } catch (_) {}
                    return { queueEmpty, loadingVisible: isVisible(loading) };
                }"""
            )
        except Exception:
            status = {"queueEmpty": True, "loadingVisible": False}

        if status.get("queueEmpty") and not status.get("loadingVisible"):
            stable += 1
            if stable >= 3:
                return True
        else:
            stable = 0
        page.wait_for_timeout(250)
    return False


def _open_transfer_screen(page: Page) -> None:
    opened = page.evaluate(
        """(tabId) => {
            const norm = (s) => (s || '')
                .normalize('NFD')
                .replace(/[\\u0300-\\u036f]/g, '')
                .replace(/\\s+/g, ' ')
                .trim()
                .toLowerCase();
            const anchors = Array.from(document.querySelectorAll('a'));
            const byTabId = anchors.find((a) => {
                const onclick = a.getAttribute('onclick') || '';
                return (
                    onclick.includes(`tab.addTab("${tabId}"`)
                    || onclick.includes(`tab.addTab('${tabId}'`)
                );
            });
            const byLabel = anchors.find(
                (a) => norm(a.textContent || '') === 'atender solicitacao de transferencia'
            );
            const target = byTabId || byLabel;
            if (!target) return false;
            target.click();
            return true;
        }""",
        TRANSFER_TAB_ID,
    )
    if not opened:
        raise TransferExtractionError("menu_item_not_found")


def _wait_for_transfer_frame(
    page: Page, before_names: set[str], timeout_ms: int = 30_000
) -> Frame:
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        exact = page.frame(name=TRANSFER_FRAME_NAME)
        if exact is not None:
            try:
                exact.locator("body").first.wait_for(state="attached", timeout=1500)
                return exact
            except Exception:
                pass

        for fr in page.frames:
            if fr == page.main_frame:
                continue
            name = fr.name or ""
            if (
                name not in before_names
                or "transfer" in name.lower()
                or "solicita" in name.lower()
            ):
                try:
                    fr.locator("body").first.wait_for(state="attached", timeout=1500)
                    return fr
                except Exception:
                    pass
        page.wait_for_timeout(300)
    raise TransferExtractionError("transfer_frame_timeout")


def _assert_pending_filter(frame: Frame, timeout_ms: int = 15_000) -> None:
    try:
        frame.locator(
            '[id="situacao:situacao:inputId_input"], '
            '[id="situacao:situacao:inputId_label"]'
        ).first.wait_for(state="attached", timeout=timeout_ms)
    except Exception as exc:
        raise TransferExtractionError("unexpected_filter_state") from exc

    label = frame.evaluate(
        """() => {
            const sel = document.querySelector('[id="situacao:situacao:inputId_input"]');
            if (sel && sel.selectedOptions && sel.selectedOptions.length > 0) {
                return (sel.selectedOptions[0].textContent || '').replace(/\\s+/g, ' ').trim();
            }
            const pfLabel = document.querySelector('[id="situacao:situacao:inputId_label"]');
            if (pfLabel) {
                return (pfLabel.textContent || '').replace(/\\s+/g, ' ').trim();
            }
            return null;
        }"""
    )
    if not isinstance(label, str) or not label or label.casefold() != "pendente":
        raise TransferExtractionError("unexpected_filter_state")


def _click_search(frame: Frame) -> None:
    btn = frame.locator('[id="bt_pesquisar:button"]')
    if btn.count() == 0:
        btn = frame.get_by_role("button", name=re.compile(r"^Pesquisar$", re.I))
    try:
        btn.first.wait_for(state="visible", timeout=15_000)
        btn.first.click(timeout=15_000)
    except Exception as exc:
        raise TransferExtractionError("search_button_failed") from exc


def _click_export_button(frame: Frame, page: Page) -> None:
    try:
        frame.locator('[title="Exportar para Arquivo"]').wait_for(
            state="attached", timeout=15_000
        )
    except Exception as exc:
        raise TransferExtractionError("export_button_missing") from exc
    page.wait_for_timeout(300)
    clicked = frame.evaluate(
        """() => {
            const btn = document.querySelector('[title="Exportar para Arquivo"]');
            if (!btn) return false;
            btn.scrollIntoView({ block: 'center' });
            btn.click();
            return true;
        }"""
    )
    if not clicked:
        raise TransferExtractionError("export_button_click_failed")
    page.wait_for_timeout(400)


def _click_xls_tudo(frame: Frame) -> None:
    clicked = frame.evaluate(
        """() => {
            const all = document.querySelectorAll('a');
            for (const a of all) {
                if (a.offsetParent === null) continue;
                const t = (a.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                if (t === 'xls (tudo)') {
                    a.scrollIntoView({ block: 'center' });
                    a.click();
                    return true;
                }
            }
            return false;
        }"""
    )
    if not clicked:
        raise TransferExtractionError("xls_tudo_click_failed")


def _read_table_state(frame: Frame) -> dict[str, Any]:
    return frame.evaluate(
        """() => {
            const tbody = document.querySelector('tbody.ui-datatable-data');
            const rows = tbody ? Array.from(tbody.querySelectorAll('tr')) : [];
            const paginator = document.querySelector('.ui-paginator-current');
            const exportBtn = document.querySelector('[title="Exportar para Arquivo"]');
            const normalizedBody = (tbody?.textContent || '').replace(/\\s+/g, ' ').trim();
            const emptyMessage = normalizedBody.includes('Nenhum registro');
            const dataRows = emptyMessage
                ? 0
                : rows.filter((tr) => tr.querySelectorAll('td').length > 1).length;
            return {
                tbodyPresent: Boolean(tbody),
                dataRowsPage1: dataRows,
                emptyMessage,
                paginatorText: paginator
                    ? (paginator.textContent || '').replace(/\\s+/g, ' ').trim()
                    : null,
                hasExportBtn: Boolean(exportBtn),
            };
        }"""
    )


def _count_xlsx_data_rows(xlsx_path: Path) -> int:
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        sheet_name = "resultList1" if "resultList1" in wb.sheetnames else wb.sheetnames[0]
        ws = wb[sheet_name]
        rows_iter = ws.iter_rows(values_only=True)
        next(rows_iter, None)
        return sum(
            1
            for row in rows_iter
            if row is not None
            and not all(v is None or str(v).strip() == "" for v in row)
        )
    finally:
        wb.close()


def main() -> int:
    load_dotenv(_PROJECT_ROOT / ".env")
    args = parse_args()

    url = os.environ.get("SOURCE_SYSTEM_URL", "").strip()
    username = os.environ.get("SOURCE_SYSTEM_USERNAME", "").strip()
    password = os.environ.get("SOURCE_SYSTEM_PASSWORD", "").strip()
    if not url or not username or not password:
        print("reason=missing_source_credentials", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir) if args.output_dir else None
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)

    staging_dir = Path(tempfile.mkdtemp(prefix="sirhosp_transfer_stage_"))
    proxy = get_playwright_proxy()

    try:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {
                "headless": args.headless,
                "args": ["--ignore-certificate-errors"],
            }
            if proxy:
                launch_kwargs["proxy"] = proxy

            browser = pw.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(
                    ignore_https_errors=True,
                    accept_downloads=True,
                )
                page = context.new_page()
                try:
                    bootstrap_legacy_session(
                        page,
                        credentials=LegacyLoginCredentials(
                            url=url,
                            username=username,
                            password=password,
                        ),
                        login_timeout=DEFAULT_TIMEOUT_MS // 1000,
                    )
                    fechar_dialogos_iniciais(page)
                except Exception as exc:
                    raise TransferExtractionError("legacy_login_failed") from exc

                before_names = {
                    fr.name or "" for fr in page.frames if fr != page.main_frame
                }
                _open_transfer_screen(page)
                frame = _wait_for_transfer_frame(page, before_names, timeout_ms=30_000)
                _assert_pending_filter(frame)
                _wait_ajax_idle(frame, page, timeout_ms=15_000)
                _click_search(frame)
                _wait_ajax_idle(frame, page, timeout_ms=30_000)
                page.wait_for_timeout(500)

                table_state = _read_table_state(frame)
                if not table_state.get("tbodyPresent"):
                    raise TransferExtractionError("transfer_table_missing")

                expected_total = _parse_paginator_total(table_state.get("paginatorText"))
                empty_confirmed = bool(table_state.get("emptyMessage"))
                if expected_total is None:
                    if empty_confirmed and table_state.get("dataRowsPage1") == 0:
                        expected_total = 0
                    else:
                        raise TransferExtractionError("paginator_unavailable")

                summary_payload: dict[str, Any] = {
                    "expected_total": expected_total,
                    "empty_confirmed": empty_confirmed and expected_total == 0,
                }

                if summary_payload["empty_confirmed"] and not table_state.get("hasExportBtn"):
                    if output_dir is not None:
                        (output_dir / SUMMARY_FILENAME).write_text(
                            json.dumps(summary_payload),
                            encoding="utf-8",
                        )
                    print("status=success expected_total=0 empty_confirmed=true")
                    return 0

                if not table_state.get("hasExportBtn"):
                    raise TransferExtractionError("export_button_missing")

                _click_export_button(frame, page)
                try:
                    with page.expect_download(timeout=120_000) as download_info:
                        _click_xls_tudo(frame)
                except TransferExtractionError:
                    raise
                except Exception as exc:
                    raise TransferExtractionError("download_failed") from exc

                download = download_info.value
                dl_path = download.path()
                if dl_path is None:
                    raise TransferExtractionError("download_missing_file")

                staged_xlsx = staging_dir / EXPORT_XLSX_FILENAME
                shutil.copy2(dl_path, staged_xlsx)

                if output_dir is not None:
                    shutil.copy2(staged_xlsx, output_dir / EXPORT_XLSX_FILENAME)
                    (output_dir / SUMMARY_FILENAME).write_text(
                        json.dumps(summary_payload),
                        encoding="utf-8",
                    )
                    print(f"status=success expected_total={expected_total}")
                else:
                    row_count = _count_xlsx_data_rows(staged_xlsx)
                    print(
                        f"status=success expected_total={expected_total} "
                        f"xlsx_rows={row_count}"
                    )
                return 0
            finally:
                browser.close()
    except TransferExtractionError as exc:
        print(f"reason={exc.reason}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"reason=unexpected_{type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
