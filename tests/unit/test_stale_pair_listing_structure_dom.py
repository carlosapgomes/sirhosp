"""Real structural read of the admissions listing on synthetic DOM (RSDP-S2 R2).

Review-1 (P1) found that the provider tests replace ``_LISTING_STRUCTURE_JS``
with prepared dictionaries, so the production selectors, the PrimeFaces
paginator interpretation and the signal extraction never ran. This module
removes that blind spot without touching the portal:

- a local headless Chromium renders pinned synthetic HTML inside an iframe
  named ``frame_pol`` (the production frame), never the hospital host;
- the production structural read (:func:`read_admissions_listing_proof`) and
  the production row parser (:func:`read_admissions_rows`) run unchanged
  against that DOM;
- the production classifier (:func:`_classify_listing_completeness`) receives
  the real payload and the real parsed rows, so completeness is decided over
  rendered evidence, not over a double.

Covers the fail-closed contract of design D3: a paginator whose active page is
not the first one is refused even when it shows a single link and a disabled
next control, a listing without paginator and without any declared total is
refused as unproven coverage, a missing table root or structure is refused,
a declared total that disagrees with the parsed rows is refused, and a valid
single-page listing with one admission row is still complete.

No login, credential, cookie, patient record or real portal is involved: every
string below is synthetic. When the image has no Chromium the module skips
honestly instead of pretending to verify the production JavaScript.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

from apps.ingestion.extractors.legacy_navigation import (
    SEL_FRAME_POL,
    read_admissions_listing_proof,
    read_admissions_rows,
)
from apps.ingestion.extractors.stale_pair_source_confirmation import (
    _classify_listing_completeness,
)
from apps.patients.stale_pair_remediation import (
    SOURCE_CAPTURE_EMPTY,
    SOURCE_CAPTURE_PAGINATED,
    SOURCE_FORMAT_UNEXPECTED,
    SOURCE_TOTAL_MISMATCH,
)


def _browser_available() -> bool:
    """True when the image can launch a local headless Chromium."""
    try:
        with sync_playwright() as playwright:
            playwright.chromium.launch(headless=True).close()
    except Exception:  # no browser in the image: honest skip, never a pass
        return False
    return True


_BROWSER_AVAILABLE = _browser_available()

pytestmark = pytest.mark.skipif(
    not _BROWSER_AVAILABLE,
    reason="local headless Chromium is required to run the production listing JS",
)

_SHELL = (
    "<!doctype html><html><body>"
    f"<iframe name='{SEL_FRAME_POL}' title='{SEL_FRAME_POL}'></iframe>"
    "</body></html>"
)

_ADMISSION_ROW = (
    '<tr data-ri="0" data-rk="SYNTH-ADM-1">'
    "<td>01/05/2026</td><td>03/05/2026</td>"
    "<td>SETOR SINTETICO</td><td>LEITO 1</td>"
    '<td><a title="Detalhes da Internação" href="#">Detalhes</a></td>'
    "</tr>"
)

_EMPTY_NOTICE_ROW = '<tr><td colspan="5">Nenhum registro encontrado</td></tr>'

_PRIMEFACES_DECLARED_TOTAL_ONE = (
    "<script>window.PrimeFaces = {widgets: {tabela: {"
    "tbody: [document.getElementById('tabelaInternacoes:resultList_data')],"
    "cfg: {paginator: {rowCount: 1}}}}};</script>"
)


def paginator_html(
    *,
    page_links: tuple[str, ...] = ("1",),
    active: str = "1",
    next_present: bool = True,
    next_enabled: bool = False,
    current: str | None = None,
) -> str:
    """PrimeFaces-shaped paginator markup for the synthetic listing."""
    links = "".join(
        f'<a class="ui-paginator-page'
        f'{" ui-state-active" if text == active else ""}">{text}</a>'
        for text in page_links
    )
    next_html = ""
    if next_present:
        next_class = "ui-paginator-next"
        if not next_enabled:
            next_class += " ui-state-disabled"
        aria = "" if next_enabled else ' aria-disabled="true"'
        next_html = f'<a class="{next_class}"{aria}>&#8250;</a>'
    current_html = (
        f'<span class="ui-paginator-current">{current}</span>' if current else ""
    )
    return f'<div class="ui-paginator">{current_html}{links}{next_html}</div>'


def listing_html(
    *,
    rows: str = _ADMISSION_ROW,
    without_body: bool = False,
    without_datatable_root: bool = False,
    paginator: str = "",
    tail: str = "",
) -> str:
    """Synthetic ``frame_pol`` document for one rendered listing state."""
    if without_body:
        table = '<table><tbody id="outraLista"></tbody></table>'
    else:
        table = (
            '<table><tbody id="tabelaInternacoes:resultList_data">'
            f"{rows}</tbody></table>"
        )
    inner = table + paginator + tail
    if not without_datatable_root:
        inner = (
            '<div class="ui-datatable" id="tabelaInternacoes">'
            f"{inner}</div>"
        )
    return f"<html><body>{inner}</body></html>"


def _frame_pol(page: Page):
    """Return the ``frame_pol`` iframe once the shell has attached it."""
    for _ in range(100):
        frame = page.frame(name=SEL_FRAME_POL)
        if frame is not None:
            return frame
        page.wait_for_timeout(20)
    raise AssertionError("the synthetic frame_pol iframe never attached")


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    """One local headless Chromium serving every synthetic DOM case."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


class RenderedListing:
    """One rendered synthetic listing read through the production seam."""

    def __init__(self, browser: Browser, document: str) -> None:
        self._page = browser.new_page()
        self._page.set_content(_SHELL)
        _frame_pol(self._page).set_content(document)
        self.proof = read_admissions_listing_proof(self._page)
        self.parsed_rows = read_admissions_rows(self._page)
        self.reason = _classify_listing_completeness(
            self.proof, parsed_rows=len(self.parsed_rows)
        )

    def close(self) -> None:
        self._page.close()


def read_rendered_listing(browser: Browser, document: str) -> RenderedListing:
    """Read one synthetic listing through production code."""
    return RenderedListing(browser, document)


def test_a_valid_single_page_listing_is_complete_on_real_dom(browser: Browser) -> None:
    listing = read_rendered_listing(
        browser,
        listing_html(
            paginator=paginator_html(current="Exibindo 1-1 de 1", page_links=("1",))
        ),
    )
    try:
        assert listing.proof.table_found
        assert listing.proof.admission_rows == 1
        assert listing.proof.paginator_present
        assert listing.proof.paginator_page_index == 0
        assert listing.proof.paginator_total == 1
        assert listing.parsed_rows == [
            {
                "admissionKey": "SYNTH-ADM-1",
                "admissionStart": date(2026, 5, 1),
                "admissionEnd": date(2026, 5, 3),
                "ward": "SETOR SINTETICO",
                "bed": "LEITO 1",
            }
        ]
        assert listing.reason is None
    finally:
        listing.close()


def test_a_declared_total_without_paginator_proves_coverage(
    browser: Browser,
) -> None:
    """No paginator: an equal declared total is the positive coverage proof."""
    listing = read_rendered_listing(
        browser,
        listing_html(tail=_PRIMEFACES_DECLARED_TOTAL_ONE),
    )
    try:
        assert not listing.proof.paginator_present
        assert listing.proof.configured_total == 1
        assert listing.reason is None
    finally:
        listing.close()


def test_a_missing_datatable_root_refuses_a_matching_widget_total(
    browser: Browser,
) -> None:
    """Review-2 P1(a): no recognized root refuses even a coincident total.

    The old fail-open: the render body existed, the PrimeFaces widget still
    declared ``rowCount=1`` and the single rendered row matched it, so the
    listing looked complete without any recognized ``.ui-datatable`` root.
    """
    listing = read_rendered_listing(
        browser,
        listing_html(
            without_datatable_root=True,
            tail=_PRIMEFACES_DECLARED_TOTAL_ONE,
        ),
    )
    try:
        assert listing.reason == SOURCE_FORMAT_UNEXPECTED
    finally:
        listing.close()


def test_a_missing_next_control_cannot_prove_the_first_page(
    browser: Browser,
) -> None:
    """Review-2 P1(b): an absent next control is not an explicitly disabled one.

    With a paginator, one active link on the first page and a declared total
    matching the single row, the old fail-open accepted the capture because
    the missing control was coerced to ``nextEnabled=false``.
    """
    listing = read_rendered_listing(
        browser,
        listing_html(
            paginator=paginator_html(
                page_links=("1",),
                active="1",
                next_present=False,
                current="Exibindo 1-1 de 1",
            )
        ),
    )
    try:
        assert listing.reason == SOURCE_CAPTURE_PAGINATED
    finally:
        listing.close()


@pytest.mark.parametrize(
    ("case", "document", "expected"),
    [
        (
            # The fail-open review-1 found: one link, disabled next, page 3.
            "non_zero_active_page_with_single_link",
            listing_html(
                paginator=paginator_html(page_links=("3",), active="3")
            ),
            SOURCE_CAPTURE_PAGINATED,
        ),
        (
            "enabled_next_control",
            listing_html(paginator=paginator_html(next_enabled=True)),
            SOURCE_CAPTURE_PAGINATED,
        ),
        (
            "missing_next_control",
            listing_html(
                paginator=paginator_html(current="Exibindo 1-1 de 1", next_present=False)
            ),
            SOURCE_CAPTURE_PAGINATED,
        ),
        (
            "no_paginator_and_no_declared_total",
            listing_html(),
            SOURCE_CAPTURE_PAGINATED,
        ),
        (
            "missing_datatable_root",
            listing_html(without_datatable_root=True),
            SOURCE_FORMAT_UNEXPECTED,
        ),
        (
            "missing_admission_table_body",
            listing_html(without_body=True),
            SOURCE_FORMAT_UNEXPECTED,
        ),
        (
            "declared_total_above_parsed_rows",
            listing_html(
                paginator=paginator_html(current="Exibindo 1-1 de 3")
            ),
            SOURCE_TOTAL_MISMATCH,
        ),
        (
            "empty_listing_notice",
            listing_html(rows=_EMPTY_NOTICE_ROW),
            SOURCE_CAPTURE_EMPTY,
        ),
    ],
)
def test_incomplete_rendered_listings_are_refused(
    browser: Browser, case: str, document: str, expected: str
) -> None:
    listing = read_rendered_listing(browser, document)
    try:
        assert listing.reason == expected, case
    finally:
        listing.close()
