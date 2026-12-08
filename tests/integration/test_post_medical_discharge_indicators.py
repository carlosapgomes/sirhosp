"""Integration: dedicated post-medical-discharge hospital indicator page.

PMDS-S1 proves through the real HTTP stack and PostgreSQL that:

- the anonymous request is redirected to login and an authenticated GET
  renders the dedicated page with ``Cache-Control: private, no-store``;
- the default cohort is the previous complete ``America/Bahia`` calendar
  month, selected by ``saida_em`` and counted with the whole interval once;
- records without ``saida_em`` stay outside the cohort and are not imputed;
- the whole interval follows the exit date across month boundaries;
- four six-hour intervals render 24 bed-hours and one equivalent bed-day;
- missing, negative, zero and valid intervals are separated;
- no cohort, no valid interval and genuinely zero durations are distinct
  states;
- temporal metrics ignore ``reconciliation_status`` and the page neither
  writes nor renders patient identifiers.

All fixtures are synthetic.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.discharges.indicators import (
    AnalysisPeriod,
    HospitalIndicators,
    hospital_indicators,
    previous_complete_month,
)
from apps.discharges.models import DischargeRecord
from apps.patients.models import (
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
    RECONCILIATION_STATUS_AMBIGUOUS,
    RECONCILIATION_STATUS_CONFLICT,
    RECONCILIATION_STATUS_PENDING,
    RECONCILIATION_STATUS_RECONCILED,
)

BAHIA = ZoneInfo("America/Bahia")
URL_NAME = "services_portal:post_medical_discharge_indicators"
EMPTY_COHORT_MESSAGE = "Nenhuma alta capturada no período."
NO_VALID_INTERVALS_MESSAGE = "Nenhum intervalo válido no período."
UNAVAILABLE_MESSAGE = "Indisponível"
ZERO_OBSERVED_MESSAGE = "Todos os intervalos válidos são iguais a zero"


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    """Pin a wall-clock instant to ``America/Bahia`` explicitly."""
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


def _at(period: AnalysisPeriod, day: int, hour: int, minute: int = 0) -> datetime:
    return _bahia(period.start.year, period.start.month, day, hour, minute)


def _combine(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=BAHIA)


def _seed_record(
    prontuario: str,
    alta_em: datetime | None,
    saida_em: datetime | None,
    *,
    status: str = RECONCILIATION_STATUS_PENDING,
    nome: str = "PACIENTE SINTETICO",
    leito: str = "LEITO-SINTETICO",
) -> DischargeRecord:
    """Create one synthetic discharge evidence row."""
    return DischargeRecord.objects.create(
        prontuario=prontuario,
        data_internacao=f"INT-{prontuario}",
        nome=nome,
        leito=leito,
        alta_em=alta_em,
        saida_em=saida_em,
        reconciliation_status=status,
    )


@pytest.fixture
def previous_month() -> AnalysisPeriod:
    return previous_complete_month(timezone.now())


@pytest.fixture
def page_url() -> str:
    return reverse(URL_NAME)


def _rendered(client: Client, url: str) -> tuple[Any, HospitalIndicators]:
    response = client.get(url)
    assert response.status_code == 200
    return response, response.context["indicators"]


def _visible_text(response: HttpResponse) -> str:
    """Rendered HTML with collapsed whitespace for readable assertions."""
    return re.sub(r"\s+", " ", response.content.decode())


@pytest.mark.django_db
class TestAuthenticationAndPrivacy:
    """Login is required and the rendered surface stays aggregate."""

    def test_anonymous_request_is_redirected_to_login(
        self, client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        _seed_record(
            "PRT-ANON-001",
            _at(previous_month, 10, 8),
            _at(previous_month, 10, 14),
        )

        response = client.get(page_url)

        assert response.status_code == 302
        assert response["Location"].startswith("/login/")
        assert "next=" in response["Location"]

    def test_authenticated_page_is_private_and_has_no_patient_payload(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        _seed_record(
            "PRT-ALFA-001",
            _at(previous_month, 10, 8),
            _at(previous_month, 10, 14),
            nome="NOME SINTETICO ALFA",
            leito="LEITO SINTETICO 77",
        )
        records_before = DischargeRecord.objects.count()

        response, indicators = _rendered(admin_client, page_url)

        assert response["Cache-Control"] == "private, no-store"
        assert indicators.partition.captured == 1
        assert indicators.partition.valid == 1

        content = _visible_text(response)
        assert "Permanência após alta médica" in content
        assert "PRT-ALFA-001" not in content
        assert "NOME SINTETICO ALFA" not in content
        assert "LEITO SINTETICO 77" not in content

        rendered_context = str(list(response.context))
        assert "PRT-ALFA-001" not in rendered_context
        assert "NOME SINTETICO ALFA" not in rendered_context
        assert "LEITO SINTETICO 77" not in rendered_context

        assert DischargeRecord.objects.count() == records_before

    def test_page_has_period_and_sector_controls_and_links_back_to_discharges(
        self, admin_client, page_url: str
    ) -> None:
        response = admin_client.get(page_url)

        assert response.status_code == 200
        content = response.content.decode()
        # PMDS-S2 adds the sector GET filter and PMDS-S3 the period controls.
        assert re.search(r'<form[^>]*method="get"', content, re.IGNORECASE) is not None
        assert "name=\"setor\"" in content
        assert "name=\"periodo\"" in content
        assert "name=\"agrupamento\"" in content
        assert "name=\"data_inicio\"" in content
        assert "name=\"data_fim\"" in content
        # The volume-chart day window is never inherited by this page.
        assert "name=\"dias\"" not in content
        assert reverse("services_portal:discharge_chart") in content
        assert "Voltar para Altas por Dia" in content

    def test_post_is_rejected_without_writing(self, admin_client, page_url: str) -> None:
        records_before = DischargeRecord.objects.count()

        response = admin_client.post(page_url)

        assert response.status_code == 405
        assert DischargeRecord.objects.count() == records_before


@pytest.mark.django_db
class TestDefaultPeriod:
    """The page opens on the previous complete local calendar month."""

    def test_default_period_is_the_previous_complete_month(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        response, indicators = _rendered(admin_client, page_url)

        assert indicators.period.start == previous_month.start
        assert indicators.period.end == previous_month.end
        assert indicators.period.is_partial is False
        period_days = (previous_month.end - previous_month.start).days + 1
        assert indicators.period_days == period_days

        content = _visible_text(response)
        assert previous_month.start.strftime("%d/%m/%Y") in content
        assert previous_month.end.strftime("%d/%m/%Y") in content
        assert f"{period_days} dias civis" in content

    def test_methodology_explains_units_and_cohort_attribution(
        self, admin_client, page_url: str
    ) -> None:
        response = admin_client.get(page_url)

        assert response.status_code == 200
        content = _visible_text(response)
        assert "America/Bahia" in content
        assert "saida_em" in content
        assert "alta_em" in content
        assert "dias-leito" in content
        assert "leitos equivalentes" in content
        assert "interpolação linear" in content
        assert "vagas simultâneas" in content


@pytest.mark.django_db
class TestExitCohort:
    """The cohort follows the local exit date and keeps whole intervals."""

    def test_month_boundary_keeps_the_whole_interval_once(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        # Medical discharge on the previous month's eve: 12 hours cross the
        # boundary and belong entirely to the exit month.
        _seed_record(
            "CRZ-12H",
            _combine(previous_month.start - timedelta(days=1), 18, 0),
            _combine(previous_month.start, 6, 0),
        )
        # Local boundary: 00:05 belongs to the new local date.
        _seed_record(
            "BND-0005",
            _combine(previous_month.start - timedelta(days=1), 23, 5),
            _combine(previous_month.start, 0, 5),
        )
        # Last local minute of the month stays inside the cohort.
        _seed_record(
            "EOM-2355",
            _combine(previous_month.end, 21, 55),
            _combine(previous_month.end, 23, 55),
        )
        # A current-month exit is outside the previous-month cohort.
        today = timezone.localdate(timezone=BAHIA)
        _seed_record(
            "CUR-EXIT",
            _combine(today, 8, 0),
            _combine(today, 10, 0),
        )

        response, indicators = _rendered(admin_client, page_url)

        assert indicators.partition.captured == 3
        assert indicators.partition.valid == 3
        assert indicators.bed_hours == pytest.approx(15.0)
        assert indicators.median_hours == pytest.approx(2.0)
        assert indicators.p90_hours == pytest.approx(10.0)
        assert "15,0" in _visible_text(response)

    def test_cross_month_interval_is_counted_only_by_the_exit_month(
        self, previous_month: AnalysisPeriod
    ) -> None:
        prior_end = previous_month.start - timedelta(days=1)
        prior_month = AnalysisPeriod(
            start=prior_end.replace(day=1), end=prior_end
        )
        _seed_record(
            "CRZ-ONLY-ONCE",
            _combine(previous_month.start - timedelta(days=1), 18, 0),
            _combine(previous_month.start, 6, 0),
        )

        exit_month = hospital_indicators(previous_month)
        previous = hospital_indicators(prior_month)

        assert exit_month.partition.captured == 1
        assert exit_month.bed_hours == pytest.approx(12.0)
        assert previous.partition.captured == 0
        assert previous.bed_hours is None

    def test_record_without_exit_is_outside_the_cohort_and_not_imputed(
        self, previous_month: AnalysisPeriod
    ) -> None:
        _seed_record("NO-EXIT", _at(previous_month, 10, 8), None)

        indicators = hospital_indicators(previous_month)

        assert indicators.partition.captured == 0
        assert indicators.partition.valid == 0
        assert indicators.bed_hours is None
        assert indicators.median_hours is None

    def test_temporal_metrics_ignore_reconciliation_status(
        self, previous_month: AnalysisPeriod
    ) -> None:
        statuses = [
            RECONCILIATION_STATUS_PENDING,
            RECONCILIATION_STATUS_RECONCILED,
            RECONCILIATION_STATUS_ALREADY_RECONCILED,
            RECONCILIATION_STATUS_AMBIGUOUS,
            RECONCILIATION_STATUS_CONFLICT,
        ]
        for index, status in enumerate(statuses):
            day = 10 + index
            _seed_record(
                f"STATUS-{index}",
                _at(previous_month, day, 8),
                _at(previous_month, day, 14),
                status=status,
            )

        indicators = hospital_indicators(previous_month)

        assert indicators.partition.captured == len(statuses)
        assert indicators.partition.valid == len(statuses)
        assert indicators.bed_hours == pytest.approx(30.0)


@pytest.mark.django_db
class TestEquivalentUnitsOnPage:
    """The rendered cards carry the dimensionally explicit units."""

    def test_four_six_hour_intervals_render_24_bed_hours_and_one_bed_day(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        for index in range(4):
            day = 10 + index
            _seed_record(
                f"R2-{index}",
                _at(previous_month, day, 8),
                _at(previous_month, day, 14),
            )

        response, indicators = _rendered(admin_client, page_url)

        period_days = (previous_month.end - previous_month.start).days + 1
        assert indicators.bed_hours == pytest.approx(24.0)
        assert indicators.bed_days == pytest.approx(1.0)
        assert indicators.equivalent_beds == pytest.approx(1.0 / period_days)
        assert indicators.median_hours == pytest.approx(6.0)
        assert indicators.p90_hours == pytest.approx(6.0)

        content = _visible_text(response)
        assert "24,0" in content
        assert "1,00" in content
        assert f"{period_days} dias civis" in content


@pytest.mark.django_db
class TestTemporalPartitionOnPage:
    """Seven records keep the valid/excluded partition visible."""

    def test_partition_and_coverage_are_rendered(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        for index in range(4):
            _seed_record(
                f"R3-VALID-{index}",
                _at(previous_month, 15, 8 + index),
                _at(previous_month, 15, 14 + index),
            )
        _seed_record("R3-MISSING", None, _at(previous_month, 16, 10))
        _seed_record(
            "R3-NEGATIVE", _at(previous_month, 17, 12), _at(previous_month, 17, 11)
        )
        _seed_record(
            "R3-ZERO", _at(previous_month, 18, 9), _at(previous_month, 18, 9)
        )

        response, indicators = _rendered(admin_client, page_url)

        assert indicators.partition.captured == 7
        assert indicators.partition.valid == 5
        assert indicators.partition.missing_medical_discharge == 1
        assert indicators.partition.negative_interval == 1
        assert indicators.partition.valid_percent == pytest.approx(5 / 7 * 100)
        assert indicators.bed_hours == pytest.approx(24.0)
        assert indicators.bed_days == pytest.approx(1.0)

        content = _visible_text(response)
        assert "5 de 7" in content
        assert "71,4" in content
        assert "Alta médica ausente" in content
        assert "Ordem temporal inválida" in content


@pytest.mark.django_db
class TestEmptyAndZeroStates:
    """No cohort, no valid interval and zero duration stay distinct."""

    def test_no_captured_exits_shows_the_empty_cohort_state(
        self, admin_client, page_url: str
    ) -> None:
        response, indicators = _rendered(admin_client, page_url)

        assert indicators.partition.captured == 0
        assert indicators.median_hours is None
        assert indicators.equivalent_beds is None

        content = _visible_text(response)
        assert EMPTY_COHORT_MESSAGE in content
        assert NO_VALID_INTERVALS_MESSAGE not in content
        assert ZERO_OBSERVED_MESSAGE not in content

    def test_captured_exits_without_valid_intervals_show_the_excluded_state(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        _seed_record("EMPTY-MISSING", None, _at(previous_month, 16, 10))
        _seed_record(
            "EMPTY-NEGATIVE",
            _at(previous_month, 17, 12),
            _at(previous_month, 17, 11),
        )

        response, indicators = _rendered(admin_client, page_url)

        assert indicators.partition.captured == 2
        assert indicators.partition.valid == 0
        assert indicators.partition.valid_percent == pytest.approx(0.0)
        assert indicators.median_hours is None
        assert indicators.bed_hours is None

        content = _visible_text(response)
        assert NO_VALID_INTERVALS_MESSAGE in content
        assert EMPTY_COHORT_MESSAGE not in content
        assert UNAVAILABLE_MESSAGE in content
        assert ZERO_OBSERVED_MESSAGE not in content

    def test_all_zero_durations_render_a_real_zero(
        self, admin_client, page_url: str, previous_month: AnalysisPeriod
    ) -> None:
        _seed_record(
            "REAL-ZERO", _at(previous_month, 18, 9), _at(previous_month, 18, 9)
        )

        response, indicators = _rendered(admin_client, page_url)

        assert indicators.partition.captured == 1
        assert indicators.partition.valid == 1
        assert indicators.median_hours == pytest.approx(0.0)
        assert indicators.p90_hours == pytest.approx(0.0)
        assert indicators.bed_hours == pytest.approx(0.0)
        assert indicators.bed_days == pytest.approx(0.0)
        assert indicators.equivalent_beds == pytest.approx(0.0)

        content = _visible_text(response)
        assert ZERO_OBSERVED_MESSAGE in content
        assert EMPTY_COHORT_MESSAGE not in content
        assert NO_VALID_INTERVALS_MESSAGE not in content
        assert "0,0" in content
