"""DSBS-S4 integration tests: substituted days on the real surfaces.

Proves the complete boundary-substitution contract through authenticated
HTTP surfaces, reusing the S2 materialization pattern (a materialized
revision whose closing boundary was substituted inside the cap):

- R1: ``/statistics/`` renders the ``boundary_closing_substituted`` badge
  (the existing template renders the strings of ``quality_warnings_json``);
- R2: without a date the page selects the substituted yesterday (complete
  with a substituted boundary is still the safe default);
- R3: the authenticated ZIP export carries the quality header with the
  substitution gap in every XLSX of the archive.

All fixtures are synthetic; no real patient data, no production access.
"""

from __future__ import annotations

import zipfile
from datetime import date, timedelta
from io import BytesIO
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission, User
from django.test import Client
from django.urls import reverse
from openpyxl import load_workbook

from apps.census.models import CapacityCatalogVersion
from apps.statistics_reports.export import (
    NO_DEGRADATION_MARKER,
    QUALITY_HEADER_LABEL,
)
from apps.statistics_reports.materialization import materialize_daily_statistics
from apps.statistics_reports.models import DailyStatisticsReport
from tests.integration.test_daily_statistics_materialization import (
    ACTIVATION,
    DAY,
    PREVIOUS_DAY,
    _accepted_census,
    _bahia,
    _base_lines,
    _build_catalog,
    _closing_lines,
)

_PAGE_MODULE = "apps.statistics_reports.presentation"
CLOSING_CODE = "boundary_closing_substituted"
EXPECTED_QUALITY_HEADER = (
    f"{QUALITY_HEADER_LABEL}: {CLOSING_CODE} (gap 5.3h)"
)


def page_url() -> str:
    return reverse("statistics_reports:daily_report")


def export_url() -> str:
    return reverse("statistics_reports:daily_report_export")


def _permission(codename: str) -> Permission:
    return Permission.objects.get(
        codename=codename,
        content_type__app_label="statistics_reports",
    )


def _logged_in_client(
    *, username: str, codenames: tuple[str, ...]
) -> Client:
    user = User.objects.create_user(username=username, password="testpass123")
    user.user_permissions.add(*[_permission(name) for name in codenames])
    client = Client()
    client.login(username=username, password="testpass123")
    return client


@pytest.fixture
def catalog(db) -> CapacityCatalogVersion:
    """Synthetic historical catalog of the shared DSRS-S2 fixtures."""
    return _build_catalog(
        effective_from=date(2026, 1, 1),
        algorithm_version="occupancy-v5",
        source_reference="synthetic DSBS-S4 catalog",
        source_sha256="f" * 64,
    )


@pytest.fixture
def substituted_report(catalog: CapacityCatalogVersion) -> DailyStatisticsReport:
    """A materialized day whose closing boundary was substituted (gap 5.3h)."""
    _accepted_census(
        catalog=catalog,
        started_at=_bahia(PREVIOUS_DAY, 21, 30),
        finished_at=_bahia(PREVIOUS_DAY, 22, 0),
        lines=_base_lines(),
    )
    _accepted_census(
        catalog=catalog,
        started_at=_bahia(PREVIOUS_DAY, 23, 30),
        finished_at=_bahia(DAY, 0, 30),
        lines=_base_lines(),
    )
    _accepted_census(
        catalog=catalog,
        started_at=_bahia(DAY, 14, 10),
        finished_at=_bahia(DAY, 14, 41),
        lines=_base_lines() + _closing_lines(),
    )
    outcome = materialize_daily_statistics(
        local_date=DAY, activation_date=ACTIVATION
    )
    return outcome.report


@pytest.fixture
def viewer_client(db) -> Client:
    return _logged_in_client(
        username="estatistica", codenames=("view_daily_statistics",)
    )


@pytest.fixture
def export_client(db) -> Client:
    return _logged_in_client(
        username="exportador",
        codenames=("view_daily_statistics", "export_daily_statistics"),
    )


@pytest.mark.django_db
class TestSubstitutedDayPage:
    """R1: the page renders the substitution badge of a substituted day."""

    def test_badge_of_the_substitution_code_is_rendered(
        self, viewer_client: Client, substituted_report: DailyStatisticsReport
    ) -> None:
        assert CLOSING_CODE in substituted_report.quality_warnings_json
        response = viewer_client.get(page_url(), {"date": DAY.isoformat()})
        assert response.status_code == 200
        body = response.content.decode()
        assert CLOSING_CODE in body
        assert "Qualidade do período:" in body

    def test_anonymous_request_is_still_redirected(
        self, client: Client, substituted_report: DailyStatisticsReport
    ) -> None:
        response = client.get(page_url(), {"date": DAY.isoformat()})
        assert response.status_code == 302


@pytest.mark.django_db
class TestSubstitutedDayDefaultDate:
    """R2: the substituted yesterday stays the safe default date."""

    def test_substituted_yesterday_is_selected_without_a_date(
        self, viewer_client: Client, substituted_report: DailyStatisticsReport
    ) -> None:
        with patch(f"{_PAGE_MODULE}._bahia_today", return_value=DAY + timedelta(days=1)):
            response = viewer_client.get(page_url())
        assert response.status_code == 200
        assert response.context["selected_date"] == DAY
        assert CLOSING_CODE in response.content.decode()


@pytest.mark.django_db
class TestSubstitutedDayExport:
    """R3: every XLSX of the authenticated ZIP carries the quality header."""

    def test_every_sheet_carries_the_quality_header_with_the_gap(
        self, export_client: Client, substituted_report: DailyStatisticsReport
    ) -> None:
        response = export_client.get(export_url(), {"date": DAY.isoformat()})
        assert response.status_code == 200
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            names = archive.namelist()
            assert names
            for name in names:
                workbook = load_workbook(BytesIO(archive.read(name)))
                assert len(workbook.sheetnames) == 1
                worksheet = workbook[workbook.sheetnames[0]]
                assert worksheet.cell(row=3, column=1).value == (
                    EXPECTED_QUALITY_HEADER
                )

    def test_clean_day_export_keeps_the_explicit_no_degradation_marker(
        self, export_client: Client, catalog: CapacityCatalogVersion
    ) -> None:
        """A day without codes shows the explicit marker, never silence."""
        lines = _base_lines()
        _accepted_census(
            catalog=catalog,
            started_at=_bahia(PREVIOUS_DAY, 21, 30),
            finished_at=_bahia(PREVIOUS_DAY, 22, 0),
            lines=lines,
        )
        _accepted_census(
            catalog=catalog,
            started_at=_bahia(PREVIOUS_DAY, 23, 30),
            finished_at=_bahia(DAY, 0, 30),
            lines=lines,
        )
        _accepted_census(
            catalog=catalog,
            started_at=_bahia(DAY, 21, 0),
            finished_at=_bahia(DAY, 21, 30),
            lines=_base_lines() + _closing_lines(),
        )
        report = materialize_daily_statistics(
            local_date=DAY, activation_date=ACTIVATION
        ).report
        assert not report.quality_warnings_json
        response = export_client.get(export_url(), {"date": DAY.isoformat()})
        assert response.status_code == 200
        expected = f"{QUALITY_HEADER_LABEL}: {NO_DEGRADATION_MARKER}"
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            assert archive.namelist()
            for name in archive.namelist():
                workbook = load_workbook(BytesIO(archive.read(name)))
                worksheet = workbook[workbook.sheetnames[0]]
                assert worksheet.cell(row=3, column=1).value == expected

    def test_export_without_the_permission_is_denied(
        self, viewer_client: Client, substituted_report: DailyStatisticsReport
    ) -> None:
        response = viewer_client.get(export_url(), {"date": DAY.isoformat()})
        assert response.status_code == 403
