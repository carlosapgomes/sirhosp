"""Browser journey: real sector selection on the post-discharge page.

PMDS-S2 R7: a real user logs in through the site form, opens the dedicated
page on ``live_server`` with synthetic PostgreSQL fixtures, sees the sector
selector, table, unknown row, coverage and methodology, changes the selected
sector (including the dedicated ``Setor não identificado`` value) and gets an
actionable error for a sector that does not exist in the cohort.

The harness mirrors ``tests/integration/test_pending_items_browser.py``:
every CDN URL from the shell is fulfilled from the pinned local fixtures in
``tests/fixtures/browser_assets/``; every other external request is aborted.
Missing fixtures, browser or login are infrastructure blocks, never a skip.
No production source is contacted and every fixture is synthetic.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from playwright.sync_api import Browser, Page, ViewportSize, sync_playwright

from apps.census.models import BedStatus, CensusSnapshot
from apps.census.services import MINIMUM_CENSUS_SECTORS
from apps.discharges.indicators import previous_complete_month
from apps.discharges.models import DischargeRecord
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    Patient,
)

TZ = ZoneInfo("America/Bahia")
ASSETS_DIR = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "browser_assets"
)
UNKNOWN_SECTOR_KEY = "__unknown__"

# Non-allowed HTTP destination used to prove that every request outside the
# live-server origin is aborted. The resolver rule below pins this reserved
# test host to loopback, so even a broken harness cannot send external
# traffic; the regression asserts the route-level abort, not a network error.
EXTERNAL_HTTP_PROBE = (
    "http://pmds-s2-external.invalid:9/pmds-s2-external-probe"
)
BROWSER_ARGS = ("--host-resolver-rules=MAP pmds-s2-external.invalid 127.0.0.1",)

# Shell CDN URL -> pinned fixture filename and MIME type. Same shell assets
# used by the existing browser harness plus the pinned Chart.js 4.4.0 payload
# that the discharge pages load.
ALL_ROUTES: tuple[tuple[str, str, str], ...] = (
    (
        "https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js",
        "chart.js-4.4.0.umd.min.js",
        "text/javascript",
    ),
    (
        "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css",
        "bootstrap-5.3.3.min.css",
        "text/css",
    ),
    (
        "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.css",
        "bootstrap-icons-1.11.3.css",
        "text/css",
    ),
    (
        "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js",
        "bootstrap-5.3.3.bundle.min.js",
        "text/javascript",
    ),
    ("https://unpkg.com/htmx.org@2.0.4", "htmx-2.0.4.js", "text/javascript"),
    ("**/static/css/sirhosp.css", "sirhosp-theme.css", "text/css"),
    (
        "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff2*",
        "bootstrap-icons.woff2",
        "font/woff2",
    ),
    (
        "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff*",
        "bootstrap-icons.woff",
        "font/woff",
    ),
)


class BrowserInfrastructureBlocked(RuntimeError):
    """Pinned browser fixtures are unavailable in this environment."""


def _load_fixtures() -> dict[str, tuple[bytes, str]]:
    missing = [
        filename for _, filename, _ in ALL_ROUTES if not (ASSETS_DIR / filename).is_file()
    ]
    if missing:
        raise BrowserInfrastructureBlocked(
            "Browser fixtures ausentes: "
            + ", ".join(missing)
            + ". Rode com acesso a rede: "
            "python tests/fixtures/browser_assets/fetch_pinned_assets.py"
        )
    return {
        filename: ((ASSETS_DIR / filename).read_bytes(), mime)
        for _, filename, mime in ALL_ROUTES
    }


@pytest.fixture(autouse=True)
def _allow_sync_django_under_playwright_loop(monkeypatch):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "1")


@pytest.fixture
def routed_browser_page(live_server):
    """Yield a page factory plus the observed served/aborted requests.

    One catch-all route handles every destination: pinned CDN/static URLs are
    fulfilled from local fixtures, the exact live-server origin is allowed and
    every other request (including external HTTP) is aborted before it can
    leave the browser.
    """
    payloads = _load_fixtures()
    served: list[str] = []
    aborted: list[str] = []
    live_origin = urlsplit(live_server.url)
    allowed_origin = (live_origin.scheme, live_origin.netloc)
    with sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(args=list(BROWSER_ARGS))
        try:

            def _new_page(viewport: ViewportSize | None = None) -> Page:
                if viewport is None:
                    viewport = {"width": 1280, "height": 900}
                page = browser.new_page(viewport=viewport)

                def _dispatch(route, *rest):
                    request_url = route.request.url
                    request_origin = urlsplit(request_url)
                    for pattern, filename, mime in ALL_ROUTES:
                        candidate = request_url
                        if pattern.startswith("**/"):
                            # The theme CSS pattern is origin-free so it can
                            # match live_server's dynamic port; pin it to the
                            # exact live origin instead of any destination.
                            if (
                                request_origin.scheme,
                                request_origin.netloc,
                            ) != allowed_origin:
                                continue
                            candidate = (
                                f"{request_origin.scheme}://"
                                f"{request_origin.netloc}{request_origin.path}"
                            )
                        if not fnmatchcase(candidate, pattern):
                            continue
                        served.append(pattern)
                        body = payloads[filename][0]
                        route.fulfill(status=200, body=body, content_type=mime)
                        return

                    if (
                        request_origin.scheme,
                        request_origin.netloc,
                    ) == allowed_origin:
                        route.continue_()
                        return

                    aborted.append(request_url)
                    route.abort()

                page.route("**/*", _dispatch)
                return page

            yield _new_page, served, aborted
        finally:
            browser.close()


def _run() -> IngestionRun:
    return IngestionRun.objects.create(
        status="succeeded", intent="census_extraction"
    )


def _complete_photo(
    captured_at: datetime,
    occupied: list[tuple[str, str, str, str]],
) -> None:
    run = _run()
    distinct = {name for _record, _code, name, _bed in occupied}
    rows = [
        CensusSnapshot(
            captured_at=captured_at,
            ingestion_run=run,
            setor=f"SETOR CENSO {index:03d}",
            setor_codigo=f"E{index:03d}",
            leito=f"E{index:03d}",
            prontuario="",
            nome="DESOCUPADO",
            bed_status=BedStatus.EMPTY,
        )
        for index in range(max(0, MINIMUM_CENSUS_SECTORS - len(distinct)))
    ]
    rows.extend(
        CensusSnapshot(
            captured_at=captured_at,
            ingestion_run=run,
            setor=name,
            setor_codigo=code,
            leito=bed,
            prontuario=record,
            nome="PACIENTE SINTETICO",
            bed_status=BedStatus.OCCUPIED,
        )
        for record, code, name, bed in occupied
    )
    CensusSnapshot.objects.bulk_create(rows)


def _admission(record: str, *, start: datetime) -> Admission:
    patient = Patient.objects.create(
        patient_source_key=record,
        source_system="tasy",
        name="PACIENTE SINTETICO",
    )
    return Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=f"ADM-{record}",
        admission_date=start,
    )


def _discharge(
    record: str,
    *,
    exit_at: datetime,
    admission: Admission | None,
    alta_hours: float = 6,
) -> DischargeRecord:
    return DischargeRecord.objects.create(
        prontuario=record,
        data_internacao=f"INT-{record}",
        nome="PACIENTE SINTETICO",
        leito="",
        alta_em=exit_at - timedelta(hours=alta_hours),
        saida_em=exit_at,
        admission=admission,
        reconciliation_status=RECONCILIATION_STATUS_RECONCILED,
    )


def _make_user(username: str = "pmds_s2_browser") -> User:
    return User.objects.create_user(username=username, password="pw123456")


def _login(page: Page, base_url: str, username: str) -> None:
    page.goto(f"{base_url}/login/", wait_until="domcontentloaded")
    page.fill("#id_username", username)
    page.fill("#id_password", "pw123456")
    page.click("button[type=submit]")
    page.wait_for_url("**/painel/**", timeout=15000)


def _seed_scene() -> None:
    period = previous_complete_month(timezone.now())
    first_exit = datetime.combine(
        period.start.replace(day=10), datetime.min.time(), tzinfo=TZ
    ) + timedelta(hours=14)
    second_exit = first_exit + timedelta(days=1)
    first_photo = first_exit - timedelta(hours=7)
    second_photo = second_exit - timedelta(hours=7)
    _complete_photo(
        first_photo,
        [("P1", "640", "CLINICA MEDICA", "L01")],
    )
    _complete_photo(
        second_photo,
        [("P2", "641", "UTI GERAL", "L02")],
    )
    # Admissions are derived from the seeded photographs, never from the
    # wall clock, so the chronology is stable on every calendar day.
    admission_one = _admission("P1", start=first_photo - timedelta(days=5))
    admission_two = _admission("P2", start=second_photo - timedelta(days=5))
    _discharge("P1", exit_at=first_exit, admission=admission_one, alta_hours=6)
    _discharge("P2", exit_at=second_exit, admission=admission_two, alta_hours=10)
    # No link: the hospital count includes it; the sector is unknown.
    _discharge("P3", exit_at=first_exit, admission=None, alta_hours=20)


@pytest.mark.django_db(transaction=True)
class TestRealSectorJourney:
    def test_login_selector_unknown_coverage_and_methodology(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, served, aborted = routed_browser_page
        _make_user()
        _seed_scene()
        page = new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        _login(page, live_server.url, "pmds_s2_browser")
        page.goto(
            f"{live_server.url}/painel/altas/permanencia/",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("#sector-filter", timeout=15000)

        options = page.locator("#id_setor option").all_inner_texts()
        option_values = page.locator("#id_setor option").evaluate_all(
            "nodes => nodes.map(node => node.value)"
        )
        assert "Hospital inteiro" in options
        assert any("640" in option and "CLINICA MEDICA" in option for option in options)
        assert any("641" in option and "UTI GERAL" in option for option in options)
        assert "Setor não identificado" in options
        assert "" in option_values
        assert "sector:640" in option_values
        assert "sector:641" in option_values
        assert UNKNOWN_SECTOR_KEY in option_values

        table = page.locator("[data-testid='sector-table']").inner_text()
        assert "640" in table
        assert "641" in table
        assert "Setor não identificado" in table
        assert "Defasagem máxima" in table

        coverage = page.locator("[data-testid='coverage-summary']").inner_text()
        assert "Altas capturadas" in coverage
        assert "3 de 3" in coverage
        assert "2 de 3" in coverage

        content = page.content()
        assert "último censo" in content.lower()
        assert "não reparte transferências" in content
        assert "inferid" in content.lower()
        assert "PACIENTE SINTETICO" not in content
        assert "LEITO" not in content

        hospital_before = page.locator(
            "[data-testid='hospital-median']"
        ).inner_text()

        page.select_option("#id_setor", "sector:640")
        with page.expect_navigation():
            page.click("#sector-filter-submit")
        assert page.evaluate(
            "new URLSearchParams(location.search).get('setor')"
        ) == "sector:640"
        selected = page.locator("[data-testid='selected-scope']").inner_text()
        assert "640" in selected
        assert "CLINICA MEDICA" in selected
        assert "6,0" in selected
        assert page.locator("[data-testid='hospital-median']").inner_text() == (
            hospital_before
        )

        page.select_option("#id_setor", UNKNOWN_SECTOR_KEY)
        with page.expect_navigation():
            page.click("#sector-filter-submit")
        assert f"setor={UNKNOWN_SECTOR_KEY}" in page.url
        unknown = page.locator("[data-testid='selected-scope']").inner_text()
        assert "Setor não identificado" in unknown
        assert "1" in unknown

        page.goto(
            f"{live_server.url}/painel/altas/permanencia/?setor=NAO-EXISTE",
            wait_until="domcontentloaded",
        )
        error = page.locator("[data-testid='sector-error']").inner_text()
        assert "não existe" in error
        assert "Limpar filtro de setor" in page.content()

        assert errors == []
        assert aborted == []
        for url, filename, _ in ALL_ROUTES:
            if url.startswith("**") or filename == "bootstrap-icons.woff":
                continue
            assert url in served

    def test_late_month_clock_keeps_seeded_photographs_inside_admissions(
        self, live_server, routed_browser_page, monkeypatch
    ) -> None:
        frozen_now = datetime(2025, 12, 31, 12, 0, tzinfo=TZ)
        monkeypatch.setattr(timezone, "now", lambda: frozen_now)
        new_page, _served, aborted = routed_browser_page
        _make_user(username="pmds_s2_late_month")
        _seed_scene()
        page = new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        _login(page, live_server.url, "pmds_s2_late_month")
        page.goto(
            f"{live_server.url}/painel/altas/permanencia/",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("#sector-filter", timeout=15000)

        options = page.locator("#id_setor option").all_inner_texts()
        coverage = page.locator("[data-testid='coverage-summary']").inner_text()

        assert any("640" in option and "CLINICA MEDICA" in option for option in options)
        assert any("641" in option and "UTI GERAL" in option for option in options)
        assert "2 de 3" in coverage
        assert errors == []
        assert aborted == []

    def test_non_allowed_http_destination_is_aborted(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served, aborted = routed_browser_page
        page = new_page()
        page.goto(f"{live_server.url}/login/", wait_until="domcontentloaded")

        outcome = page.evaluate(
            """async (url) => {
                const controller = new AbortController();
                const timer = setTimeout(() => controller.abort(), 3000);
                try {
                    await fetch(url, {mode: "no-cors", signal: controller.signal});
                    return "reached";
                } catch (error) {
                    return "blocked";
                } finally {
                    clearTimeout(timer);
                }
            }""",
            EXTERNAL_HTTP_PROBE,
        )

        assert outcome == "blocked"
        assert aborted == [EXTERNAL_HTTP_PROBE]

    def test_empty_selection_keeps_hospital_scope(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served, aborted = routed_browser_page
        _make_user(username="pmds_s2_browser_hospital")
        _seed_scene()
        page = new_page(viewport={"width": 390, "height": 844})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        _login(page, live_server.url, "pmds_s2_browser_hospital")
        page.goto(
            f"{live_server.url}/painel/altas/permanencia/",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("#sector-filter", timeout=15000)
        selected_value = page.locator("#id_setor").input_value()

        assert selected_value == ""
        assert page.locator("[data-testid='selected-scope']").count() == 0
        assert page.locator("[data-testid='hospital-median']").count() == 1
        assert errors == []
        assert aborted == []


CHART_JS_ROUTE = "https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"
S3_NOW = datetime(2025, 12, 8, 14, 30, tzinfo=TZ)


def _seed_period_scene() -> None:
    """Synthetic November cohort across weeks and scopes, plus one unknown.

    P1 settles in ``CLINICA MEDICA`` (640) on 04/11 with 6 h, P2 in
    ``UTI GERAL`` (641) on 06/11 with 10 h, and P3 exits on 12/11 with 4 h
    without any historical link (unknown sector).
    """
    _complete_photo(
        datetime(2025, 11, 4, 7, 0, tzinfo=TZ),
        [("P1", "640", "CLINICA MEDICA", "L01")],
    )
    _complete_photo(
        datetime(2025, 11, 6, 9, 0, tzinfo=TZ),
        [("P2", "641", "UTI GERAL", "L02")],
    )
    admission_one = _admission(
        "P1", start=datetime(2025, 10, 30, 8, 0, tzinfo=TZ)
    )
    admission_two = _admission(
        "P2", start=datetime(2025, 11, 1, 8, 0, tzinfo=TZ)
    )
    _discharge(
        "P1",
        exit_at=datetime(2025, 11, 4, 14, 0, tzinfo=TZ),
        admission=admission_one,
        alta_hours=6,
    )
    _discharge(
        "P2",
        exit_at=datetime(2025, 11, 6, 16, 0, tzinfo=TZ),
        admission=admission_two,
        alta_hours=10,
    )
    _discharge(
        "P3",
        exit_at=datetime(2025, 11, 12, 12, 0, tzinfo=TZ),
        admission=None,
        alta_hours=4,
    )


def _chart_snapshot(page: Page) -> dict:
    """Read the real Chart.js instance bound to the trend canvas."""
    snapshot = page.evaluate(
        """() => {
            const canvas = document.getElementById('trend-chart');
            const payload = JSON.parse(
                document.getElementById('trend-data').textContent
            );
            const built = window.Chart ? Chart.getChart(canvas) : null;
            return {
                version: window.Chart ? Chart.version : null,
                isChartInstance: !!(built && built.data && built.data.datasets),
                payload: payload,
                labels: built ? built.data.labels : null,
                selected: built ? built.data.datasets[0].data : null,
                hospital: built && built.data.datasets.length > 1
                    ? built.data.datasets[1].data : null,
            };
        }"""
    )
    assert snapshot is not None
    return snapshot


def _trend_rows(page: Page) -> list[dict[str, str]]:
    return page.locator("[data-testid='trend-row']").evaluate_all(
        """nodes => nodes.map(node => ({
            start: node.dataset.bucketStart,
            end: node.dataset.bucketEnd,
            captured: node.dataset.captured,
            valid: node.dataset.valid,
            median: node.querySelector("[data-testid='trend-median']").innerText.trim(),
        }))"""
    )


def _tooltip_lines(page: Page, index: int) -> list[str]:
    """Read the real Chart.js tooltip lines for one bucket index.

    The active elements are set on the real instance returned by
    ``Chart.getChart``; the tooltip is then recomputed by the library itself,
    so the registered ``label`` callbacks run exactly as on a real hover.
    """
    lines = page.evaluate(
        """(index) => {
            const canvas = document.getElementById('trend-chart');
            const chart = Chart.getChart(canvas);
            const elements = chart.data.datasets.map((_dataset, datasetIndex) => (
                {datasetIndex, index}
            ));
            chart.tooltip.setActiveElements(elements, {x: 0, y: 0});
            chart.tooltip.update();
            return chart.tooltip.body.map(item => item.lines.join(' '));
        }""",
        index,
    )
    assert lines
    return lines


def _format_hours(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}".replace(".", ",") + " h"


@pytest.mark.django_db(transaction=True)
class TestPeriodTrendJourney:
    """Real browser journey: altas → summary → analysis → periods → trend."""

    def test_summary_analysis_filters_and_real_chart(
        self, live_server, routed_browser_page, monkeypatch
    ) -> None:
        monkeypatch.setattr(timezone, "now", lambda: S3_NOW)
        new_page, served, aborted = routed_browser_page
        _make_user(username="pmds_s3_browser")
        _seed_period_scene()
        page = new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        _login(page, live_server.url, "pmds_s3_browser")

        # 1. Compact entry on the existing discharge page.
        page.goto(f"{live_server.url}/painel/altas/", wait_until="domcontentloaded")
        page.wait_for_selector("[data-testid='discharge-summary']", timeout=15000)
        summary = page.locator("[data-testid='discharge-summary']").inner_text()
        assert "01/11/2025" in summary
        assert "30/11/2025" in summary
        # Median of the three individual durations (4 h, 6 h, 10 h).
        assert "6,0 h" in summary
        assert "3 de 3" in summary
        # The volume series and its own day window are untouched.
        assert page.locator("#dischargeChart").count() == 1
        assert page.locator("text=SMA 7 dias").count() >= 1

        with page.expect_navigation():
            page.click("[data-testid='discharge-summary-link']")
        assert page.url.split("?")[0].endswith("/painel/altas/permanencia/")
        assert "periodo=previous_month" in page.url
        assert "dias=" not in page.url

        # 2. Analysis opens on the previous complete month with a real chart.
        page.wait_for_selector("#period-filter", timeout=15000)
        effective = page.locator("[data-testid='period-effective']").inner_text()
        assert "01/11/2025" in effective
        assert "30/11/2025" in effective

        snapshot = _chart_snapshot(page)
        assert snapshot["version"] == "4.4.0"
        assert snapshot["isChartInstance"] is True
        assert snapshot["labels"] == [
            "01/11/2025 a 02/11/2025",
            "03/11/2025 a 09/11/2025",
            "10/11/2025 a 16/11/2025",
            "17/11/2025 a 23/11/2025",
            "24/11/2025 a 30/11/2025",
        ]
        assert snapshot["selected"] == [None, 8.0, 4.0, None, None]
        assert snapshot["hospital"] is None
        assert snapshot["payload"]["selected_median"] == snapshot["selected"]

        rows = _trend_rows(page)
        assert [row["start"] for row in rows] == [
            "2025-11-01",
            "2025-11-03",
            "2025-11-10",
            "2025-11-17",
            "2025-11-24",
        ]
        assert [row["median"] for row in rows] == [
            _format_hours(value) for value in snapshot["selected"]
        ]

        # 3. Sector filter keeps the hospital reference in the same buckets.
        page.select_option("#id_setor", "sector:640")
        with page.expect_navigation():
            page.click("#sector-filter-submit")
        assert "setor=sector%3A640" in page.url or "setor=sector:640" in page.url
        selected = page.locator("[data-testid='selected-scope']").inner_text()
        assert "640" in selected
        assert "6,0" in selected
        filtered = _chart_snapshot(page)
        assert filtered["selected"] == [None, 6.0, None, None, None]
        assert filtered["hospital"] == [None, 8.0, 4.0, None, None]
        table_text = page.locator("[data-testid='trend-table']").inner_text()
        assert "Mediana hospitalar" in table_text
        assert "8,0 h" in table_text

        # 4. Dedicated unknown-sector scope.
        page.select_option("#id_setor", UNKNOWN_SECTOR_KEY)
        with page.expect_navigation():
            page.click("#sector-filter-submit")
        unknown = page.locator("[data-testid='selected-scope']").inner_text()
        assert "Setor não identificado" in unknown
        assert _chart_snapshot(page)["selected"] == [None, None, 4.0, None, None]

        # 5. Clearing the sector keeps the selected period.
        with page.expect_navigation():
            page.click("[data-testid='clear-sector']")
        assert "periodo=previous_month" in page.url
        assert "setor=" not in page.url
        assert page.locator("[data-testid='selected-scope']").count() == 0

        # 6. Custom period with weekly buckets intersected by the window.
        page.select_option("#id_periodo", "custom")
        page.fill("#id_data_inicio", "2025-11-05")
        page.fill("#id_data_fim", "2025-11-11")
        with page.expect_navigation():
            page.click("#period-filter-submit")
        assert "periodo=custom" in page.url
        custom_effective = page.locator("[data-testid='period-effective']").inner_text()
        assert "05/11/2025" in custom_effective
        assert "11/11/2025" in custom_effective
        custom_chart = _chart_snapshot(page)
        assert custom_chart["labels"] == [
            "05/11/2025 a 09/11/2025",
            "10/11/2025 a 11/11/2025",
        ]
        assert custom_chart["selected"] == [10.0, None]
        assert [row["median"] for row in _trend_rows(page)] == [
            _format_hours(10.0),
            _format_hours(None),
        ]

        # 7. Monthly grouping over the same custom window.
        page.select_option("#id_agrupamento", "monthly")
        with page.expect_navigation():
            page.click("#period-filter-submit")
        assert "agrupamento=monthly" in page.url
        monthly_chart = _chart_snapshot(page)
        assert monthly_chart["labels"] == ["11/2025"]
        assert monthly_chart["selected"] == [10.0]

        # 8. Empty cohort stays explicit and the axis keeps its buckets.
        page.select_option("#id_periodo", "custom")
        page.fill("#id_data_inicio", "2025-09-01")
        page.fill("#id_data_fim", "2025-09-07")
        with page.expect_navigation():
            page.click("#period-filter-submit")
        assert "Nenhuma alta capturada no período." in page.content()
        empty_chart = _chart_snapshot(page)
        assert empty_chart["selected"] == [None]
        assert _trend_rows(page)[0]["median"] == _format_hours(None)

        # 9. Invalid custom request is actionable and reads nothing.
        page.goto(
            f"{live_server.url}/painel/altas/permanencia/?periodo=custom",
            wait_until="domcontentloaded",
        )
        assert page.locator("[data-testid='period-error']").count() == 1
        assert "Data inicial" in page.locator("[data-testid='period-error']").inner_text()

        # 10. Return to the existing discharge page.
        with page.expect_navigation():
            page.click("text=Voltar para Altas por Dia")
        assert page.url.split("?")[0].endswith("/painel/altas/")
        assert page.locator("[data-testid='discharge-summary']").count() == 1

        assert errors == []
        assert aborted == []
        assert CHART_JS_ROUTE in served

    def test_hospital_tooltip_never_reuses_the_selected_scope_counts(
        self, live_server, routed_browser_page, monkeypatch
    ) -> None:
        monkeypatch.setattr(timezone, "now", lambda: S3_NOW)
        new_page, _served, aborted = routed_browser_page
        _make_user(username="pmds_s3_tooltip")
        _seed_period_scene()
        page = new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        _login(page, live_server.url, "pmds_s3_tooltip")
        page.goto(
            f"{live_server.url}/painel/altas/permanencia/?periodo=previous_month"
            "&agrupamento=weekly&setor=sector%3A640",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("[data-testid='trend-table']", timeout=15000)

        # 03/11–09/11 has one selected exit (6 h) and two hospital exits
        # (6 h + 10 h): the two scopes carry different counts by construction.
        row = page.locator("[data-testid='trend-row']").nth(1)
        assert row.get_attribute("data-captured") == "1"
        assert row.get_attribute("data-valid") == "1"

        lines = _tooltip_lines(page, 1)
        selected_line = next(line for line in lines if line.startswith("Mediana do escopo"))
        hospital_line = next(line for line in lines if line.startswith("Mediana hospitalar"))

        assert selected_line == "Mediana do escopo (h): 6.0 h — N=1, V=1"
        # The hospital median is independent (8.0 h over N=2, V=2); its tooltip
        # must never present the selected scope's counts as if they were its own.
        assert hospital_line == "Mediana hospitalar (h): 8.0 h"
        assert errors == []
        assert aborted == []

    def test_mobile_keeps_the_accessible_table_values(
        self, live_server, routed_browser_page, monkeypatch
    ) -> None:
        monkeypatch.setattr(timezone, "now", lambda: S3_NOW)
        new_page, _served, aborted = routed_browser_page
        _make_user(username="pmds_s3_mobile")
        _seed_period_scene()
        page = new_page(viewport={"width": 390, "height": 844})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        _login(page, live_server.url, "pmds_s3_mobile")
        page.goto(
            f"{live_server.url}/painel/altas/permanencia/",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("[data-testid='trend-table']", timeout=15000)

        table = page.locator("[data-testid='trend-table']")
        assert table.is_visible()
        assert "8,0 h" in table.inner_text()
        assert "4,0 h" in table.inner_text()
        assert page.locator("#trend-chart").is_visible()
        assert _chart_snapshot(page)["selected"] == [None, 8.0, 4.0, None, None]
        assert errors == []
        assert aborted == []
