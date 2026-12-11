"""PEND-S1: D9 browser harness and contextual pending-items journey.

Harness: pytest-django ``live_server`` + PostgreSQL test database + real
login through the site form. Every CDN URL from the shell is intercepted
by ``page.route`` and fulfilled with the pinned local fixtures in
``tests/fixtures/browser_assets/`` (correct MIME, versions preserved);
any other external request is aborted, so there is no silent fallback
to the network or simulated JS.

When a fixture is absent the suite fails closed with infrastructure
instructions (run ``fetch_pinned_assets.py`` with network access). A
browser/asset/login failure is an infrastructure block, never product
evidence and never a skip.

All fixtures are synthetic; no production source is ever contacted.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from django.apps import apps as django_apps
from django.contrib.auth.models import Group, User
from django.utils import timezone
from openpyxl.utils import get_column_letter
from playwright.sync_api import (
    Browser,
    Locator,
    Page,
    ViewportSize,
    sync_playwright,
)

from apps.census.models import (
    BedStatus,
    CensusSnapshot,
    PatientMovement,
    Specialty,
)
from apps.patients.models import Admission, Patient
from apps.pending_items.catalog import load_pending_item_catalog
from apps.pending_items.models import (
    CATEGORY_SLUG_OUTRAS_PENDENCIAS,
    GROUP_NAME,
    OUTRO_NAME,
    OUTRO_SLUG,
    PROFILE_SIGNATURE,
    PROFILE_SIMPLE,
    PROFILE_TREATMENT,
    STATUS_ACTIVE,
    STATUS_CLOSED_UNRESOLVED,
    STATUS_RESOLVED,
    PendingItem,
    PendingItemCategory,
    PendingItemRevision,
    PendingItemType,
)
from apps.pending_items.queries import AGGREGATE_PER_PAGE

TZ = ZoneInfo("America/Bahia")
ASSETS_DIR = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "browser_assets"
)

# Shell CDN URL -> (fixture filename, MIME type). URLs are verbatim from
# templates/base.html; the theme CSS is served from the pinned local copy.
PINNED_ROUTES: tuple[tuple[str, str, str], ...] = (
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
)

# Icon font binaries referenced (with a cache-busting query) by the pinned
# icons CSS. Trailing ``*`` absorbs the query string. The woff route is
# registered first: ``bootstrap-icons.woff*`` also matches ``.woff2`` URLs,
# and later routes take precedence, so woff2 must win for its own URLs.
# Fonts load lazily, so they stay out of the harness-minimum assertion;
# the journey forces and proves the woff2 load instead.
FONT_ROUTES: tuple[tuple[str, str, str], ...] = (
    (
        "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff*",
        "bootstrap-icons.woff",
        "font/woff",
    ),
    (
        "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff2*",
        "bootstrap-icons.woff2",
        "font/woff2",
    ),
)

ALL_ROUTES: tuple[tuple[str, str, str], ...] = PINNED_ROUTES + FONT_ROUTES


class BrowserInfrastructureBlocked(RuntimeError):
    """Pinned browser fixtures are unavailable in this environment."""


def _load_fixtures() -> dict[str, tuple[bytes, str]]:
    """Read every pinned fixture or fail closed with instructions."""
    missing = [
        filename
        for _, filename, _ in ALL_ROUTES
        if not (ASSETS_DIR / filename).is_file()
    ]
    if missing:
        raise BrowserInfrastructureBlocked(
            "Browser fixtures ausentes: "
            + ", ".join(missing)
            + ". Rode com acesso a rede: "
            "python tests/fixtures/browser_assets/fetch_pinned_assets.py"
        )
    payloads: dict[str, tuple[bytes, str]] = {}
    for _, filename, mime in ALL_ROUTES:
        payloads[filename] = ((ASSETS_DIR / filename).read_bytes(), mime)
    return payloads


@pytest.fixture(autouse=True)
def _allow_sync_django_under_playwright_loop(monkeypatch):
    """Scope DJANGO_ALLOW_ASYNC_UNSAFE to this module's tests.

    ``sync_playwright`` runs an asyncio loop on the test thread for the
    whole journey, so Django's async-unsafe detector would reject the
    sequential, single-threaded ORM setup calls these tests make from
    the body. This is the Django-documented test escape, restricted to
    this module; the detector stays enabled everywhere else.
    """
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "1")


@pytest.fixture
def routed_browser_page():
    """Yield a (page, served) factory bound to one Chromium instance.

    The ``with sync_playwright()`` block keeps the driver loop confined
    to this fixture: it starts at setup and stops at teardown, so no
    running loop leaks into other tests in the same session.
    """
    payloads = _load_fixtures()
    served: list[str] = []
    with sync_playwright() as p:
        browser: Browser = p.chromium.launch()
        try:

            def _new_page(
                viewport: ViewportSize | None = None,
                accept_downloads: bool = False,
            ) -> Page:
                if viewport is None:
                    viewport = {"width": 1280, "height": 800}
                page = browser.new_page(
                    viewport=viewport, accept_downloads=accept_downloads
                )
                # Abort-all first: later specific routes take precedence,
                # so anything not pinned fails loudly instead of hitting
                # the network. Plain http stays allowed for live_server.
                page.route("https://**", lambda route: route.abort())
                for url, filename, mime in ALL_ROUTES:
                    body, _ = payloads[filename]

                    def _fulfill(route, *rest, _body=body, _mime=mime, _url=url):
                        # ``*rest`` absorbs the optional second handler
                        # argument (``route.request``): a second positional
                        # parameter would otherwise bind the Request object
                        # to ``_body`` and break fulfillment serialization.
                        served.append(_url)
                        route.fulfill(
                            status=200, body=_body, content_type=_mime
                        )

                    page.route(url, _fulfill)
                return page

            yield _new_page, served
        finally:
            browser.close()


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ)


def _ensure_bootstrap() -> None:
    """Recreate the migration-bootstrapped rows these journeys need.

    ``django_db(transaction=True)`` flushes the database between tests,
    which also removes rows created by data migrations (the
    ``Desospitalização`` group, the catalog categories and the ``Outro``
    type). The HTTP suite keeps proving the migration bootstrap with
    plain ``.get``; here the journeys only need the rows to exist, so
    recreate the fallback category and ``Outro`` with its full contract.
    """
    Group.objects.get_or_create(name=GROUP_NAME)
    category, _created = PendingItemCategory.objects.get_or_create(
        slug=CATEGORY_SLUG_OUTRAS_PENDENCIAS,
        defaults={"name": "Outras pendências"},
    )
    PendingItemType.objects.get_or_create(
        slug=OUTRO_SLUG,
        defaults={
            "name": OUTRO_NAME,
            "category": category,
            "profile": PROFILE_SIMPLE,
            "has_rnm_complements": False,
            "requires_description": True,
        },
    )


def _load_catalog() -> None:
    """Restore the whole canonical catalog after a transactional flush.

    Post-S1 journeys that need more than the fallback entry use the
    reapplication context of the catalog load, never a simulated legacy
    adoption.
    """
    _ensure_bootstrap()
    load_pending_item_catalog(django_apps, initial=False)


def _make_writer(username: str = "browser_writer") -> User:
    _ensure_bootstrap()
    user = User.objects.create_user(username=username, password="pw123456")
    Group.objects.get(name=GROUP_NAME).user_set.add(user)
    return user


def _make_reader(username: str = "browser_reader") -> User:
    return User.objects.create_user(username=username, password="pw123456")


def _make_eligible_admission(key: str = "P_BROWSER_1") -> Admission:
    patient = Patient.objects.create(
        patient_source_key=key,
        source_system="tasy",
        name=f"PACIENTE SINTETICO {key}",
    )
    admission = Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=f"ADM_{key}",
        admission_date=_dt("2026-06-01T08:00:00"),
    )
    CensusSnapshot.objects.create(
        captured_at=_dt("2026-06-10T08:00:00"),
        setor="CLINICA MEDICA",
        leito="L01",
        prontuario=key,
        nome="PACIENTE SINTETICO",
        bed_status=BedStatus.OCCUPIED,
    )
    return admission


def _login(page: Page, base_url: str, username: str) -> None:
    page.goto(f"{base_url}/login/", wait_until="domcontentloaded")
    page.fill("#id_username", username)
    page.fill("#id_password", "pw123456")
    page.click("button[type=submit]")
    page.wait_for_url("**/painel/**", timeout=15000)


def _make_admin(username: str = "browser_catalog_admin") -> User:
    return User.objects.create_superuser(
        username=username, password="pw123456", email=""
    )


def _login_admin(page: Page, base_url: str, username: str) -> None:
    page.goto(f"{base_url}/admin/login/", wait_until="domcontentloaded")
    page.fill("#id_username", username)
    page.fill("#id_password", "pw123456")
    page.click("input[type=submit]")
    page.wait_for_url("**/admin/**", timeout=15000)


def _make_agg_movement(
    patient: Patient, sector: str, movement_date: str, sequence: int = 0
) -> PatientMovement:
    day = datetime.strptime(movement_date, "%Y-%m-%d").date()
    return PatientMovement.objects.create(
        patient=patient,
        admission=None,
        movement_date=day,
        sector=sector,
        sequence=sequence,
        first_seen_at=_dt("2026-06-01T08:00:00"),
        last_seen_at=_dt("2026-06-01T08:00:00"),
    )


def _make_agg_item(
    admission: Admission,
    description: str,
    *,
    age_days: int,
    status: str = STATUS_ACTIVE,
    finalized_days_ago: int | None = None,
) -> PendingItem:
    outro = PendingItemType.objects.get(slug=OUTRO_SLUG)
    finalized_at = None
    version = 1
    if status != STATUS_ACTIVE:
        assert finalized_days_ago is not None
        finalized_at = timezone.now() - timedelta(days=finalized_days_ago)
        version = 2
    item = PendingItem.objects.create(
        admission=admission,
        item_type=outro,
        description=description,
        status=status,
        version=version,
        finalized_at=finalized_at,
    )
    PendingItem.objects.filter(pk=item.pk).update(
        created_at=timezone.now() - timedelta(days=age_days)
    )
    item.refresh_from_db()
    PendingItemRevision.objects.create(
        item=item,
        version=1,
        action="created",
        item_type=outro,
        type_name=outro.name,
        description=description,
        status=STATUS_ACTIVE,
    )
    if version == 2:
        assert finalized_at is not None
        PendingItemRevision.objects.create(
            item=item,
            version=2,
            action="finalized",
            item_type=outro,
            type_name=outro.name,
            description=description,
            status=status,
        )
    return item


def _make_aggregate_scene() -> dict[str, Admission | PendingItem]:
    """Two-patient scene: PS pathway, ages 2/8/5 plus one resolved."""
    _ensure_bootstrap()
    Specialty.objects.get_or_create(
        code="CIV", defaults={"name": "CIRURGIA VASCULAR"}
    )
    patient_a = Patient.objects.create(
        patient_source_key="P_AGG_A",
        source_system="tasy",
        name="PACIENTE SINTETICO P_AGG_A",
    )
    admission_a = Admission.objects.create(
        patient=patient_a,
        source_system="tasy",
        source_admission_key="ADM_P_AGG_A",
        admission_date=_dt("2026-06-01T08:00:00"),
    )
    CensusSnapshot.objects.create(
        captured_at=_dt("2026-06-10T08:00:00"),
        setor="CLINICA MEDICA",
        leito="L01",
        prontuario="P_AGG_A",
        nome="PACIENTE SINTETICO P_AGG_A",
        especialidade="CIV",
        bed_status=BedStatus.OCCUPIED,
    )
    _make_agg_movement(patient_a, "PRONTO SOCORRO", "2026-06-01")
    _make_agg_movement(patient_a, "UTI GERAL", "2026-06-03")
    _make_agg_movement(patient_a, "ENFERMARIA 1", "2026-06-05")
    patient_b = Patient.objects.create(
        patient_source_key="P_AGG_B",
        source_system="tasy",
        name="PACIENTE SINTETICO P_AGG_B",
    )
    admission_b = Admission.objects.create(
        patient=patient_b,
        source_system="tasy",
        source_admission_key="ADM_P_AGG_B",
        admission_date=_dt("2026-06-02T08:00:00"),
    )
    CensusSnapshot.objects.create(
        captured_at=_dt("2026-06-10T08:00:00"),
        setor="UTI GERAL",
        leito="U02",
        prontuario="P_AGG_B",
        nome="PACIENTE SINTETICO P_AGG_B",
        bed_status=BedStatus.OCCUPIED,
    )
    return {
        "admission_a": admission_a,
        "admission_b": admission_b,
        "a1": _make_agg_item(admission_a, "agg-a1-sintetica", age_days=2),
        "a2": _make_agg_item(admission_a, "agg-a2-sintetica", age_days=8),
        "a0": _make_agg_item(
            admission_a,
            "agg-a0-resolvida",
            age_days=10,
            status=STATUS_RESOLVED,
            finalized_days_ago=3,
        ),
        "b1": _make_agg_item(admission_b, "agg-b1-sintetica", age_days=5),
    }


@pytest.mark.django_db(transaction=True)
class TestBrowserHarnessMinimum:
    def test_live_server_assets_and_login_on_existing_page(
        self, live_server, routed_browser_page
    ) -> None:
        """Harness minimum: server + pinned assets + real login."""
        new_page, served = routed_browser_page
        _make_reader()
        page = new_page()
        _login(page, live_server.url, "browser_reader")
        assert "/login/" not in page.url
        for url, _, _ in PINNED_ROUTES:
            if url.startswith("**"):
                continue
            assert url in served


@pytest.mark.django_db(transaction=True)
class TestContextualJourney:
    def test_create_edit_history_finalize_and_reader(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, served = routed_browser_page
        _make_writer()
        _make_reader()
        admission = _make_eligible_admission()
        _ensure_bootstrap()
        outro = PendingItemType.objects.get(slug=OUTRO_SLUG)

        page = new_page()
        _login(page, live_server.url, "browser_writer")

        page.goto(
            f"{live_server.url}/patients/{admission.patient_id}/admissions/"
            f"?admission_id={admission.pk}",
            wait_until="domcontentloaded",
        )
        page.click(f'a[href="/admissions/{admission.pk}/pending-items/"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")

        page.select_option("#id_item_type", str(outro.pk))
        page.fill("#id_description", "pendencia contextual sintetica")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        assert "pendencia contextual sintetica" in page.content()

        page.click('[data-testid^="pending-edit-"]')
        page.fill("#id_description", "pendencia contextual editada")
        page.click('[data-testid="pending-save"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        assert "pendencia contextual editada" in page.content()

        page.click('[data-testid^="pending-history-"]')
        page.wait_for_url("**/history/**")
        history = page.content()
        assert "pendencia contextual sintetica" in history
        assert "pendencia contextual editada" in history
        page.go_back()

        page.click('[data-testid^="pending-finalize-"]')
        page.select_option("#id_target_status", "resolved")
        page.click('[data-testid="pending-finalize-confirm"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        assert "Resolvida" in page.content()

        # Fonts: force the icon-font load through interception and prove
        # the pinned woff2 was served (no network fallback exists).
        loaded = page.evaluate(
            'document.fonts.load(\'16px "bootstrap-icons"\')'
            ".then(faces => faces.length)"
        )
        assert loaded >= 1
        assert FONT_ROUTES[1][0] in served

        page.context.clear_cookies()
        _login(page, live_server.url, "browser_reader")
        page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )
        assert "pendencia contextual editada" in page.content()
        assert page.locator('[data-testid="pending-create"]').count() == 0

    def test_mobile_viewport_journey(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="browser_mobile_writer")
        admission = _make_eligible_admission("P_BROWSER_MOBILE")
        _ensure_bootstrap()
        outro = PendingItemType.objects.get(slug=OUTRO_SLUG)

        page = new_page(viewport={"width": 390, "height": 844})
        _login(page, live_server.url, "browser_mobile_writer")
        page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )
        page.select_option("#id_item_type", str(outro.pk))
        page.fill("#id_description", "pendencia movel sintetica")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        assert "pendencia movel sintetica" in page.content()
        overflow = page.evaluate(
            "document.scrollingElement.scrollWidth - window.innerWidth"
        )
        assert overflow <= 1


@pytest.mark.django_db(transaction=True)
class TestCatalogAdminJourney:
    """S1 verification: admin -> portal selection -> observed history."""

    def test_admin_maintains_catalog_and_portal_shows_context(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_writer()
        _make_admin()
        _load_catalog()
        admission = _make_eligible_admission("P_BROWSER_CATALOG")

        page = new_page()
        _login_admin(page, live_server.url, "browser_catalog_admin")

        page.goto(
            f"{live_server.url}/admin/pending_items/pendingitemcategory/add/",
            wait_until="domcontentloaded",
        )
        page.fill("#id_name", "Categoria Sintetica S1")
        page.fill("#id_slug", "categoria-sintetica-s1")
        page.click("input[type=submit]")
        page.wait_for_url("**/admin/pending_items/pendingitemcategory/")
        assert "Categoria Sintetica S1" in page.content()

        page.goto(
            f"{live_server.url}/admin/pending_items/pendingitemtype/add/",
            wait_until="domcontentloaded",
        )
        page.select_option("#id_category", label="Categoria Sintetica S1")
        page.fill("#id_name", "Tipo Alfa Sintetico")
        page.fill("#id_slug", "tipo-alfa-sintetico")
        page.select_option("#id_profile", "registro-simples")
        page.click("input[type=submit]")
        page.wait_for_url("**/admin/pending_items/pendingitemtype/")
        item_type = PendingItemType.objects.get(slug="tipo-alfa-sintetico")
        assert item_type.category.slug == "categoria-sintetica-s1"
        assert item_type.profile == "registro-simples"

        page.context.clear_cookies()
        _login(page, live_server.url, "browser_writer")
        page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )
        selector = page.locator("#id_item_type")
        labels = selector.locator("option").all_inner_texts()
        assert "Categoria Sintetica S1 > Tipo Alfa Sintetico" in labels
        assert "Exames de imagem > RNM" in labels
        assert "CHD (Centro de Hemorragia Digestiva) > RNM" in labels
        rnm_values = [
            option.get_attribute("value")
            for option in selector.locator("option").all()
            if option.inner_text()
            in {
                "Exames de imagem > RNM",
                "CHD (Centro de Hemorragia Digestiva) > RNM",
            }
        ]
        assert len(set(rnm_values)) == 2

        page.select_option("#id_item_type", str(item_type.pk))
        page.fill("#id_description", "pendencia sintetica do catalogo")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        assert "Tipo Alfa Sintetico" in page.content()

        page.context.clear_cookies()
        _login_admin(page, live_server.url, "browser_catalog_admin")
        page.goto(
            f"{live_server.url}/admin/pending_items/pendingitemtype/"
            f"{item_type.pk}/change/",
            wait_until="domcontentloaded",
        )
        page.fill("#id_name", "Tipo Beta Sintetico")
        page.click("input[type=submit]")
        page.wait_for_url("**/admin/pending_items/pendingitemtype/")
        assert PendingItemType.objects.get(
            pk=item_type.pk
        ).name == "Tipo Beta Sintetico"

        page.context.clear_cookies()
        _login(page, live_server.url, "browser_writer")
        page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )
        listing = page.content()
        assert "Tipo Beta Sintetico" in listing
        assert "Tipo Alfa Sintetico" not in listing

        page.click('[data-testid^="pending-history-"]')
        page.wait_for_url("**/history/**")
        history = page.content()
        assert "Tipo Beta Sintetico" in history
        assert "Tipo Alfa Sintetico" in history
        assert "Categoria Sintetica S1" in history


@pytest.mark.django_db(transaction=True)
class TestAggregateJourney:
    """PEND-S3 desktop: menu, views, filters, history, modal, reader."""

    def test_panel_views_filters_history_modal_and_reader(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, served = routed_browser_page
        _make_writer()
        _make_reader()
        scene = _make_aggregate_scene()
        admission_a = scene["admission_a"]
        admission_b = scene["admission_b"]
        assert isinstance(admission_a, Admission)
        assert isinstance(admission_b, Admission)
        a1 = scene["a1"]
        b1 = scene["b1"]
        assert isinstance(a1, PendingItem)
        assert isinstance(b1, PendingItem)

        page = new_page()
        _login(page, live_server.url, "browser_writer")
        menu = page.locator('[data-testid="nav-pendencias"]')
        assert menu.count() == 1
        with page.expect_navigation():
            menu.click()
        assert "/pendencias/" in page.url
        content = page.content()
        assert "5,0 dias" in content
        assert "8,0 dias" in content
        assert "P_AGG_A" in content
        assert "P_AGG_B" in content
        assert "PRONTO SOCORRO" in content
        assert "CIRURGIA VASCULAR" in content
        assert "Primeira unidade não identificada" in content

        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        assert "view=items" in page.url
        assert "agg-a1-sintetica" in page.content()
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        assert "agg-b1-sintetica" in page.content()

        page.select_option("#f_status", "resolved")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        filtered = page.content()
        assert "agg-a0-resolvida" in filtered
        assert "agg-a1-sintetica" not in filtered
        assert "5,0 dias" in filtered
        assert "8,0 dias" in filtered
        page.select_option("#f_status", "active")
        page.fill("#f_min_dias", "6")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        aged = page.content()
        assert "agg-a2-sintetica" in aged
        assert "agg-a1-sintetica" not in aged
        assert "agg-b1-sintetica" not in aged
        with page.expect_navigation():
            page.click('[data-testid="nav-pendencias"]')

        page.click(f'[data-testid="pending-history-{a1.pk}"]')
        page.wait_for_selector(
            f"#history-body-{a1.pk} >> text=agg-a1-sintetica", timeout=15000
        )
        assert "P_AGG_A" in page.content()

        page.click(f'[data-testid="pending-edit-{a1.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_description",
            state="visible",
            timeout=15000,
        )
        page.fill("#pending-modal-body #id_description", "agg-a1-editada")
        with page.expect_navigation():
            page.click('[data-testid="pending-save"]')
        edited = page.content()
        assert "agg-a1-editada" in edited
        assert "atualizada com sucesso" in edited
        page.click(f'[data-testid="pending-history-{a1.pk}"]')
        page.wait_for_selector(
            f"#history-body-{a1.pk} >> text=agg-a1-editada", timeout=15000
        )
        assert "agg-a1-sintetica" in page.content()

        page.click(f'[data-testid="pending-finalize-{b1.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_target_status",
            state="visible",
            timeout=15000,
        )
        page.select_option(
            "#pending-modal-body #id_target_status",
            STATUS_CLOSED_UNRESOLVED,
        )
        with page.expect_navigation():
            page.click('[data-testid="pending-finalize-confirm"]')
        finalized = page.content()
        assert "agg-b1-sintetica" not in finalized
        assert (
            page.locator(
                f'[data-testid="patient-group-{admission_b.pk}"]'
            ).count()
            == 0
        )
        assert (
            page.locator(
                f'[data-testid="patient-group-{admission_a.pk}"]'
            ).count()
            == 1
        )
        assert (
            page.locator('[data-testid="indicators-patients"]').inner_text()
            == "1"
        )

        for url, _, _ in PINNED_ROUTES:
            if url.startswith("**"):
                continue
            assert url in served

        page.context.clear_cookies()
        _login(page, live_server.url, "browser_reader")
        page.goto(
            f"{live_server.url}/pendencias/",
            wait_until="domcontentloaded",
        )
        assert "agg-a1-editada" in page.content()
        assert page.locator('[data-testid^="pending-edit-"]').count() == 0
        assert (
            page.locator('[data-testid^="pending-finalize-"]').count() == 0
        )
        page.click(f'[data-testid="pending-history-{a1.pk}"]')
        page.wait_for_selector(
            f"#history-body-{a1.pk} >> text=agg-a1-editada", timeout=15000
        )


EXPECTED_EXPORT_HEADERS = [
    "Registro",
    "Nome",
    "Tempo de internação (dias)",
    "Unidade atual",
    "Leito",
    "Primeira unidade de internação",
    "Especialidade",
    "Categoria",
    "Tipo",
    "Descrição/observação",
    "Agendada?",
    "Data agendada",
    "Contraste",
    "Sedação",
    "Início do tratamento",
    "Previsão de término",
    "Assinatura do sumário em",
    "Status",
    "Criado em",
    "Criado por",
    "Atualizado em",
    "Atualizado por",
]

EXPORT_COLUMN = {
    header: index for index, header in enumerate(EXPECTED_EXPORT_HEADERS)
}

EXPORT_TEXT_HEADERS = (
    "Registro",
    "Nome",
    "Unidade atual",
    "Leito",
    "Primeira unidade de internação",
    "Especialidade",
    "Categoria",
    "Tipo",
    "Descrição/observação",
    "Agendada?",
    "Contraste",
    "Sedação",
    "Status",
    "Criado por",
    "Atualizado por",
)

EXPORT_DETAIL_HEADERS = (
    "Agendada?",
    "Data agendada",
    "Contraste",
    "Sedação",
    "Início do tratamento",
    "Previsão de término",
    "Assinatura do sumário em",
)

S4_EXPORT_RNM_DATE = date(2026, 11, 10)
S4_EXPORT_RNM_EDITED = date(2026, 11, 15)
S4_EXPORT_TOMOGRAPHY_DATE = date(2026, 1, 1)
S4_EXPORT_TREATMENT_START = date(2026, 11, 1)
S4_EXPORT_TREATMENT_END = date(2026, 11, 10)
S4_EXPORT_SIGNATURE_AT = datetime(2026, 11, 12, 9, 30, tzinfo=TZ)
S4_EXPORT_FORMULA_TEXT = "=1+1-sintetico"
S4_EXPORT_FILLERS = AGGREGATE_PER_PAGE + 1


def _make_export_admission(
    key: str, *, setor: str, leito: str, with_movement: bool = False,
    tempo_internacao: int | None = None,
) -> Admission:
    patient = Patient.objects.create(
        patient_source_key=key,
        source_system="tasy",
        name=f"PACIENTE SINTETICO {key}",
    )
    admission = Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=f"ADM_{key}",
        admission_date=_dt("2026-06-01T08:00:00"),
    )
    CensusSnapshot.objects.create(
        captured_at=_dt("2026-06-10T08:00:00"),
        setor=setor,
        leito=leito,
        prontuario=key,
        nome=f"PACIENTE SINTETICO {key}",
        bed_status=BedStatus.OCCUPIED,
        tempo_internacao=tempo_internacao,
    )
    if with_movement:
        _make_agg_movement(patient, "PRONTO SOCORRO", "2026-06-01")
    return admission


def _make_export_fillers(admission: Admission) -> None:
    """Push the active selection past one page with synthetic fillers."""
    outro = PendingItemType.objects.get(slug=OUTRO_SLUG)
    for index in range(S4_EXPORT_FILLERS):
        PendingItem.objects.create(
            admission=admission,
            item_type=outro,
            description=f"exp-dl-preenchimento-{index:02d}",
            status=STATUS_ACTIVE,
            version=1,
        )


def _open_export(path: Path):
    sheet = openpyxl.load_workbook(path).active
    assert sheet is not None
    return sheet


def _export_rows(sheet) -> list[list]:
    return [
        [cell.value for cell in row] for row in sheet.iter_rows(min_row=2)
    ]


def _export_cell(sheet, row: int, header: str):
    return sheet.cell(row=row, column=EXPORT_COLUMN[header] + 1)


def _export_row_for(sheet, description: str) -> int:
    """Locate a row by its unique synthetic public description marker."""
    for row in range(2, sheet.max_row + 1):
        if _export_cell(sheet, row, "Descrição/observação").value == description:
            return row
    raise AssertionError(f"item {description!r} missing from the downloaded XLSX")


def _export_descriptions(sheet) -> list[str]:
    return [
        row[EXPORT_COLUMN["Descrição/observação"]] for row in _export_rows(sheet)
    ]


def _export_markers(sheet) -> list[tuple[str, str, str, str]]:
    """Exact public identity tuples (registro, nome, tipo, descricao)."""
    return [
        (
            row[EXPORT_COLUMN["Registro"]],
            row[EXPORT_COLUMN["Nome"]],
            row[EXPORT_COLUMN["Tipo"]],
            row[EXPORT_COLUMN["Descrição/observação"]],
        )
        for row in _export_rows(sheet)
    ]


def _assert_export_sheet_usability(sheet) -> None:
    last_column = get_column_letter(len(EXPECTED_EXPORT_HEADERS))
    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref == f"A1:{last_column}{sheet.max_row}"


def _assert_literal_cell(path: Path, value: str) -> None:
    sheet = openpyxl.load_workbook(path).active
    assert sheet is not None
    found = [
        cell
        for row in sheet.iter_rows(min_row=2)
        for cell in row
        if cell.value == value
    ]
    assert found
    for cell in found:
        assert cell.data_type in ("s", "inlineStr")


@pytest.mark.django_db(transaction=True)
class TestExportJourney:
    """STRUCT-PEND-S4/LOS-PEND-S2: real download of the 22-column workbook.

    Creates an RNM and a treatment item (plus the signature and simple
    profiles) in the same episode through the live_server forms, edits a
    scheduled date, finalizes another pending item, then downloads in
    both views with categoria/status filters and verifies the saved file
    with openpyxl: public markers, values, native date/length cells, literal strings,
    first unit, the complete (multi-page) selection, the empty selection
    and the sheet usability (autofilter + frozen header).
    """

    def _create_profiles(self, page: Page, admission: Admission) -> None:
        """Create RNM, treatment, signature, tomography and a simple item."""
        imagem_rnm = PendingItemType.objects.get(slug="imagem-rnm")
        tomografia = PendingItemType.objects.get(slug="imagem-tomografia")
        antibioticos = PendingItemType.objects.get(
            slug="infeccioso-antibioticos"
        )
        sumario = PendingItemType.objects.get(slug="sumario-assinatura")
        outro = PendingItemType.objects.get(slug=OUTRO_SLUG)

        page.select_option("#id_item_type", str(imagem_rnm.pk))
        page.select_option("#id_is_scheduled", "sim")
        page.fill("#id_scheduled_date", S4_EXPORT_RNM_DATE.isoformat())
        page.select_option("#id_contrast", "sim")
        page.fill("#id_description", "exp-dl-rnm")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")

        page.select_option("#id_item_type", str(antibioticos.pk))
        page.fill(
            "#id_treatment_start_date", S4_EXPORT_TREATMENT_START.isoformat()
        )
        page.fill(
            "#id_treatment_end_date", S4_EXPORT_TREATMENT_END.isoformat()
        )
        page.fill("#id_description", "exp-dl-tratamento")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")

        page.select_option("#id_item_type", str(sumario.pk))
        page.fill("#id_signature_at", "2026-11-12T09:30")
        page.fill("#id_description", "exp-dl-assinatura")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")

        page.select_option("#id_item_type", str(tomografia.pk))
        page.select_option("#id_is_scheduled", "sim")
        page.fill(
            "#id_scheduled_date", S4_EXPORT_TOMOGRAPHY_DATE.isoformat()
        )
        page.fill("#id_description", "exp-dl-tomografia")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")

        page.select_option("#id_item_type", str(outro.pk))
        page.fill("#id_description", S4_EXPORT_FORMULA_TEXT)
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")

    def test_reader_downloads_both_views_with_category_and_status(
        self, live_server, routed_browser_page, tmp_path
    ) -> None:
        new_page, _served = routed_browser_page
        _load_catalog()
        _make_writer(username="export_dl_writer")
        _make_reader(username="export_dl_reader")
        other = _make_export_admission(
            "P_EXP_DL_FILL", setor="ENFERMARIA 1", leito="E02"
        )
        _make_export_fillers(other)
        admission = _make_export_admission(
            "0004321",
            setor="UTI GERAL",
            leito="U01",
            with_movement=True,
            tempo_internacao=12,
        )
        imagem_category = PendingItemType.objects.get(
            slug="imagem-rnm"
        ).category_id
        regula_category = PendingItemType.objects.get(
            slug="regulacao-ortopedia"
        ).category_id

        writer_page = new_page()
        _login(writer_page, live_server.url, "export_dl_writer")
        writer_page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )
        self._create_profiles(writer_page, admission)

        rnm = PendingItem.objects.get(
            admission=admission, item_type__slug="imagem-rnm"
        )
        tomografia = PendingItem.objects.get(
            admission=admission, item_type__slug="imagem-tomografia"
        )
        antibioticos = PendingItem.objects.get(
            admission=admission, item_type__slug="infeccioso-antibioticos"
        )
        sumario = PendingItem.objects.get(
            admission=admission, item_type__slug="sumario-assinatura"
        )
        formula_item = PendingItem.objects.get(
            admission=admission, description=S4_EXPORT_FORMULA_TEXT
        )
        assert sumario.signature_at == S4_EXPORT_SIGNATURE_AT
        assert antibioticos.treatment_end_date == S4_EXPORT_TREATMENT_END

        # Edit one scheduled date through the contextual edit page.
        writer_page.click(f'[data-testid="pending-edit-{rnm.pk}"]')
        writer_page.wait_for_url("**/edit/**")
        writer_page.fill(
            "#id_scheduled_date", S4_EXPORT_RNM_EDITED.isoformat()
        )
        writer_page.click('[data-testid="pending-save"]')
        writer_page.wait_for_url(
            f"**/admissions/{admission.pk}/pending-items/**"
        )
        rnm.refresh_from_db()
        assert rnm.scheduled_date == S4_EXPORT_RNM_EDITED

        # Finalize another pending item (the tomography).
        writer_page.click(
            f'[data-testid="pending-finalize-{tomografia.pk}"]'
        )
        writer_page.select_option("#id_target_status", "resolved")
        writer_page.click('[data-testid="pending-finalize-confirm"]')
        writer_page.wait_for_url(
            f"**/admissions/{admission.pk}/pending-items/**"
        )
        tomografia.refresh_from_db()
        assert tomografia.status == STATUS_RESOLVED

        # Reader downloads in both views; the panel paginates but the
        # workbook must contain the complete selection.
        page = new_page(accept_downloads=True)
        _login(page, live_server.url, "export_dl_reader")
        page.goto(
            f"{live_server.url}/pendencias/", wait_until="domcontentloaded"
        )
        with page.expect_download() as full_info:
            page.click('[data-testid="aggregate-export"]')
        full = full_info.value
        assert full.suggested_filename.startswith("pendencias-")
        assert full.suggested_filename.endswith(".xlsx")
        full_path = tmp_path / "full.xlsx"
        full.save_as(str(full_path))
        full_sheet = _open_export(full_path)
        assert [cell.value for cell in full_sheet[1]] == (
            EXPECTED_EXPORT_HEADERS
        )
        _assert_export_sheet_usability(full_sheet)
        active_descriptions = set(
            PendingItem.objects.filter(
                admission__in=[admission.pk, other.pk],
                status=STATUS_ACTIVE,
            ).values_list("description", flat=True)
        )
        exported_descriptions = _export_descriptions(full_sheet)
        assert set(exported_descriptions) == active_descriptions
        assert len(exported_descriptions) == len(set(exported_descriptions))
        assert len(active_descriptions) > AGGREGATE_PER_PAGE
        _assert_literal_cell(full_path, S4_EXPORT_FORMULA_TEXT)

        # The by-item view paginates, so page 1 cannot show every row the
        # download above already contains.
        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        assert page.locator('[data-testid="pagination"]').count() == 1
        assert "exp-dl-rnm" not in page.content()
        with page.expect_download() as items_full_info:
            page.click('[data-testid="aggregate-export"]')
        items_full_path = tmp_path / "itens-completo.xlsx"
        items_full_info.value.save_as(str(items_full_path))
        items_full_sheet = _open_export(items_full_path)
        assert _export_rows(items_full_sheet) == _export_rows(full_sheet)

        # RNM row: edited native date, unknown sedation, first unit, stay.
        rnm_row = _export_row_for(full_sheet, rnm.description)
        stay_cell = _export_cell(full_sheet, rnm_row, "Tempo de internação (dias)")
        assert stay_cell.value == 12
        assert stay_cell.data_type == "n"
        assert [c.value for c in full_sheet[1]] == EXPECTED_EXPORT_HEADERS
        assert "ID da pendência" not in EXPECTED_EXPORT_HEADERS
        assert "ID da internação" not in EXPECTED_EXPORT_HEADERS
        assert _export_cell(full_sheet, rnm_row, "Registro").value == "0004321"
        assert _export_cell(full_sheet, rnm_row, "Registro").data_type in (
            "s",
            "inlineStr",
        )
        assert _export_cell(full_sheet, rnm_row, "Categoria").value == (
            "Exames de imagem"
        )
        assert _export_cell(full_sheet, rnm_row, "Tipo").value == "RNM"
        scheduled = _export_cell(full_sheet, rnm_row, "Data agendada")
        assert scheduled.is_date is True
        assert scheduled.number_format == "dd/mm/yyyy"
        assert scheduled.value == datetime(2026, 11, 15, 0, 0)
        assert _export_cell(full_sheet, rnm_row, "Agendada?").value == "Sim"
        assert _export_cell(full_sheet, rnm_row, "Contraste").value == "Sim"
        assert _export_cell(full_sheet, rnm_row, "Sedação").value == (
            "Não informado"
        )
        assert _export_cell(
            full_sheet, rnm_row, "Primeira unidade de internação"
        ).value == "PRONTO SOCORRO"

        # Treatment row: both civil dates native; scheduling fields empty.
        treatment_row = _export_row_for(full_sheet, antibioticos.description)
        assert _export_cell(
            full_sheet, treatment_row, "Início do tratamento"
        ).value == datetime(2026, 11, 1, 0, 0)
        assert _export_cell(
            full_sheet, treatment_row, "Previsão de término"
        ).value == datetime(2026, 11, 10, 0, 0)
        assert _export_cell(full_sheet, treatment_row, "Agendada?").value in (
            "",
            None,
        )

        # Signature row: institutional wall clock, tz-naive instant.
        signature_row = _export_row_for(full_sheet, sumario.description)
        signature = _export_cell(
            full_sheet, signature_row, "Assinatura do sumário em"
        )
        assert signature.is_date is True
        assert signature.number_format == "dd/mm/yyyy hh:mm"
        assert signature.value == datetime(2026, 11, 12, 9, 30)
        assert signature.value.tzinfo is None

        # Simple profile: every detail cell empty (never "Não").
        formula_row = _export_row_for(full_sheet, formula_item.description)
        for header in EXPORT_DETAIL_HEADERS:
            assert _export_cell(full_sheet, formula_row, header).value in (
                "",
                None,
            ), header
        assert _export_cell(
            full_sheet, formula_row, "Descrição/observação"
        ).value == S4_EXPORT_FORMULA_TEXT

        # Category + status filters in both views.
        page.select_option("#f_categoria", str(imagem_category))
        page.select_option("#f_status", "active")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        with page.expect_download() as category_info:
            page.click('[data-testid="aggregate-export"]')
        category_path = tmp_path / "categoria.xlsx"
        category_info.value.save_as(str(category_path))
        category_sheet = _open_export(category_path)
        assert _export_descriptions(category_sheet) == [rnm.description]

        page.select_option("#f_status", "all")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        with page.expect_download() as all_info:
            page.click('[data-testid="aggregate-export"]')
        all_path = tmp_path / "categoria-todas.xlsx"
        all_info.value.save_as(str(all_path))
        all_sheet = _open_export(all_path)
        assert sorted(_export_descriptions(all_sheet)) == sorted(
            [rnm.description, tomografia.description]
        )
        assert _export_cell(
            all_sheet,
            _export_row_for(all_sheet, tomografia.description),
            "Status",
        ).value == "Resolvida"

        # Same selection in the patient view downloads the same rows.
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        with page.expect_download() as patients_info:
            page.click('[data-testid="aggregate-export"]')
        patients_path = tmp_path / "categoria-todas-pacientes.xlsx"
        patients_info.value.save_as(str(patients_path))
        patients_sheet = _open_export(patients_path)
        assert _export_rows(patients_sheet) == _export_rows(all_sheet)
        _assert_export_sheet_usability(patients_sheet)

        # Empty selection: valid workbook with the header and no row.
        page.goto(
            f"{live_server.url}/pendencias/?categoria={regula_category}",
            wait_until="domcontentloaded",
        )
        with page.expect_download() as empty_info:
            page.click('[data-testid="aggregate-export"]')
        empty_path = tmp_path / "vazio.xlsx"
        empty_info.value.save_as(str(empty_path))
        empty_sheet = _open_export(empty_path)
        assert [cell.value for cell in empty_sheet[1]] == (
            EXPECTED_EXPORT_HEADERS
        )
        assert empty_sheet.max_row == 1
        _assert_export_sheet_usability(empty_sheet)



@pytest.mark.django_db(transaction=True)
class TestAggregateMobileJourney:
    """PEND-S3 mobile: sidebar menu, views, history, modal, no overflow."""

    def test_mobile_panel_parity(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_writer(username="browser_agg_mobile_writer")
        scene = _make_aggregate_scene()
        a1 = scene["a1"]
        assert isinstance(a1, PendingItem)

        page = new_page(viewport={"width": 390, "height": 844})
        _login(page, live_server.url, "browser_agg_mobile_writer")
        page.click("#sidebarToggle")
        page.locator('[data-testid="nav-pendencias"]').wait_for(
            state="visible", timeout=15000
        )
        with page.expect_navigation():
            page.locator('[data-testid="nav-pendencias"]').click()
        assert "agg-a1-sintetica" in page.content()
        assert "PRONTO SOCORRO" in page.content()

        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        assert "agg-b1-sintetica" in page.content()
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')

        page.click(f'[data-testid="pending-history-{a1.pk}"]')
        page.wait_for_selector(
            f"#history-body-{a1.pk} >> text=agg-a1-sintetica", timeout=15000
        )
        assert "P_AGG_A" in page.content()

        page.click(f'[data-testid="pending-edit-{a1.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_description",
            state="visible",
            timeout=15000,
        )
        page.click('#pending-modal-body button[data-bs-dismiss="modal"]')
        page.wait_for_selector(
            "#pending-modal-body #id_description", state="hidden", timeout=15000
        )

        overflow = page.evaluate(
            "document.scrollingElement.scrollWidth - window.innerWidth"
        )
        assert overflow <= 1


S2_SCHEDULED_DATE = date(2026, 11, 10)
S2_MODAL_DATE = date(2026, 11, 15)


def _option_hidden_flags(page: Page) -> list[list]:
    """Return ``[category_slug, hidden]`` for every catalog type option."""
    flags = page.evaluate(
        """() => Array.from(document.querySelectorAll('#id_item_type option'))
            .filter((option) => option.dataset.category)
            .map((option) => [option.dataset.category, option.hidden])"""
    )
    return flags


def _rnm_revision(rnm_type: PendingItemType, item: PendingItem, **details) -> None:
    PendingItemRevision.objects.create(
        item=item,
        version=1,
        action="created",
        item_type=rnm_type,
        type_name=rnm_type.name,
        category_name=rnm_type.category.name,
        category_slug=rnm_type.category.slug,
        type_slug=rnm_type.slug,
        profile=rnm_type.profile,
        has_rnm_complements=rnm_type.has_rnm_complements,
        requires_description=rnm_type.requires_description,
        description=item.description,
        status=STATUS_ACTIVE,
        **details,
    )


@pytest.mark.django_db(transaction=True)
class TestStructuredContextualJourney:
    """STRUCT-PEND-S2: progressive cadastro and Save-and-add-another."""

    def test_progressive_create_keyboard_and_add_another(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="s2_browser_writer")
        admission = _make_eligible_admission("P_S2_BROWSER_PROGRESSIVE")
        _load_catalog()
        tomografia = PendingItemType.objects.get(slug="imagem-tomografia")
        chd_rnm = PendingItemType.objects.get(slug="chd-rnm")

        page = new_page()
        _login(page, live_server.url, "s2_browser_writer")
        page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )

        # Progressive: no profile fields before a type is chosen.
        assert page.locator("#id_type_search").count() == 0
        assert page.locator("#pending-group-agendamento").is_visible() is False
        assert page.locator("#pending-group-tratamento").is_visible() is False
        assert page.locator("#pending-group-rnm").is_visible() is False

        # Category narrows the type options; nothing is deleted.
        image_category = str(tomografia.category_id)
        chd_category = str(chd_rnm.category_id)
        page.select_option("#id_category", label="Exames de imagem")
        flags = dict(_option_hidden_flags(page))
        assert flags[image_category] is False
        assert flags[chd_category] is True

        page.select_option("#id_item_type", str(tomografia.pk))
        assert page.locator("#pending-group-agendamento").is_visible() is True
        assert page.locator("#pending-group-tratamento").is_visible() is False
        assert page.locator("#pending-group-rnm").is_visible() is False

        # Agendada Não keeps the optional date hidden and needs no observation.
        page.select_option("#id_is_scheduled", "nao")
        assert page.locator("#pending-scheduled-date").is_visible() is False
        page.fill("#id_description", "")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        created = PendingItem.objects.get(admission=admission)
        assert created.is_scheduled is False
        assert created.description == ""
        assert "Agendada: Não" in page.content()

        # Both RNM entries are offered and the label tells them apart; the
        # chosen type sets the category automatically.
        rnm_labels = page.evaluate(
            """() => Array.from(
                    document.querySelectorAll('#id_item_type option')
                )
                .map((option) => option.textContent.trim())
                .filter((label) => label.endsWith(' > RNM'))"""
        )
        assert "Exames de imagem > RNM" in rnm_labels
        assert "CHD (Centro de Hemorragia Digestiva) > RNM" in rnm_labels
        page.select_option(
            "#id_item_type",
            label="CHD (Centro de Hemorragia Digestiva) > RNM",
        )
        assert page.locator("#id_category").input_value() == chd_category
        assert page.locator("#pending-group-rnm").is_visible() is True

        # Keyboard: arrow keys change Agendada and reveal the date control.
        page.select_option("#id_is_scheduled", "nao")
        assert page.locator("#pending-scheduled-date").is_visible() is False
        page.locator("#id_is_scheduled").focus()
        page.keyboard.press("ArrowUp")
        assert page.locator("#id_is_scheduled").input_value() == "sim"
        assert page.locator("#pending-scheduled-date").is_visible() is True

        page.fill("#id_scheduled_date", S2_SCHEDULED_DATE.isoformat())
        page.select_option("#id_contrast", "sim")
        page.select_option("#id_sedation", "nao")
        page.locator('[data-testid="pending-save-new"]').focus()
        assert page.evaluate("document.activeElement.dataset.testid") == (
            "pending-save-new"
        )
        with page.expect_navigation():
            page.keyboard.press("Enter")
        assert page.locator(".errorlist").count() == 0

        created_rows = list(
            PendingItem.objects.filter(admission=admission).values_list(
                "item_type__slug", "description", "is_scheduled",
                "scheduled_date", "contrast", "sedation",
            )
        )
        assert "chd-rnm" in [row[0] for row in created_rows], created_rows
        rnm = PendingItem.objects.get(admission=admission, item_type=chd_rnm)
        assert rnm.is_scheduled is True
        assert rnm.scheduled_date == S2_SCHEDULED_DATE
        assert rnm.contrast is True
        assert rnm.sedation is False
        content = page.content()
        assert "Data agendada: 10/11/2026" in content
        assert "Contraste: Sim" in content
        assert "Sedação: Não" in content

        # Save and add another returns an empty form, not copied details.
        assert page.locator("#id_scheduled_date").input_value() == ""
        assert page.locator("#id_description").input_value() == ""
        assert PendingItem.objects.filter(admission=admission).count() == 2
        page.reload(wait_until="domcontentloaded")
        assert PendingItem.objects.filter(admission=admission).count() == 2

        page.click(f'[data-testid="pending-history-{rnm.pk}"]')
        page.wait_for_url("**/history/**")
        history = page.content()
        assert "Contraste: Sim" in history
        assert "Data agendada: 10/11/2026" in history
        overflow = page.evaluate(
            "document.scrollingElement.scrollWidth - window.innerWidth"
        )
        assert overflow <= 1

    def test_mobile_viewport_creates_and_edits_details(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="s2_browser_mobile")
        admission = _make_eligible_admission("P_S2_BROWSER_MOBILE")
        _load_catalog()
        tomografia = PendingItemType.objects.get(slug="imagem-tomografia")

        page = new_page(viewport={"width": 390, "height": 844})
        _login(page, live_server.url, "s2_browser_mobile")
        page.goto(
            f"{live_server.url}/admissions/{admission.pk}/pending-items/",
            wait_until="domcontentloaded",
        )

        page.select_option("#id_item_type", str(tomografia.pk))
        assert page.locator("#pending-group-agendamento").is_visible() is True
        page.select_option("#id_is_scheduled", "nao")
        page.click('[data-testid="pending-create"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        item = PendingItem.objects.get(admission=admission)
        assert item.is_scheduled is False
        assert (
            page.evaluate(
                "document.scrollingElement.scrollWidth - window.innerWidth"
            )
            <= 1
        )

        page.click(f'[data-testid="pending-edit-{item.pk}"]')
        page.wait_for_url("**/edit/**")
        page.select_option("#id_is_scheduled", "sim")
        assert page.locator("#pending-scheduled-date").is_visible() is True
        page.fill("#id_scheduled_date", "2026-11-12")
        page.click('[data-testid="pending-save"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        item.refresh_from_db()
        assert item.is_scheduled is True
        assert item.scheduled_date.isoformat() == "2026-11-12"
        assert "Data agendada: 12/11/2026" in page.content()
        assert (
            page.evaluate(
                "document.scrollingElement.scrollWidth - window.innerWidth"
            )
            <= 1
        )


@pytest.mark.django_db(transaction=True)
class TestStructuredEditSurfaces:
    """STRUCT-PEND-S2: shared rules in the contextual page and the modal."""

    def test_quick_edit_modal_writes_details_and_keeps_other_values(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="s2_browser_modal")
        scene = _make_aggregate_scene()
        admission = scene["admission_a"]
        assert isinstance(admission, Admission)
        _load_catalog()
        rnm_type = PendingItemType.objects.get(slug="imagem-rnm")
        item = PendingItem.objects.create(
            admission=admission,
            item_type=rnm_type,
            description="rnm do modal sintetica",
            status=STATUS_ACTIVE,
            version=1,
            is_scheduled=True,
            contrast=True,
        )
        _rnm_revision(rnm_type, item, is_scheduled=True, contrast=True)

        page = new_page()
        _login(page, live_server.url, "s2_browser_modal")
        page.goto(f"{live_server.url}/pendencias/", wait_until="domcontentloaded")
        page.click(f'[data-testid="pending-edit-{item.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_scheduled_date",
            state="visible",
            timeout=15000,
        )
        modal_scheduled = page.locator(
            "#pending-modal-body #id_is_scheduled"
        ).input_value()
        assert modal_scheduled == "sim"
        page.fill(
            "#pending-modal-body #id_scheduled_date",
            S2_MODAL_DATE.isoformat(),
        )
        with page.expect_navigation():
            page.click("#pending-modal-body [data-testid='pending-save']")
        item.refresh_from_db()
        assert item.scheduled_date == S2_MODAL_DATE
        assert item.contrast is True
        assert item.description == "rnm do modal sintetica"
        assert "atualizada com sucesso" in page.content()

        # Conflict: another version lands while the modal stays open.
        page.click(f'[data-testid="pending-edit-{item.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_scheduled_date",
            state="visible",
            timeout=15000,
        )
        page.fill("#pending-modal-body #id_scheduled_date", "2026-11-20")
        PendingItem.objects.filter(pk=item.pk).update(version=item.version + 1)
        page.click("#pending-modal-body [data-testid='pending-save']")
        page.wait_for_selector(
            "#pending-modal-body .alert-danger",
            state="visible",
            timeout=15000,
        )
        conflict = page.locator("#pending-modal-body").inner_html()
        assert "alterada por outra pessoa" in conflict
        assert "20/11/2026" in conflict
        item.refresh_from_db()
        assert item.scheduled_date == S2_MODAL_DATE

    def test_confirmed_and_cancelled_detail_removal(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="s2_browser_removal")
        admission = _make_eligible_admission("P_S2_BROWSER_REMOVAL")
        _load_catalog()
        rnm_type = PendingItemType.objects.get(slug="imagem-rnm")
        tomografia = PendingItemType.objects.get(slug="imagem-tomografia")
        item = PendingItem.objects.create(
            admission=admission,
            item_type=rnm_type,
            description="",
            status=STATUS_ACTIVE,
            version=1,
            is_scheduled=True,
            scheduled_date=S2_SCHEDULED_DATE,
            contrast=True,
        )
        _rnm_revision(
            rnm_type,
            item,
            is_scheduled=True,
            scheduled_date=S2_SCHEDULED_DATE,
            contrast=True,
        )
        edit_url = (
            f"{live_server.url}/admissions/{admission.pk}/pending-items/"
            f"{item.pk}/edit/"
        )
        list_url = f"{live_server.url}/admissions/{admission.pk}/pending-items/"

        page = new_page()
        _login(page, live_server.url, "s2_browser_removal")
        page.goto(edit_url, wait_until="domcontentloaded")
        page.select_option("#id_item_type", str(tomografia.pk))
        assert page.locator("#pending-removal-box").is_visible() is True
        removal_text = page.locator("#pending-removal-box").inner_text()
        assert "Contraste" in removal_text
        assert "Sedação" not in removal_text
        page.goto(list_url, wait_until="domcontentloaded")
        item.refresh_from_db()
        assert item.item_type_id == rnm_type.pk
        assert item.contrast is True
        assert item.version == 1

        page.goto(edit_url, wait_until="domcontentloaded")
        page.select_option("#id_item_type", str(tomografia.pk))
        page.check("#id_confirm_detail_removal")
        page.click('[data-testid="pending-save"]')
        page.wait_for_url(f"**/admissions/{admission.pk}/pending-items/**")
        item.refresh_from_db()
        assert item.item_type_id == tomografia.pk
        assert item.contrast is None
        assert item.scheduled_date == S2_SCHEDULED_DATE

        page.click(f'[data-testid="pending-history-{item.pk}"]')
        page.wait_for_url("**/history/**")
        assert "Contraste: Sim" in page.content()


S2_TREATMENT_START = date(2026, 11, 1)
S2_TREATMENT_END = date(2026, 11, 10)
S2_SIGNATURE_FIRST = datetime(2026, 11, 12, 9, 30, tzinfo=TZ)
S2_SIGNATURE_SECOND = datetime(2026, 11, 14, 8, 0, tzinfo=TZ)


def _pending_item_card(page: Page, item_id: int) -> Locator:
    """The contextual card that owns one item's details and actions."""
    return page.locator(
        "div.card",
        has=page.locator(f'[data-testid="pending-history-{item_id}"]'),
    )


def _card_detail_text(page: Page, item_id: int) -> str:
    return _pending_item_card(page, item_id).locator(
        '[data-testid="pending-details"]'
    ).inner_text()


def _horizontal_overflow(page: Page) -> float:
    return page.evaluate(
        "document.scrollingElement.scrollWidth - window.innerWidth"
    )


@pytest.mark.django_db(transaction=True)
class TestStructuredTreatmentAndSignatureJourney:
    """STRUCT-PEND-S2 R4: browser create/edit for the two remaining profiles.

    The treatment-period (``Antibióticos``) and signature-document
    (``Assinatura do sumário de alta``) profiles are exercised through the
    real live_server form, their contextual edit page and the persisted
    history, including keyboard submission and the 390 px viewport.
    """

    def test_treatment_period_create_edit_history_and_keyboard(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="s2_browser_treatment")
        admission = _make_eligible_admission("P_S2_BROWSER_TREATMENT")
        _load_catalog()
        antibioticos = PendingItemType.objects.get(
            slug="infeccioso-antibioticos"
        )
        assert antibioticos.profile == PROFILE_TREATMENT
        patient_key = admission.patient.patient_source_key
        admission_date = admission.admission_date
        list_url = f"{live_server.url}/admissions/{admission.pk}/pending-items/"

        page = new_page()
        _login(page, live_server.url, "s2_browser_treatment")
        page.goto(list_url, wait_until="domcontentloaded")

        # Only the treatment-period group applies to this type.
        page.select_option("#id_item_type", str(antibioticos.pk))
        assert page.locator("#pending-group-tratamento").is_visible() is True
        assert page.locator("#pending-group-assinatura").is_visible() is False
        assert page.locator("#pending-group-agendamento").is_visible() is False
        assert page.locator("#pending-group-rnm").is_visible() is False

        # Partial period: only the start date, submitted by keyboard.
        page.fill("#id_treatment_start_date", S2_TREATMENT_START.isoformat())
        page.locator('[data-testid="pending-create"]').focus()
        assert (
            page.evaluate("document.activeElement.dataset.testid")
            == "pending-create"
        )
        with page.expect_navigation():
            page.keyboard.press("Enter")
        page.wait_for_url(list_url)

        item = PendingItem.objects.get(admission=admission)
        assert item.treatment_start_date == S2_TREATMENT_START
        assert item.treatment_end_date is None
        assert item.signature_at is None
        assert item.is_scheduled is None
        assert item.status == STATUS_ACTIVE
        assert item.version == 1
        assert item.finalized_at is None
        details = _card_detail_text(page, item.pk)
        assert "Início do tratamento: 01/11/2026" in details
        assert "Previsão de término: Não informado" in details

        # Edit recovers the stored start date and adds the end date.
        page.click(f'[data-testid="pending-edit-{item.pk}"]')
        page.wait_for_url("**/edit/**")
        assert page.locator("#pending-group-tratamento").is_visible() is True
        assert page.locator("#id_treatment_start_date").input_value() == (
            "2026-11-01"
        )
        assert page.locator("#id_treatment_end_date").input_value() == ""
        page.fill("#id_treatment_end_date", S2_TREATMENT_END.isoformat())
        page.locator('[data-testid="pending-save"]').focus()
        assert (
            page.evaluate("document.activeElement.dataset.testid")
            == "pending-save"
        )
        with page.expect_navigation():
            page.keyboard.press("Enter")
        page.wait_for_url(list_url)

        item.refresh_from_db()
        assert item.treatment_start_date == S2_TREATMENT_START
        assert item.treatment_end_date == S2_TREATMENT_END
        assert item.version == 2
        details = _card_detail_text(page, item.pk)
        assert "Início do tratamento: 01/11/2026" in details
        assert "Previsão de término: 10/11/2026" in details

        # History keeps both versions with their own details.
        page.click(f'[data-testid="pending-history-{item.pk}"]')
        page.wait_for_url("**/history/**")
        current = page.locator('[data-testid="pending-details"]').inner_text()
        assert "Início do tratamento: 01/11/2026" in current
        assert "Previsão de término: 10/11/2026" in current
        versions = page.locator("tbody tr")
        assert versions.count() == 2
        first = versions.nth(0).inner_text()
        second = versions.nth(1).inner_text()
        assert "v1" in first
        assert "Início do tratamento: 01/11/2026" in first
        assert "Previsão de término: Não informado" in first
        assert "v2" in second
        assert "Previsão de término: 10/11/2026" in second
        assert "Antibióticos" in page.content()

        # 390 px: the stored details still render without overflow.
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(list_url, wait_until="domcontentloaded")
        assert "Previsão de término: 10/11/2026" in _card_detail_text(
            page, item.pk
        )
        assert _horizontal_overflow(page) <= 1

        # Creating and editing details neither finalizes nor moves the episode.
        admission.refresh_from_db()
        assert admission.discharge_date is None
        assert admission.admission_date == admission_date
        assert admission.patient.patient_source_key == patient_key
        item.refresh_from_db()
        assert item.status == STATUS_ACTIVE
        assert item.finalized_at is None
        assert set(item.revisions.values_list("action", flat=True)) == {
            "created",
            "updated",
        }

    def test_signature_document_create_edit_mobile_and_does_not_finalize(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _ = routed_browser_page
        _make_writer(username="s2_browser_signature")
        admission = _make_eligible_admission("P_S2_BROWSER_SIGNATURE")
        _load_catalog()
        sumario = PendingItemType.objects.get(slug="sumario-assinatura")
        assert sumario.profile == PROFILE_SIGNATURE
        patient_key = admission.patient.patient_source_key
        admission_date = admission.admission_date
        list_url = f"{live_server.url}/admissions/{admission.pk}/pending-items/"

        page = new_page(viewport={"width": 390, "height": 844})
        _login(page, live_server.url, "s2_browser_signature")
        page.goto(list_url, wait_until="domcontentloaded")

        page.select_option("#id_item_type", str(sumario.pk))
        assert page.locator("#pending-group-assinatura").is_visible() is True
        assert page.locator("#pending-group-tratamento").is_visible() is False
        assert page.locator("#pending-group-agendamento").is_visible() is False
        assert page.locator("#pending-group-rnm").is_visible() is False

        # Signature entered by keyboard at 390 px.
        page.fill("#id_signature_at", "2026-11-12T09:30")
        page.locator('[data-testid="pending-create"]').focus()
        assert (
            page.evaluate("document.activeElement.dataset.testid")
            == "pending-create"
        )
        with page.expect_navigation():
            page.keyboard.press("Enter")
        page.wait_for_url(list_url)

        item = PendingItem.objects.get(admission=admission)
        assert item.signature_at == S2_SIGNATURE_FIRST
        assert item.treatment_start_date is None
        assert item.treatment_end_date is None
        assert item.is_scheduled is None
        assert item.status == STATUS_ACTIVE
        assert item.version == 1
        assert item.finalized_at is None
        details = _card_detail_text(page, item.pk)
        assert "Assinatura do sumário em: 12/11/2026 09:30" in details
        assert _horizontal_overflow(page) <= 1

        # Edit recovers the stored instant in local wall time and persists
        # the new one; the item stays active.
        page.click(f'[data-testid="pending-edit-{item.pk}"]')
        page.wait_for_url("**/edit/**")
        assert page.locator("#pending-group-assinatura").is_visible() is True
        assert page.locator("#id_signature_at").input_value() == (
            "2026-11-12T09:30"
        )
        page.fill("#id_signature_at", "2026-11-14T08:00")
        page.locator('[data-testid="pending-save"]').focus()
        with page.expect_navigation():
            page.keyboard.press("Enter")
        page.wait_for_url(list_url)
        item.refresh_from_db()
        assert item.signature_at == S2_SIGNATURE_SECOND
        assert item.status == STATUS_ACTIVE
        assert item.version == 2
        assert "Assinatura do sumário em: 14/11/2026 08:00" in (
            _card_detail_text(page, item.pk)
        )
        assert _horizontal_overflow(page) <= 1

        # A later edit of the observation alone keeps the stored instant.
        page.click(f'[data-testid="pending-edit-{item.pk}"]')
        page.wait_for_url("**/edit/**")
        page.fill("#id_description", "sumario assinado sintetico")
        page.click('[data-testid="pending-save"]')
        page.wait_for_url(list_url)
        item.refresh_from_db()
        assert item.signature_at == S2_SIGNATURE_SECOND
        assert item.description == "sumario assinado sintetico"
        assert item.version == 3

        # History shows the current value and each version's own value.
        page.click(f'[data-testid="pending-history-{item.pk}"]')
        page.wait_for_url("**/history/**")
        current = page.locator('[data-testid="pending-details"]').inner_text()
        assert "Assinatura do sumário em: 14/11/2026 08:00" in current
        versions = page.locator("tbody tr")
        assert versions.count() == 3
        assert "12/11/2026 09:30" in versions.nth(0).inner_text()
        assert "14/11/2026 08:00" in versions.nth(1).inner_text()
        assert "14/11/2026 08:00" in versions.nth(2).inner_text()
        assert "Assinatura do sumário de alta" in page.content()

        # Signing never finalizes the item nor changes the episode identity.
        admission.refresh_from_db()
        assert admission.discharge_date is None
        assert admission.admission_date == admission_date
        assert admission.patient.patient_source_key == patient_key
        assert item.finalized_at is None
        assert set(item.revisions.values_list("action", flat=True)) == {
            "created",
            "updated",
        }


S3_CHD_DATE = date(2026, 11, 10)
S3_CHD_EDITED = "2026-11-15"


def _make_s3_admission(key: str, setor: str, leito: str) -> Admission:
    patient = Patient.objects.create(
        patient_source_key=key,
        source_system="tasy",
        name=f"PACIENTE SINTETICO {key}",
    )
    admission = Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=f"ADM_{key}",
        admission_date=_dt("2026-06-01T08:00:00"),
    )
    CensusSnapshot.objects.create(
        captured_at=_dt("2026-06-10T08:00:00"),
        setor=setor,
        leito=leito,
        prontuario=key,
        nome=f"PACIENTE SINTETICO {key}",
        bed_status=BedStatus.OCCUPIED,
    )
    return admission


def _s3_item(
    admission: Admission,
    item_type: PendingItemType,
    description: str,
    *,
    legacy_first: bool = False,
    **details,
) -> PendingItem:
    """Active item with its revision snapshot; optionally a pre-S1 legacy v1."""
    version = 2 if legacy_first else 1
    item = PendingItem.objects.create(
        admission=admission,
        item_type=item_type,
        description=description,
        status=STATUS_ACTIVE,
        version=version,
        **details,
    )
    if legacy_first:
        PendingItemRevision.objects.create(
            item=item,
            version=1,
            action="created",
            item_type=item_type,
            type_name=item_type.name,
            description=description,
            status=STATUS_ACTIVE,
        )
    PendingItemRevision.objects.create(
        item=item,
        version=version,
        action="created" if version == 1 else "updated",
        item_type=item_type,
        type_name=item_type.name,
        category_name=item_type.category.name,
        category_slug=item_type.category.slug,
        type_slug=item_type.slug,
        profile=item_type.profile,
        has_rnm_complements=item_type.has_rnm_complements,
        requires_description=item_type.requires_description,
        description=description,
        status=STATUS_ACTIVE,
        is_scheduled=details.get("is_scheduled"),
        scheduled_date=details.get("scheduled_date"),
        contrast=details.get("contrast"),
        sedation=details.get("sedation"),
    )
    return item


@pytest.mark.django_db(transaction=True)
class TestCategorizedAggregateJourney:
    """STRUCT-PEND-S3: categorized follow-up in both aggregate views."""

    def _scene(self) -> dict[str, object]:
        _load_catalog()
        admission_a = _make_s3_admission("P_S3_CAT_A", "UTI GERAL", "U01")
        admission_b = _make_s3_admission("P_S3_CAT_B", "ENFERMARIA 1", "E02")
        chd_rnm = PendingItemType.objects.get(slug="chd-rnm")
        imagem_rnm = PendingItemType.objects.get(slug="imagem-rnm")
        chd_a = _s3_item(
            admission_a,
            chd_rnm,
            "marcador-chd-a",
            legacy_first=True,
            is_scheduled=True,
            scheduled_date=S3_CHD_DATE,
            contrast=True,
        )
        imagem_a = _s3_item(
            admission_a,
            imagem_rnm,
            "marcador-imagem-a",
            is_scheduled=False,
            contrast=False,
            sedation=False,
        )
        chd_b = _s3_item(
            admission_b, chd_rnm, "marcador-chd-b", is_scheduled=False
        )
        return {
            "admission_a": admission_a,
            "admission_b": admission_b,
            "chd_rnm": chd_rnm,
            "imagem_rnm": imagem_rnm,
            "chd_a": chd_a,
            "imagem_a": imagem_a,
            "chd_b": chd_b,
        }

    def test_categorized_filters_details_and_refresh(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_writer(username="s3_browser_writer")
        scene = self._scene()
        chd_rnm = scene["chd_rnm"]
        imagem_rnm = scene["imagem_rnm"]
        chd_a = scene["chd_a"]
        chd_b = scene["chd_b"]
        assert isinstance(chd_rnm, PendingItemType)
        assert isinstance(imagem_rnm, PendingItemType)
        assert isinstance(chd_a, PendingItem)
        assert isinstance(chd_b, PendingItem)
        admission_a = scene["admission_a"]
        admission_b = scene["admission_b"]
        assert isinstance(admission_a, Admission)
        assert isinstance(admission_b, Admission)

        page = new_page()
        _login(page, live_server.url, "s3_browser_writer")
        page.goto(
            f"{live_server.url}/pendencias/", wait_until="domcontentloaded"
        )
        unfiltered = page.content()
        assert "CHD (Centro de Hemorragia Digestiva)" in unfiltered
        assert "Exames de imagem" in unfiltered
        assert "Data agendada: 10/11/2026" in unfiltered
        assert "Contraste: Sim" in unfiltered
        assert "Sedação: Não informado" in unfiltered
        assert "Sedação: Não" in unfiltered

        page.select_option("#f_categoria", str(chd_rnm.category_id))
        page.select_option("#f_tipo", str(chd_rnm.pk))
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        filtered = page.content()
        assert f"categoria={chd_rnm.category_id}" in page.url
        assert "marcador-chd-a" in filtered
        assert "marcador-chd-b" in filtered
        assert "marcador-imagem-a" not in filtered
        assert (
            page.locator('[data-testid="indicators-patients"]').inner_text()
            == "2"
        )

        page.click(f'[data-testid="pending-history-{chd_a.pk}"]')
        page.wait_for_selector(
            f"#history-body-{chd_a.pk} >> text=Data agendada: 10/11/2026",
            timeout=15000,
        )
        fragment = page.locator(f"#history-body-{chd_a.pk}").inner_text()
        assert "Detalhes não registrados nesta versão" in fragment
        assert "Classificação não registrada nesta versão" in fragment

        page.select_option("#f_tipo", str(imagem_rnm.pk))
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        incompatible = page.content()
        assert "Nenhuma pendência corresponde aos filtros." in incompatible
        assert "não se combinam" in incompatible

        page.select_option("#f_categoria", str(imagem_rnm.category_id))
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        imagem_view = page.content()
        assert "marcador-imagem-a" in imagem_view
        assert "marcador-chd-a" not in imagem_view
        assert "Contraste: Não" in imagem_view

        page.select_option("#f_categoria", str(chd_rnm.category_id))
        page.select_option("#f_tipo", str(chd_rnm.pk))
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        assert "view=items" in page.url
        assert f"categoria={chd_rnm.category_id}" in page.url
        items_view = page.content()
        assert "marcador-chd-a" in items_view
        assert "marcador-imagem-a" not in items_view
        assert "Data agendada: 10/11/2026" in items_view

        page.click(f'[data-testid="pending-edit-{chd_a.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_scheduled_date",
            state="visible",
            timeout=15000,
        )
        page.fill("#pending-modal-body #id_scheduled_date", S3_CHD_EDITED)
        with page.expect_navigation():
            page.click("#pending-modal-body [data-testid='pending-save']")
        assert "view=items" in page.url
        assert f"categoria={chd_rnm.category_id}" in page.url
        assert f"tipo={chd_rnm.pk}" in page.url
        edited = page.content()
        assert "Data agendada: 15/11/2026" in edited
        assert "atualizada com sucesso" in edited
        page.click(f'[data-testid="pending-history-{chd_a.pk}"]')
        page.wait_for_selector(
            f"#history-body-{chd_a.pk} >> text=Data agendada: 15/11/2026",
            timeout=15000,
        )
        versions = page.locator(f"#history-body-{chd_a.pk}").inner_text()
        assert "v2" in versions
        assert "Contraste: Sim" in versions

        page.click(f'[data-testid="pending-finalize-{chd_b.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_target_status",
            state="visible",
            timeout=15000,
        )
        page.select_option(
            "#pending-modal-body #id_target_status", STATUS_CLOSED_UNRESOLVED
        )
        with page.expect_navigation():
            page.click('[data-testid="pending-finalize-confirm"]')
        assert f"categoria={chd_rnm.category_id}" in page.url
        finalized = page.content()
        assert "marcador-chd-b" not in finalized
        assert "marcador-chd-a" in finalized
        assert (
            page.locator(f'[data-testid="pending-row-{chd_b.pk}"]').count()
            == 0
        )
        assert (
            page.locator('[data-testid="indicators-patients"]').inner_text()
            == "1"
        )
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        assert "view=patients" in page.url
        assert f"categoria={chd_rnm.category_id}" in page.url
        assert (
            page.locator(
                f'[data-testid="patient-group-{admission_b.pk}"]'
            ).count()
            == 0
        )
        assert (
            page.locator(
                f'[data-testid="patient-group-{admission_a.pk}"]'
            ).count()
            == 1
        )
        page.goto(
            f"{live_server.url}/pendencias/?status=all"
            f"&categoria={chd_rnm.category_id}",
            wait_until="domcontentloaded",
        )
        assert "marcador-chd-b" in page.content()

    def test_mobile_categorized_panel(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_writer(username="s3_browser_mobile")
        scene = self._scene()
        chd_rnm = scene["chd_rnm"]
        chd_a = scene["chd_a"]
        assert isinstance(chd_rnm, PendingItemType)
        assert isinstance(chd_a, PendingItem)

        page = new_page(viewport={"width": 390, "height": 844})
        _login(page, live_server.url, "s3_browser_mobile")
        page.goto(
            f"{live_server.url}/pendencias/?view=items"
            f"&categoria={chd_rnm.category_id}&tipo={chd_rnm.pk}",
            wait_until="domcontentloaded",
        )
        content = page.content()
        assert "marcador-chd-a" in content
        assert "marcador-imagem-a" not in content
        assert "Data agendada: 10/11/2026" in content
        assert "Contraste: Sim" in content

        page.click(f'[data-testid="pending-history-{chd_a.pk}"]')
        page.wait_for_selector(
            f"#history-body-{chd_a.pk} >> text=Data agendada: 10/11/2026",
            timeout=15000,
        )
        assert "Detalhes não registrados nesta versão" in page.locator(
            f"#history-body-{chd_a.pk}"
        ).inner_text()

        page.click(f'[data-testid="pending-edit-{chd_a.pk}"]')
        page.wait_for_selector(
            "#pending-modal-body #id_scheduled_date",
            state="visible",
            timeout=15000,
        )
        page.click('#pending-modal-body button[data-bs-dismiss="modal"]')
        page.wait_for_selector(
            "#pending-modal-body #id_scheduled_date",
            state="hidden",
            timeout=15000,
        )
        assert _horizontal_overflow(page) <= 1


LOS_BROWSER_ROWS = [
    ("P_LOS_B100", "L01", 100),
    ("P_LOS_B2", "L02", 2),
    ("P_LOS_BN", "L03", None),
    ("P_LOS_B10", "L04", 10),
    ("P_LOS_B0", "L05", 0),
    ("P_LOS_B1", "L06", 1),
]


def _make_los_browser_scene() -> dict[str, Admission]:
    _ensure_bootstrap()
    admissions: dict[str, Admission] = {}
    for key, leito, tempo in LOS_BROWSER_ROWS:
        patient = Patient.objects.create(
            patient_source_key=key,
            source_system="tasy",
            name=f"PACIENTE SINTETICO {key}",
        )
        admission = Admission.objects.create(
            patient=patient,
            source_system="tasy",
            source_admission_key=f"ADM_{key}",
            admission_date=None,
        )
        CensusSnapshot.objects.create(
            captured_at=_dt("2026-06-10T08:00:00"),
            setor="CLINICA MEDICA",
            leito=leito,
            prontuario=key,
            nome=f"PACIENTE SINTETICO {key}",
            bed_status=BedStatus.OCCUPIED,
            tempo_internacao=tempo,
        )
        _make_agg_item(admission, f"los-{key.lower()}", age_days=1)
        admissions[key] = admission
    return admissions


def _visible_group_prontuarios(page: Page) -> list[str]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll(
            '[data-testid^="patient-group-"]'))
          .map(el => el.textContent)"""
    )  # type: ignore[return-value]


@pytest.mark.django_db(transaction=True)
class TestLengthOfStayJourney:
    """LOS-PEND-S1 R2/R3/R4: real browser sorting, modes and mobile."""

    def _group_order(self, page: Page) -> list[str]:
        keys = [key for key, _leito, _tempo in LOS_BROWSER_ROWS]
        texts = _visible_group_prontuarios(page)
        order: list[str] = []
        for text in texts:
            order.append(next(key for key in keys if key in text))
        return order

    def _row_prontuario_order(self, page: Page) -> list[str]:
        row_texts = page.locator('[data-testid^="pending-row-"]').all_inner_texts()
        keys = [key for key, _leito, _tempo in LOS_BROWSER_ROWS]
        return [next(key for key in keys if key in text) for text in row_texts]

    def test_desktop_sort_display_mode_switch_and_export_link(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_reader(username="los_browser_reader")
        _make_los_browser_scene()

        page = new_page()
        _login(page, live_server.url, "los_browser_reader")
        page.goto(
            f"{live_server.url}/pendencias/?ordenar=internacao_asc",
            wait_until="domcontentloaded",
        )
        content = page.content()
        assert "Tempo de internação: 0 dias" in content
        assert "Tempo de internação: 1 dia" in content
        assert "Tempo de internação: 2 dias" in content
        assert "Tempo de internação: 10 dias" in content
        assert "Tempo de internação: 100 dias" in content
        assert "Tempo de internação: Não informado" in content
        assert page.locator("#f_ordenar").input_value() == "internacao_asc"
        assert self._group_order(page) == [
            "P_LOS_B0", "P_LOS_B1", "P_LOS_B2",
            "P_LOS_B10", "P_LOS_B100", "P_LOS_BN",
        ]

        page.select_option("#f_ordenar", "internacao_desc")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        assert "ordenar=internacao_desc" in page.url
        assert self._group_order(page) == [
            "P_LOS_B100", "P_LOS_B10", "P_LOS_B2",
            "P_LOS_B1", "P_LOS_B0", "P_LOS_BN",
        ]

        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        assert "view=items" in page.url
        assert "ordenar=internacao_desc" in page.url
        items_content = page.content()
        assert "Tempo de internação: 100 dias" in items_content
        assert "Tempo de internação: Não informado" in items_content
        assert self._row_prontuario_order(page) == [
            "P_LOS_B100", "P_LOS_B10", "P_LOS_B2",
            "P_LOS_B1", "P_LOS_B0", "P_LOS_BN",
        ]

        export_href = page.locator('[data-testid="aggregate-export"]').get_attribute("href")
        assert export_href is not None
        assert "ordenar=internacao_desc" in export_href

        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        assert "ordenar=internacao_desc" in page.url
        assert self._group_order(page)[0] == "P_LOS_B100"
        assert _horizontal_overflow(page) <= 1

    def test_mobile_sort_and_display_without_global_overflow(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_reader(username="los_browser_mobile")
        _make_los_browser_scene()

        page = new_page(viewport={"width": 390, "height": 844})
        _login(page, live_server.url, "los_browser_mobile")
        page.goto(
            f"{live_server.url}/pendencias/?view=items&ordenar=internacao_asc",
            wait_until="domcontentloaded",
        )
        content = page.content()
        assert "Tempo de internação: 0 dias" in content
        assert "Tempo de internação: 1 dia" in content
        assert "Tempo de internação: Não informado" in content
        assert self._row_prontuario_order(page) == [
            "P_LOS_B0", "P_LOS_B1", "P_LOS_B2",
            "P_LOS_B10", "P_LOS_B100", "P_LOS_BN",
        ]
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        assert "ordenar=internacao_asc" in page.url
        assert "Tempo de internação: 100 dias" in page.content()
        assert _horizontal_overflow(page) <= 1


# --- LOS-PEND-S1 fix-1: multipage browser proof (review-1 P1, R3/R4) ---
# 22 matching groups / 23 matching items (> AGGREGATE_PER_PAGE=20 in both
# views), one patient with two matching items, ties (0/2/10 days), two
# unknown stays, and one filtered-out distractor in another unit. Leitos
# run counter to stay order so the default (unit/bed/patient) tie-break is
# observable and differs from both stay orderings.
LOS_MP_UNIT = "CLINICA MEDICA"
LOS_MP_DISTRACTOR_KEY = "P_LOS_MPDIST"
LOS_MP_ROWS: list[tuple[str, str, int | None, tuple[tuple[str, int], ...]]] = [
    ("P_LOS_MPA00", "M21", 50, (("a", 1),)),
    ("P_LOS_MPA01", "M20", 0, (("a", 1),)),
    ("P_LOS_MPA02", "M19", None, (("a", 1),)),
    ("P_LOS_MPA03", "M18", 10, (("a", 1),)),
    ("P_LOS_MPA04", "M17", 2, (("a", 1),)),
    ("P_LOS_MPA05", "M16", 100, (("a", 1),)),
    ("P_LOS_MPA06", "M15", 1, (("a", 1),)),
    ("P_LOS_MPA07", "M14", None, (("a", 1),)),
    ("P_LOS_MPA08", "M13", 2, (("a", 1),)),
    ("P_LOS_MPA09", "M12", 30, (("a", 3), ("b", 1))),
    ("P_LOS_MPA10", "M11", 5, (("a", 1),)),
    ("P_LOS_MPA11", "M10", 10, (("a", 1),)),
    ("P_LOS_MPA12", "M09", 7, (("a", 1),)),
    ("P_LOS_MPA13", "M08", 0, (("a", 1),)),
    ("P_LOS_MPA14", "M07", 20, (("a", 1),)),
    ("P_LOS_MPA15", "M06", 3, (("a", 1),)),
    ("P_LOS_MPA16", "M05", 90, (("a", 1),)),
    ("P_LOS_MPA17", "M04", 12, (("a", 1),)),
    ("P_LOS_MPA18", "M03", 15, (("a", 1),)),
    ("P_LOS_MPA19", "M02", 40, (("a", 1),)),
    ("P_LOS_MPA20", "M01", 60, (("a", 1),)),
    ("P_LOS_MPA21", "M00", 70, (("a", 1),)),
]
LOS_MP_KEYS = [key for key, _leito, _stay, _items in LOS_MP_ROWS]
LOS_MP_ITEM_TOKENS = [
    f"losmp-{key.lower()}-{suffix}"
    for key, _leito, _stay, items in LOS_MP_ROWS
    for suffix, _age in items
]

# Exact expected sequences derived from the fixture table above under the
# approved rule: numeric stay order, unknowns last in both directions,
# ties keep default unit/bed/patient order (beds M00..M21), and within the
# two-item patient the earlier-created item ("a", 3 days old) precedes "b".
LOS_MP_GROUPS_ASC_PAGE1 = [
    "P_LOS_MPA13", "P_LOS_MPA01", "P_LOS_MPA06", "P_LOS_MPA08",
    "P_LOS_MPA04", "P_LOS_MPA15", "P_LOS_MPA10", "P_LOS_MPA12",
    "P_LOS_MPA11", "P_LOS_MPA03", "P_LOS_MPA17", "P_LOS_MPA18",
    "P_LOS_MPA14", "P_LOS_MPA09", "P_LOS_MPA19", "P_LOS_MPA00",
    "P_LOS_MPA20", "P_LOS_MPA21", "P_LOS_MPA16", "P_LOS_MPA05",
]
LOS_MP_GROUPS_PAGE2_UNKNOWNS = ["P_LOS_MPA07", "P_LOS_MPA02"]
LOS_MP_GROUPS_DESC_PAGE1 = [
    "P_LOS_MPA05", "P_LOS_MPA16", "P_LOS_MPA21", "P_LOS_MPA20",
    "P_LOS_MPA00", "P_LOS_MPA19", "P_LOS_MPA09", "P_LOS_MPA14",
    "P_LOS_MPA18", "P_LOS_MPA17", "P_LOS_MPA11", "P_LOS_MPA03",
    "P_LOS_MPA12", "P_LOS_MPA10", "P_LOS_MPA15", "P_LOS_MPA08",
    "P_LOS_MPA04", "P_LOS_MPA06", "P_LOS_MPA13", "P_LOS_MPA01",
]
LOS_MP_ITEMS_ASC_PAGE1 = [
    "losmp-p_los_mpa13-a", "losmp-p_los_mpa01-a", "losmp-p_los_mpa06-a",
    "losmp-p_los_mpa08-a", "losmp-p_los_mpa04-a", "losmp-p_los_mpa15-a",
    "losmp-p_los_mpa10-a", "losmp-p_los_mpa12-a", "losmp-p_los_mpa11-a",
    "losmp-p_los_mpa03-a", "losmp-p_los_mpa17-a", "losmp-p_los_mpa18-a",
    "losmp-p_los_mpa14-a", "losmp-p_los_mpa09-a", "losmp-p_los_mpa09-b",
    "losmp-p_los_mpa19-a", "losmp-p_los_mpa00-a", "losmp-p_los_mpa20-a",
    "losmp-p_los_mpa21-a", "losmp-p_los_mpa16-a",
]
LOS_MP_ITEMS_ASC_PAGE2 = [
    "losmp-p_los_mpa05-a", "losmp-p_los_mpa07-a", "losmp-p_los_mpa02-a",
]
LOS_MP_ITEMS_DESC_PAGE1 = [
    "losmp-p_los_mpa05-a", "losmp-p_los_mpa16-a", "losmp-p_los_mpa21-a",
    "losmp-p_los_mpa20-a", "losmp-p_los_mpa00-a", "losmp-p_los_mpa19-a",
    "losmp-p_los_mpa09-a", "losmp-p_los_mpa09-b", "losmp-p_los_mpa14-a",
    "losmp-p_los_mpa18-a", "losmp-p_los_mpa17-a", "losmp-p_los_mpa11-a",
    "losmp-p_los_mpa03-a", "losmp-p_los_mpa12-a", "losmp-p_los_mpa10-a",
    "losmp-p_los_mpa15-a", "losmp-p_los_mpa08-a", "losmp-p_los_mpa04-a",
    "losmp-p_los_mpa06-a", "losmp-p_los_mpa13-a",
]
LOS_MP_ITEMS_DESC_PAGE2 = [
    "losmp-p_los_mpa01-a", "losmp-p_los_mpa07-a", "losmp-p_los_mpa02-a",
]


def _make_los_mp_scene() -> None:
    _ensure_bootstrap()
    rows = [(key, leito, LOS_MP_UNIT, stay, items) for key, leito, stay, items in LOS_MP_ROWS]
    rows.append(
        (LOS_MP_DISTRACTOR_KEY, "M99", "UTI DISTINTA", 0, (("a", 1),))
    )
    for key, leito, setor, tempo, items in rows:
        patient = Patient.objects.create(
            patient_source_key=key,
            source_system="tasy",
            name=f"PACIENTE SINTETICO {key}",
        )
        admission = Admission.objects.create(
            patient=patient,
            source_system="tasy",
            source_admission_key=f"ADM_{key}",
            admission_date=None,
        )
        CensusSnapshot.objects.create(
            captured_at=_dt("2026-06-10T08:00:00"),
            setor=setor,
            leito=leito,
            prontuario=key,
            nome=f"PACIENTE SINTETICO {key}",
            bed_status=BedStatus.OCCUPIED,
            tempo_internacao=tempo,
        )
        for suffix, age_days in items:
            _make_agg_item(
                admission, f"losmp-{key.lower()}-{suffix}", age_days=age_days
            )


def _los_mp_params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def _los_mp_group_order(page: Page) -> list[str]:
    keys = LOS_MP_KEYS + [LOS_MP_DISTRACTOR_KEY]
    order = []
    for text in _visible_group_prontuarios(page):
        order.append(next(key for key in keys if key in text))
    return order


def _los_mp_item_tokens_in(texts: list[str]) -> list[str]:
    tokens = LOS_MP_ITEM_TOKENS + [f"losmp-{LOS_MP_DISTRACTOR_KEY.lower()}-a"]
    return [next(token for token in tokens if token in text.lower()) for text in texts]


def _los_mp_row_tokens(page: Page) -> list[str]:
    return _los_mp_item_tokens_in(
        page.locator('[data-testid^="pending-row-"]').all_inner_texts()
    )


def _los_mp_click_pagination(page: Page, name: str) -> None:
    with page.expect_navigation():
        page.locator('[data-testid="pagination"] a.page-link').filter(
            has_text=name
        ).click()


def _los_mp_assert_selection(page: Page, *, unidade: str, ordenar: str) -> None:
    assert page.locator("#f_unidade").input_value() == unidade
    assert page.locator("#f_ordenar").input_value() == ordenar
    assert LOS_MP_DISTRACTOR_KEY not in page.content()


@pytest.mark.django_db(transaction=True)
class TestLengthOfStayMultipageJourney:
    """Fix-1 P1 closure: filter + both stay orders through real controls,
    actual pagination links, and actual mode switches, across pages."""

    def test_filter_both_orders_pagination_and_mode_switches(
        self, live_server, routed_browser_page
    ) -> None:
        new_page, _served = routed_browser_page
        _make_reader(username="los_mp_browser_reader")
        _make_los_mp_scene()
        # Fixture premise: both views exceed one page before filtering.
        assert len(LOS_MP_ROWS) > AGGREGATE_PER_PAGE
        assert len(LOS_MP_ITEM_TOKENS) > AGGREGATE_PER_PAGE

        page = new_page()
        _login(page, live_server.url, "los_mp_browser_reader")
        page.goto(f"{live_server.url}/pendencias/", wait_until="domcontentloaded")

        # Real filter + ascending order applied through the form controls.
        page.select_option("#f_unidade", LOS_MP_UNIT)
        page.select_option("#f_ordenar", "internacao_asc")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        params = _los_mp_params(page.url)
        assert params.get("unidade") == LOS_MP_UNIT
        assert params.get("ordenar") == "internacao_asc"
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_asc")
        content = page.content()
        assert "Tempo de internação: 0 dias" in content
        assert "Tempo de internação: 1 dia" in content
        groups_p1 = _los_mp_group_order(page)
        assert len(groups_p1) == AGGREGATE_PER_PAGE
        assert groups_p1 == LOS_MP_GROUPS_ASC_PAGE1

        # Actual pagination link preserves filter + order onto page 2.
        next_href = (
            page.locator('[data-testid="pagination"] a.page-link')
            .filter(has_text="Próxima")
            .get_attribute("href")
        )
        assert next_href is not None
        href_params = _los_mp_params(next_href)
        assert href_params.get("unidade") == LOS_MP_UNIT
        assert href_params.get("ordenar") == "internacao_asc"
        _los_mp_click_pagination(page, "Próxima")
        params = _los_mp_params(page.url)
        assert params.get("page") == "2"
        assert params.get("unidade") == LOS_MP_UNIT
        assert params.get("ordenar") == "internacao_asc"
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_asc")
        assert "Tempo de internação: Não informado" in page.content()
        assert _los_mp_group_order(page) == LOS_MP_GROUPS_PAGE2_UNKNOWNS

        # Back to page 1 through the actual "Anterior" link.
        _los_mp_click_pagination(page, "Anterior")
        assert _los_mp_params(page.url).get("page") == "1"
        assert _los_mp_group_order(page) == LOS_MP_GROUPS_ASC_PAGE1

        # Actual mode switch to items: filter + order preserved, page reset.
        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        params = _los_mp_params(page.url)
        assert params.get("view") == "items"
        assert params.get("unidade") == LOS_MP_UNIT
        assert params.get("ordenar") == "internacao_asc"
        assert params.get("page") in (None, "1")
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_asc")
        items_p1 = _los_mp_row_tokens(page)
        assert len(items_p1) == AGGREGATE_PER_PAGE
        assert items_p1 == LOS_MP_ITEMS_ASC_PAGE1
        assert items_p1[0] == "losmp-p_los_mpa13-a"
        assert items_p1[-1] == "losmp-p_los_mpa16-a"
        # The two-item patient keeps both items together, creation order.
        idx = items_p1.index("losmp-p_los_mpa09-a")
        assert items_p1[idx + 1] == "losmp-p_los_mpa09-b"

        # Item page boundary is non-vacuous: 100-day item is on page 2,
        # followed by both unknowns, reached via the actual link.
        _los_mp_click_pagination(page, "Próxima")
        params = _los_mp_params(page.url)
        assert params.get("page") == "2"
        assert params.get("unidade") == LOS_MP_UNIT
        assert params.get("ordenar") == "internacao_asc"
        assert params.get("view") == "items"
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_asc")
        assert _los_mp_row_tokens(page) == LOS_MP_ITEMS_ASC_PAGE2
        assert "Tempo de internação: 100 dias" in page.content()
        assert "Tempo de internação: Não informado" in page.content()

        # Descending order applied through the form (unit filter survives
        # submission because its selected value rides the real form).
        page.select_option("#f_ordenar", "internacao_desc")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        params = _los_mp_params(page.url)
        assert params.get("unidade") == LOS_MP_UNIT
        assert params.get("ordenar") == "internacao_desc"
        assert params.get("view") == "items"
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_desc")
        items_desc_p1 = _los_mp_row_tokens(page)
        assert len(items_desc_p1) == AGGREGATE_PER_PAGE
        assert items_desc_p1 == LOS_MP_ITEMS_DESC_PAGE1
        assert items_desc_p1[0] == "losmp-p_los_mpa05-a"
        assert items_desc_p1[-1] == "losmp-p_los_mpa13-a"

        _los_mp_click_pagination(page, "Próxima")
        params = _los_mp_params(page.url)
        assert params.get("page") == "2"
        assert params.get("ordenar") == "internacao_desc"
        assert params.get("unidade") == LOS_MP_UNIT
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_desc")
        assert _los_mp_row_tokens(page) == LOS_MP_ITEMS_DESC_PAGE2

        # Actual switch back to patients: descending groups across pages,
        # two-item group intact and internally in creation order.
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        params = _los_mp_params(page.url)
        assert params.get("view") == "patients"
        assert params.get("unidade") == LOS_MP_UNIT
        assert params.get("ordenar") == "internacao_desc"
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_desc")
        groups_desc_p1 = _los_mp_group_order(page)
        assert len(groups_desc_p1) == AGGREGATE_PER_PAGE
        assert groups_desc_p1 == LOS_MP_GROUPS_DESC_PAGE1
        section = page.locator('[data-testid^="patient-group-"]').filter(
            has_text="P_LOS_MPA09"
        )
        section_tokens = _los_mp_item_tokens_in(
            section.locator('[data-testid^="pending-row-"]').all_inner_texts()
        )
        assert section_tokens == [
            "losmp-p_los_mpa09-a",
            "losmp-p_los_mpa09-b",
        ]

        _los_mp_click_pagination(page, "Próxima")
        params = _los_mp_params(page.url)
        assert params.get("page") == "2"
        assert params.get("ordenar") == "internacao_desc"
        assert params.get("unidade") == LOS_MP_UNIT
        _los_mp_assert_selection(page, unidade=LOS_MP_UNIT, ordenar="internacao_desc")
        assert _los_mp_group_order(page) == LOS_MP_GROUPS_PAGE2_UNKNOWNS

        export_href = page.locator(
            '[data-testid="aggregate-export"]'
        ).get_attribute("href")
        assert export_href is not None
        export_params = _los_mp_params(export_href)
        assert export_params.get("unidade") == LOS_MP_UNIT
        assert export_params.get("ordenar") == "internacao_desc"
        assert _horizontal_overflow(page) <= 1


# --- LOS-PEND-S2: real XLSX download parity from the multipage scene ---
LOS_MP_STAY_BY_TOKEN = {
    f"losmp-{key.lower()}-{suffix}": stay
    for key, _leito, stay, items in LOS_MP_ROWS
    for suffix, _age in items
}
LOS_MP_REGISTRO_BY_TOKEN = {
    f"losmp-{key.lower()}-{suffix}": key
    for key, _leito, _stay, items in LOS_MP_ROWS
    for suffix, _age in items
}
LOS_MP_ITEMS_ASC_FULL = LOS_MP_ITEMS_ASC_PAGE1 + LOS_MP_ITEMS_ASC_PAGE2
LOS_MP_ITEMS_DESC_FULL = LOS_MP_ITEMS_DESC_PAGE1 + LOS_MP_ITEMS_DESC_PAGE2


def _los_mp_download(page: Page, path: Path) -> list[list]:
    with page.expect_download() as info:
        page.click('[data-testid="aggregate-export"]')
    info.value.save_as(str(path))
    sheet = _open_export(path)
    assert [cell.value for cell in sheet[1]] == EXPECTED_EXPORT_HEADERS
    assert len(EXPECTED_EXPORT_HEADERS) == 22
    _assert_export_sheet_usability(sheet)
    return _export_rows(sheet)


def _los_mp_assert_workbook(rows: list[list], expected_tokens: list[str]) -> None:
    descriptions = [r[EXPORT_COLUMN["Descrição/observação"]] for r in rows]
    assert descriptions == expected_tokens
    assert len(descriptions) == len(set(descriptions))
    assert f"losmp-{LOS_MP_DISTRACTOR_KEY.lower()}-a" not in descriptions
    stays = [r[EXPORT_COLUMN["Tempo de internação (dias)"]] for r in rows]
    assert stays == [LOS_MP_STAY_BY_TOKEN[t] for t in expected_tokens]
    registros = [r[EXPORT_COLUMN["Registro"]] for r in rows]
    assert registros == [LOS_MP_REGISTRO_BY_TOKEN[t] for t in expected_tokens]


@pytest.mark.django_db(transaction=True)
class TestLengthOfStayExportJourney:
    """LOS-PEND-S2 R1-R5 runtime: real filters/order/pagination/download.

    Reuses the S1 multipage scene (22 groups / 23 items). Downloads are
    taken through the real Exportar XLSX button in both views and both
    stay orders, after following actual pagination links, and the saved
    bytes are opened with openpyxl.
    """

    def test_downloads_match_applied_filters_orders_and_pages(
        self, live_server, routed_browser_page, tmp_path
    ) -> None:
        new_page, _served = routed_browser_page
        _make_reader(username="los_export_reader")
        _make_los_mp_scene()

        page = new_page(accept_downloads=True)
        _login(page, live_server.url, "los_export_reader")
        page.goto(f"{live_server.url}/pendencias/", wait_until="domcontentloaded")

        # Real form controls: unit filter + ascending stay order.
        page.select_option("#f_unidade", LOS_MP_UNIT)
        page.select_option("#f_ordenar", "internacao_asc")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        assert _los_mp_params(page.url).get("unidade") == LOS_MP_UNIT
        assert _los_mp_group_order(page) == LOS_MP_GROUPS_ASC_PAGE1

        # Follow the actual pagination link to page 2 (patients view).
        _los_mp_click_pagination(page, "Próxima")
        assert _los_mp_params(page.url).get("page") == "2"
        assert _los_mp_group_order(page) == LOS_MP_GROUPS_PAGE2_UNKNOWNS

        # Download from page 2 in patients view: ALL pages, per-item order.
        rows_asc_patients = _los_mp_download(
            page, tmp_path / "asc-patients.xlsx"
        )
        _los_mp_assert_workbook(rows_asc_patients, LOS_MP_ITEMS_ASC_FULL)

        # Switch to items view (actual control); download must be identical.
        with page.expect_navigation():
            page.click('[data-testid="view-items"]')
        assert _los_mp_params(page.url).get("view") == "items"
        _los_mp_click_pagination(page, "Próxima")
        assert _los_mp_row_tokens(page) == LOS_MP_ITEMS_ASC_PAGE2
        rows_asc_items = _los_mp_download(page, tmp_path / "asc-items.xlsx")
        _los_mp_assert_workbook(rows_asc_items, LOS_MP_ITEMS_ASC_FULL)
        assert rows_asc_items == rows_asc_patients

        # Changed-but-not-submitted form field must not change the export:
        # point Unidade at the distractor unit without applying, download.
        page.select_option("#f_unidade", "UTI DISTINTA")
        rows_pending = _los_mp_download(
            page, tmp_path / "asc-unsubmitted.xlsx"
        )
        _los_mp_assert_workbook(rows_pending, LOS_MP_ITEMS_ASC_FULL)

        # Restore the applied unit in the form, apply descending order.
        page.select_option("#f_unidade", LOS_MP_UNIT)
        page.select_option("#f_ordenar", "internacao_desc")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        assert _los_mp_params(page.url).get("ordenar") == "internacao_desc"
        assert _los_mp_row_tokens(page) == LOS_MP_ITEMS_DESC_PAGE1
        _los_mp_click_pagination(page, "Próxima")
        assert _los_mp_row_tokens(page) == LOS_MP_ITEMS_DESC_PAGE2
        rows_desc_items = _los_mp_download(
            page, tmp_path / "desc-items.xlsx"
        )
        _los_mp_assert_workbook(rows_desc_items, LOS_MP_ITEMS_DESC_FULL)

        # Patients view exports the same per-item sequence, descending.
        with page.expect_navigation():
            page.click('[data-testid="view-patients"]')
        _los_mp_click_pagination(page, "Próxima")
        assert _los_mp_group_order(page) == LOS_MP_GROUPS_PAGE2_UNKNOWNS
        rows_desc_patients = _los_mp_download(
            page, tmp_path / "desc-patients.xlsx"
        )
        _los_mp_assert_workbook(rows_desc_patients, LOS_MP_ITEMS_DESC_FULL)
        assert rows_desc_patients == rows_desc_items

        # Valid empty filter through the real form: headers only.
        page.select_option("#f_leito", "M99")
        with page.expect_navigation():
            page.click('[data-testid="filters-apply"]')
        empty_rows = _los_mp_download(page, tmp_path / "empty.xlsx")
        assert empty_rows == []

    def test_mobile_identification_and_export_button(
        self, live_server, routed_browser_page, tmp_path
    ) -> None:
        new_page, _served = routed_browser_page
        _make_reader(username="los_export_mobile_reader")
        _make_los_mp_scene()

        page = new_page(
            viewport={"width": 390, "height": 844}, accept_downloads=True
        )
        _login(page, live_server.url, "los_export_mobile_reader")
        page.goto(
            f"{live_server.url}/pendencias/?view=items"
            "&unidade=CLINICA%20MEDICA&ordenar=internacao_asc",
            wait_until="domcontentloaded",
        )
        content = page.content()
        assert "P_LOS_MPA13" in content
        assert "Tempo de internação: 0 dias" in content
        export_button = page.locator('[data-testid="aggregate-export"]')
        assert export_button.is_visible()
        assert export_button.is_enabled()
        assert _horizontal_overflow(page) <= 1
        rows = _los_mp_download(page, tmp_path / "mobile-asc.xlsx")
        _los_mp_assert_workbook(rows, LOS_MP_ITEMS_ASC_FULL)
