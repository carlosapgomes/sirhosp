"""Integration: periods, comparison, trend and discharge-page entry (PMDS-S3).

PMDS-S3 proves through PostgreSQL and the real HTTP stack that:

- the page opens on the previous complete local month and exposes the period
  form (``periodo``/``agrupamento``/``data_inicio``/``data_fim``) without
  inheriting the ``?dias=`` of the volume chart;
- every malformed request (unknown preset or grouping, missing, impossible,
  future, inverted or oversized custom dates) is an actionable 400 that runs
  no analytical query and keeps ``Cache-Control: private, no-store``;
- a custom window delimits the cohort, the current month is partial with the
  elapsed-time denominator and no misleading comparison, and ``T == 0`` at
  local midnight makes equivalent beds unavailable instead of dividing by
  zero;
- the comparison uses the preceding calendar month for the default preset and
  the same sector scope, and an absent previous scope is explicitly
  unavailable;
- the trend table carries every bucket with its counts, coverage, median,
  hospital reference, P90, bed-days and equivalent beds, while the real chart
  payload agrees with it and never carries identity;
- the compact summary on ``/painel/altas/`` uses only the S1 temporal
  projection (no ``CensusSnapshot`` attribution), keeps the existing daily
  series and links to the analysis on the same preset;
- changing filters only reads sources and keeps a bounded number of queries.

All fixtures are synthetic; the clock is frozen.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from itertools import count
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.census.models import BedStatus, CensusSnapshot
from apps.census.services import MINIMUM_CENSUS_SECTORS
from apps.discharges.models import DischargeRecord
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    Patient,
)

BAHIA = ZoneInfo("America/Bahia")
URL_NAME = "services_portal:post_medical_discharge_indicators"
CHART_URL_NAME = "services_portal:discharge_chart"
FROZEN_NOW = datetime(2025, 12, 8, 14, 30, tzinfo=BAHIA)

DISCHARGE_TABLE = DischargeRecord._meta.db_table
CENSUS_TABLE = CensusSnapshot._meta.db_table
ADMISSION_TABLE = Admission._meta.db_table
PATIENT_TABLE = Patient._meta.db_table

_SEQUENCE = count(1)


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch) -> None:
    """Freeze the request clock; individual tests may re-patch it."""
    monkeypatch.setattr(timezone, "now", lambda: FROZEN_NOW)


def _page_url() -> str:
    return reverse(URL_NAME)


def _chart_url() -> str:
    return reverse(CHART_URL_NAME)


def _visible_text(response: Any) -> str:
    return re.sub(r"\s+", " ", response.content.decode())


def _element_text(response: Any, testid: str) -> str:
    """Visible text of the element carrying ``data-testid`` (balanced tags)."""
    html = response.content.decode()
    opening = re.search(rf'<(\w+)[^>]*data-testid="{re.escape(testid)}"', html)
    assert opening is not None, f"elemento {testid} ausente"
    tag = opening.group(1)
    depth = 0
    end = len(html)
    for token in re.finditer(rf"</?{tag}\b", html[opening.start():]):
        if token.group(0).startswith("</"):
            depth -= 1
            if depth == 0:
                end = opening.start() + token.end()
                break
        else:
            depth += 1
    fragment = html[opening.start():end]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def _json_payload(response: Any, element_id: str) -> Any:
    html = response.content.decode()
    match = re.search(
        rf'<script id="{re.escape(element_id)}" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert match is not None, f"payload {element_id} ausente"
    return json.loads(match.group(1))


def _queries_touching(captured: CaptureQueriesContext, table: str) -> list[str]:
    return [query["sql"] for query in captured.captured_queries if table in query["sql"]]


def _photo(exit_at: datetime, record: str, code: str, name: str) -> None:
    """One complete historical census photograph for ``record``."""
    run = IngestionRun.objects.create(status="succeeded", intent="census_extraction")
    captured_at = exit_at - timedelta(hours=7)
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
        for index in range(MINIMUM_CENSUS_SECTORS - 1)
    ]
    rows.append(
        CensusSnapshot(
            captured_at=captured_at,
            ingestion_run=run,
            setor=name,
            setor_codigo=code,
            leito="L01",
            prontuario=record,
            nome="PACIENTE SINTETICO",
            bed_status=BedStatus.OCCUPIED,
        )
    )
    CensusSnapshot.objects.bulk_create(rows)


def _discharge(
    record: str,
    exit_at: datetime,
    *,
    hours: float = 6.0,
    code: str = "640",
    name: str = "CLINICA MEDICA",
    link: bool = True,
    missing_alta: bool = False,
) -> DischargeRecord:
    """One synthetic cohort exit, optionally with historical sector evidence."""
    admission: Admission | None = None
    if link:
        patient = Patient.objects.create(
            patient_source_key=record,
            source_system="tasy",
            name="PACIENTE SINTETICO",
        )
        admission = Admission.objects.create(
            patient=patient,
            source_system="tasy",
            source_admission_key=f"ADM-{next(_SEQUENCE):06d}",
            admission_date=exit_at - timedelta(days=5),
        )
        _photo(exit_at, record, code, name)
    return DischargeRecord.objects.create(
        prontuario=record,
        data_internacao=f"INT-{next(_SEQUENCE):06d}",
        nome="PACIENTE SINTETICO",
        leito="",
        alta_em=None if missing_alta else exit_at - timedelta(hours=hours),
        saida_em=exit_at,
        admission=admission,
        reconciliation_status=RECONCILIATION_STATUS_RECONCILED,
    )


@pytest.mark.django_db
class TestDefaultPeriodAndForm:
    """The page opens on the previous complete month with explicit dates."""

    def test_default_renders_period_form_and_previous_month(self, admin_client: Client) -> None:
        response = admin_client.get(_page_url())

        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        content = response.content.decode()
        assert 'name="periodo"' in content
        assert 'name="agrupamento"' in content
        assert 'name="data_inicio"' in content
        assert 'name="data_fim"' in content
        assert 'name="dias"' not in content
        assert content.count('value="previous_month"') >= 1

        effective = _element_text(response, "period-effective")
        assert "01/11/2025" in effective
        assert "30/11/2025" in effective
        assert "Mês anterior" in effective

    def test_default_cohort_is_the_previous_month(self, admin_client: Client) -> None:
        _discharge("FORM-NOV", _bahia(2025, 11, 10, 14), hours=6.0)
        _discharge("FORM-CUR", _bahia(2025, 12, 2, 14), hours=6.0)

        response = admin_client.get(_page_url())

        assert response.status_code == 200
        assert response.context["indicators"].partition.captured == 1
        assert response.context["indicators"].median_hours == pytest.approx(6.0)


@pytest.mark.django_db
class TestInvalidPeriodRequests:
    """Malformed filters are actionable and never reach an analytical query."""

    INVALID_REQUESTS: tuple[tuple[dict[str, str], str], ...] = (
        ({"periodo": "last_5_years"}, "Período inválido"),
        ({"periodo": ""}, "Período inválido"),
        ({"periodo": "   "}, "Período inválido"),
        ({"agrupamento": "daily"}, "Agrupamento inválido"),
        ({"agrupamento": ""}, "Agrupamento inválido"),
        ({"agrupamento": "   "}, "Agrupamento inválido"),
        ({"periodo": "custom", "data_fim": "2025-11-10"}, "Data inicial"),
        ({"periodo": "custom", "data_inicio": "2025-11-01"}, "Data final"),
        (
            {"periodo": "custom", "data_inicio": "2025-02-30", "data_fim": "2025-03-10"},
            "data inválida",
        ),
        (
            {"periodo": "custom", "data_inicio": "2025-11-01", "data_fim": "2025-12-09"},
            "futuro",
        ),
        (
            {"periodo": "custom", "data_inicio": "2025-11-10", "data_fim": "2025-11-01"},
            "anterior ou igual",
        ),
        (
            {"periodo": "custom", "data_inicio": "2024-01-01", "data_fim": "2025-01-01"},
            "366",
        ),
    )

    @pytest.mark.parametrize(("params", "expected_message"), INVALID_REQUESTS)
    def test_invalid_request_is_an_actionable_400_without_analytical_query(
        self,
        admin_client: Client,
        params: dict[str, str],
        expected_message: str,
    ) -> None:
        _discharge("INVALID-SEED", _bahia(2025, 11, 10, 14), hours=6.0)

        with CaptureQueriesContext(connection) as captured:
            response = admin_client.get(_page_url(), params)

        assert response.status_code == 400
        assert response["Cache-Control"] == "private, no-store"
        assert expected_message in _element_text(response, "period-error")
        assert _queries_touching(captured, DISCHARGE_TABLE) == []
        # Only the shell census-freshness badge may touch a census photograph;
        # no cohort attribution query (bed_status/prontuario/setor_codigo).
        assert [
            sql
            for sql in _queries_touching(captured, CENSUS_TABLE)
            if "bed_status" in sql or "prontuario" in sql or "setor_codigo" in sql
        ] == []

    def test_error_keeps_the_submitted_custom_dates_visible(
        self, admin_client: Client
    ) -> None:
        response = admin_client.get(
            _page_url(),
            {"periodo": "custom", "data_inicio": "2025-11-10", "data_fim": "2025-11-01"},
        )

        content = response.content.decode()
        assert 'value="2025-11-10"' in content
        assert 'value="2025-11-01"' in content


@pytest.mark.django_db
class TestCustomPeriod:
    """A custom window bounds one cohort and shows its explicit dates."""

    def test_custom_window_limits_the_cohort(self, admin_client: Client) -> None:
        _discharge("CUS-BEFORE", _bahia(2025, 11, 4, 12), hours=6.0)
        _discharge("CUS-INSIDE", _bahia(2025, 11, 6, 12), hours=8.0)
        _discharge("CUS-AFTER", _bahia(2025, 11, 12, 12), hours=10.0)

        response = admin_client.get(
            _page_url(),
            {
                "periodo": "custom",
                "agrupamento": "weekly",
                "data_inicio": "2025-11-05",
                "data_fim": "2025-11-11",
            },
        )

        assert response.status_code == 200
        indicators = response.context["indicators"]
        assert indicators.partition.captured == 1
        assert indicators.median_hours == pytest.approx(8.0)
        effective = _element_text(response, "period-effective")
        assert "05/11/2025" in effective
        assert "11/11/2025" in effective
        assert "Semanal" in effective

    def test_custom_window_including_today_is_partial(self, admin_client: Client) -> None:
        _discharge("CUS-TODAY", _bahia(2025, 12, 8, 9), hours=6.0)

        response = admin_client.get(
            _page_url(),
            {
                "periodo": "custom",
                "data_inicio": "2025-12-01",
                "data_fim": "2025-12-08",
            },
        )

        assert response.status_code == 200
        indicators = response.context["indicators"]
        assert indicators.period.is_partial is True
        assert indicators.period.effective_days == pytest.approx(7 + 14.5 / 24)
        assert "parcial" in _element_text(response, "period-effective").lower()
        assert response.context["selected_comparison"] is None
        assert "parcial" in _element_text(response, "comparison-card").lower()


@pytest.mark.django_db
class TestCurrentMonthPartial:
    """The current month caps the cohort at ``as_of`` and hides deltas."""

    def test_current_month_uses_the_elapsed_denominator(self, admin_client: Client) -> None:
        _discharge("CUR-EXIT", _bahia(2025, 12, 1, 10), hours=12.0)
        _discharge("CUR-LATEST", _bahia(2025, 12, 8, 15), hours=6.0)

        response = admin_client.get(_page_url(), {"periodo": "current_month"})

        assert response.status_code == 200
        indicators = response.context["indicators"]
        assert indicators.partition.captured == 1
        elapsed_days = 7 + 14.5 / 24
        assert indicators.period.effective_days == pytest.approx(elapsed_days)
        assert indicators.equivalent_beds == pytest.approx(0.5 / elapsed_days)
        assert response.context["selected_comparison"] is None

    def test_local_midnight_keeps_equivalent_beds_unavailable(
        self, admin_client: Client, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            timezone, "now", lambda: datetime(2025, 12, 1, 0, 0, tzinfo=BAHIA)
        )

        response = admin_client.get(_page_url(), {"periodo": "current_month"})

        assert response.status_code == 200
        indicators = response.context["indicators"]
        assert indicators.period.effective_days == 0.0
        assert indicators.equivalent_beds is None
        assert "Indisponível" in _visible_text(response)


@pytest.mark.django_db
class TestPartialBucketMarker:
    """The frozen instant marks the last bucket, not only the date clipping."""

    def test_current_week_ending_today_is_marked_partial(
        self, admin_client: Client, monkeypatch
    ) -> None:
        monkeypatch.setattr(timezone, "now", lambda: _bahia(2025, 12, 7, 15, 0))

        response = admin_client.get(
            _page_url(), {"periodo": "current_month", "agrupamento": "weekly"}
        )

        assert response.status_code == 200
        trend = response.context["trend"]
        assert len(trend.buckets) == 1
        bucket = trend.buckets[0]
        assert bucket.start.isoformat() == "2025-12-01"
        assert bucket.end.isoformat() == "2025-12-07"
        assert bucket.is_partial_edge is True
        assert bucket.effective_days == pytest.approx(6 + 15.0 / 24)
        assert "parcial" in _element_text(response, "trend-table").lower()
        payload = _json_payload(response, "trend-data")
        assert payload["selected_median"] == [bucket.median_hours]

    def test_current_month_last_day_is_marked_partial_in_monthly_grouping(
        self, admin_client: Client, monkeypatch
    ) -> None:
        monkeypatch.setattr(timezone, "now", lambda: _bahia(2025, 11, 30, 10, 0))

        response = admin_client.get(
            _page_url(), {"periodo": "current_month", "agrupamento": "monthly"}
        )

        assert response.status_code == 200
        trend = response.context["trend"]
        assert len(trend.buckets) == 1
        bucket = trend.buckets[0]
        assert bucket.start.isoformat() == "2025-11-01"
        assert bucket.end.isoformat() == "2025-11-30"
        assert bucket.is_partial_edge is True
        assert bucket.effective_days == pytest.approx(29 + 10.0 / 24)
        assert "parcial" in _element_text(response, "trend-table").lower()
        payload = _json_payload(response, "trend-data")
        assert payload["selected_median"] == [bucket.median_hours]

    def test_complete_month_has_no_partial_bucket_marker(
        self, admin_client: Client
    ) -> None:
        response = admin_client.get(_page_url(), {"agrupamento": "monthly"})

        assert response.status_code == 200
        trend = response.context["trend"]
        assert [bucket.is_partial_edge for bucket in trend.buckets] == [False]
        assert trend.buckets[0].effective_days == pytest.approx(30.0)
        assert "parcial" not in _element_text(response, "trend-table").lower()


@pytest.mark.django_db
class TestComparisonAvailability:
    """The comparison keeps the same scope and reports absence explicitly."""

    def test_previous_month_comparison_uses_the_preceding_civil_month(
        self, admin_client: Client
    ) -> None:
        _discharge(
            "CMP-NOV", _bahia(2025, 11, 4, 10), hours=6.0, code="640"
        )
        _discharge(
            "CMP-OCT", _bahia(2025, 10, 8, 10), hours=10.0, code="640"
        )
        _discharge(
            "CMP-OCT-OTHER", _bahia(2025, 10, 9, 10), hours=30.0, code="641"
        )

        response = admin_client.get(
            _page_url(), {"setor": "sector:640", "agrupamento": "weekly"}
        )

        assert response.status_code == 200
        comparison = response.context["selected_comparison"]
        assert comparison is not None
        assert comparison.window.start.isoformat() == "2025-10-01"
        assert comparison.window.end.isoformat() == "2025-10-31"
        assert comparison.captured == 1
        assert comparison.median_hours == pytest.approx(10.0)
        assert comparison.delta_hours == pytest.approx(-4.0)

        card = _element_text(response, "comparison-card")
        assert "01/10/2025" in card
        assert "31/10/2025" in card
        assert "10,0" in card

    def test_previous_scope_absent_is_explicitly_unavailable(
        self, admin_client: Client
    ) -> None:
        _discharge("CMP2-NOV", _bahia(2025, 11, 4, 10), hours=6.0, code="640")
        _discharge("CMP2-OCT", _bahia(2025, 10, 8, 10), hours=10.0, code="641")

        response = admin_client.get(_page_url(), {"setor": "sector:640"})

        assert response.status_code == 200
        comparison = response.context["selected_comparison"]
        assert comparison is not None
        assert comparison.has_records is False
        assert comparison.median_hours is None
        assert comparison.delta_hours is None
        card = _element_text(response, "comparison-card")
        assert "Indisponível para comparação" in card
        assert "Variação" not in card


@pytest.mark.django_db
class TestSectorErrorRetainsPeriod:
    """An unknown sector keeps the selected period in its clear-filter action."""

    def test_unknown_sector_offers_a_clear_link_retaining_the_period(
        self, admin_client: Client
    ) -> None:
        _discharge("SEC-NOV", _bahia(2025, 11, 6, 12), hours=8.0, code="640")

        response = admin_client.get(
            _page_url(),
            {
                "periodo": "custom",
                "data_inicio": "2025-11-05",
                "data_fim": "2025-11-11",
                "setor": "sector:999",
            },
        )

        assert response.status_code == 400
        assert response["Cache-Control"] == "private, no-store"
        assert "não existe" in _element_text(response, "sector-error")
        html = response.content.decode()
        match = re.search(r'data-testid="clear-sector"[^>]*href="([^"]+)"', html)
        if match is None:
            match = re.search(r'href="([^"]*)"[^>]*data-testid="clear-sector"', html)
        assert match is not None
        clear_href = match.group(1).replace("&amp;", "&")
        assert "periodo=custom" in clear_href
        assert "data_inicio=2025-11-05" in clear_href
        assert "data_fim=2025-11-11" in clear_href
        assert "setor=" not in clear_href

    def test_valid_sector_keeps_the_selected_period_in_its_forms(
        self, admin_client: Client
    ) -> None:
        _discharge("SEC-OK", _bahia(2025, 11, 6, 12), hours=8.0, code="640")

        response = admin_client.get(
            _page_url(),
            {
                "periodo": "custom",
                "data_inicio": "2025-11-05",
                "data_fim": "2025-11-11",
                "setor": "sector:640",
            },
        )

        assert response.status_code == 200
        assert response.context["selected_row"].code == "640"
        html = response.content.decode()
        assert 'name="data_inicio"' in html
        assert 'value="2025-11-05"' in html
        # The period form preserves the selected sector.
        assert 'name="setor" value="sector:640"' in html


@pytest.mark.django_db
class TestTrendSurface:
    """Every bucket reaches the accessible table and the real chart payload."""

    def test_weekly_buckets_keep_empty_weeks_and_agree_with_the_payload(
        self, admin_client: Client
    ) -> None:
        _discharge("TRD-A", _bahia(2025, 11, 4, 10), hours=6.0, code="640")
        _discharge("TRD-B", _bahia(2025, 11, 5, 10), hours=18.0, code="641")

        response = admin_client.get(_page_url(), {"agrupamento": "weekly"})

        assert response.status_code == 200
        trend = response.context["trend"]
        assert len(trend.buckets) == 5
        assert trend.buckets[0].median_hours is None
        assert trend.buckets[1].median_hours == pytest.approx(12.0)
        assert trend.buckets[1].hospital_median_hours == pytest.approx(12.0)
        assert trend.reference_visible is False

        table = _element_text(response, "trend-table")
        assert "01/11/2025 a 02/11/2025" in table
        assert "03/11/2025 a 09/11/2025" in table
        assert "parcial" in table.lower()

        payload = _json_payload(response, "trend-data")
        assert payload["labels"] == [bucket.label for bucket in trend.buckets]
        assert payload["selected_median"] == [
            bucket.median_hours for bucket in trend.buckets
        ]
        assert payload["hospital_median"] == []
        assert payload["captured"] == [bucket.captured for bucket in trend.buckets]

    def test_selected_sector_keeps_the_hospital_reference_column(
        self, admin_client: Client
    ) -> None:
        _discharge("TRD-S1", _bahia(2025, 11, 4, 10), hours=2.0, code="640")
        _discharge("TRD-S2", _bahia(2025, 11, 5, 10), hours=4.0, code="640")
        _discharge("TRD-S3", _bahia(2025, 11, 6, 10), hours=100.0, code="641")

        response = admin_client.get(
            _page_url(), {"agrupamento": "monthly", "setor": "sector:640"}
        )

        assert response.status_code == 200
        trend = response.context["trend"]
        bucket = trend.buckets[0]
        assert trend.reference_visible is True
        assert bucket.median_hours == pytest.approx(3.0)
        assert bucket.hospital_median_hours == pytest.approx(4.0)

        table = _element_text(response, "trend-table")
        assert "Mediana hospitalar" in table
        assert "3,0" in table
        assert "4,0" in table
        payload = _json_payload(response, "trend-data")
        assert payload["reference_visible"] is True
        assert payload["hospital_median"] == pytest.approx([4.0])

    def test_chart_and_table_carry_no_identity(self, admin_client: Client) -> None:
        _discharge("PRIV-PRT", _bahia(2025, 11, 4, 10), hours=6.0, code="640")

        response = admin_client.get(_page_url(), {"setor": "__unknown__"})

        assert response.status_code == 200
        html = response.content.decode()
        payload = json.dumps(_json_payload(response, "trend-data"))
        for secret in ("PRIV-PRT", "PACIENTE SINTETICO", "INT-PRIV-PRT"):
            assert secret not in html
            assert secret not in payload
        assert "discharge_id" not in payload

    def test_real_chart_canvas_and_script_are_rendered(self, admin_client: Client) -> None:
        _discharge("TRD-CHART", _bahia(2025, 11, 4, 10), hours=6.0)

        response = admin_client.get(_page_url())

        assert response.status_code == 200
        html = response.content.decode()
        assert 'id="trend-chart"' in html
        assert "chart.umd.min.js" in html
        assert 'id="trend-data"' in html


@pytest.mark.django_db
class TestReadOnlyAndBoundedQueries:
    """Filter changes only read, and the query count does not grow with rows."""

    def test_no_source_is_written_when_filters_change(self, admin_client: Client) -> None:
        _discharge("RO-1", _bahia(2025, 11, 4, 10), hours=6.0, code="640")
        before = {
            "discharges": DischargeRecord.objects.count(),
            "patients": Patient.objects.count(),
            "admissions": Admission.objects.count(),
            "snapshots": CensusSnapshot.objects.count(),
            "runs": IngestionRun.objects.count(),
        }

        for params in (
            {},
            {"periodo": "current_month"},
            {"periodo": "last_90_days", "agrupamento": "monthly"},
            {"periodo": "custom", "data_inicio": "2025-11-01", "data_fim": "2025-11-30"},
            {"setor": "sector:640"},
            {"setor": "__unknown__"},
        ):
            response = admin_client.get(_page_url(), params)
            assert response.status_code == 200

        assert before == {
            "discharges": DischargeRecord.objects.count(),
            "patients": Patient.objects.count(),
            "admissions": Admission.objects.count(),
            "snapshots": CensusSnapshot.objects.count(),
            "runs": IngestionRun.objects.count(),
        }

    def test_query_count_does_not_grow_with_the_cohort(self, admin_client: Client) -> None:
        _discharge("BQ-SMALL", _bahia(2025, 11, 4, 10), hours=6.0, code="640")
        with CaptureQueriesContext(connection) as small:
            small_response = admin_client.get(_page_url())
        assert small_response.status_code == 200

        for index in range(99):
            _discharge(
                f"BQ-LARGE-{index}",
                _bahia(2025, 11, 5 + index % 20, 10),
                hours=6.0,
                code="640",
            )
        with CaptureQueriesContext(connection) as large:
            large_response = admin_client.get(_page_url())
        assert large_response.status_code == 200

        assert large_response.context["indicators"].partition.captured == 100
        print(
            "PMDS-S3 page queries:",
            f"1={len(small.captured_queries)}",
            f"100={len(large.captured_queries)}",
        )
        assert len(small.captured_queries) == len(large.captured_queries)
        # One cohort statement plus one batch attribution statement.
        assert len(_queries_touching(large, DISCHARGE_TABLE)) == 2

    def test_partial_period_runs_only_the_cohort_and_attribution_statements(
        self, admin_client: Client
    ) -> None:
        _discharge("BQ-PARTIAL", _bahia(2025, 12, 1, 10), hours=6.0)

        with CaptureQueriesContext(connection) as captured:
            response = admin_client.get(_page_url(), {"periodo": "current_month"})

        assert response.status_code == 200
        assert response.context["selected_comparison"] is None
        assert len(_queries_touching(captured, DISCHARGE_TABLE)) == 1


@pytest.mark.django_db
class TestDischargePageSummary:
    """The compact summary on /painel/altas/ is temporal-only and navigable."""

    def test_summary_shows_previous_month_and_links_to_the_same_preset(
        self, admin_client: Client
    ) -> None:
        _discharge("SUM-NOV-1", _bahia(2025, 11, 4, 14), hours=6.0)
        _discharge("SUM-NOV-2", _bahia(2025, 11, 5, 14), hours=10.0)
        _discharge("SUM-NOV-MISSING", _bahia(2025, 11, 6, 14), missing_alta=True)

        response = admin_client.get(_chart_url())

        assert response.status_code == 200
        summary = _element_text(response, "discharge-summary")
        assert "01/11/2025" in summary
        assert "30/11/2025" in summary
        assert "8,0" in summary
        assert "2 de 3" in summary

        html = response.content.decode()
        match = re.search(r'data-testid="discharge-summary-link"[^>]*href="([^"]+)"', html)
        if match is None:
            match = re.search(r'href="([^"]+)"[^>]*data-testid="discharge-summary-link"', html)
        assert match is not None
        href = match.group(1).replace("&amp;", "&")
        assert href.startswith(_page_url())
        assert "periodo=previous_month" in href
        assert "dias=" not in href
        assert "setor=" not in href

    def test_summary_never_runs_census_attribution(
        self, admin_client: Client, monkeypatch
    ) -> None:
        _discharge("SUM-PRIV", _bahia(2025, 11, 4, 14), hours=6.0, code="640")

        def _forbidden(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("a página de altas não deve resolver setor histórico")

        monkeypatch.setattr("apps.services_portal.views.sector_projection", _forbidden)
        monkeypatch.setattr(
            "apps.services_portal.views.load_attributed_exits", _forbidden
        )

        with CaptureQueriesContext(connection) as captured:
            response = admin_client.get(_chart_url())

        assert response.status_code == 200
        attribution_queries = [
            query["sql"]
            for query in captured.captured_queries
            if "bed_status" in query["sql"] or "prontuario" in query["sql"]
        ]
        assert attribution_queries == []
        assert _queries_touching(captured, ADMISSION_TABLE) == []
        assert _queries_touching(captured, PATIENT_TABLE) == []
        assert all(
            "WITH cohort AS" not in query["sql"]
            for query in captured.captured_queries
        )
        # Only the shell census-freshness badge may read a census photograph;
        # the summary itself is one extra temporal projection of saida_em.
        census_queries = _queries_touching(captured, CENSUS_TABLE)
        assert len(census_queries) <= 1
        assert all("MAX(" in sql for sql in census_queries)
        # Daily series + hourly analysis + the previous-month summary.
        assert len(_queries_touching(captured, DISCHARGE_TABLE)) == 3

    def test_existing_series_and_dias_filter_are_unchanged(
        self, admin_client: Client
    ) -> None:
        _discharge("SUM-SERIES", _bahia(2025, 11, 4, 14), hours=6.0)

        default_response = admin_client.get(_chart_url())
        narrow_response = admin_client.get(_chart_url(), {"dias": "30"})

        assert default_response.status_code == 200
        assert narrow_response.status_code == 200
        assert len(default_response.context["chart_data"]["labels"]) == 90
        assert len(narrow_response.context["chart_data"]["labels"]) == 30
        assert "SMA 7 dias" in narrow_response.content.decode()
        narrow_summary = _element_text(narrow_response, "discharge-summary")
        assert "01/11/2025" in narrow_summary
        html = narrow_response.content.decode()
        match = re.search(r'data-testid="discharge-summary-link"[^>]*href="([^"]+)"', html)
        if match is None:
            match = re.search(r'href="([^"]+)"[^>]*data-testid="discharge-summary-link"', html)
        assert match is not None
        assert "dias=" not in match.group(1)
