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
# used by the existing browser harness; this page loads no chart library.
ALL_ROUTES: tuple[tuple[str, str, str], ...] = (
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
