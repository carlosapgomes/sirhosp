"""DSBS-S2 integration tests: substituted days are materialized and persisted.

- R2: the ``boundary_opening_substituted`` / ``boundary_closing_substituted``
  codes persist as strings in the existing ``quality_warnings_json`` list and
  the structured detail (boundary, run, gap with one decimal) persists in the
  additive ``boundary_substitutions_json`` field; re-materialization of the
  same sources is a no-op (the dedicated field never forces a revision).
- R3: both ``--date`` and ``--finalize`` materialize a substituted day inside
  the cap; beyond the cap the structured refusal is kept; cap ``0`` keeps the
  original fail-closed behavior; an invalid cap (>= 12) is refused before any
  date is processed.
- R4: a day refused before the change is never reopened automatically; it only
  closes on an explicit re-execution.

All data is synthetic; no real patient data, no production access, no backfill.
"""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from apps.census.models import CapacityCatalogVersion
from apps.statistics_reports.models import (
    DailyStatisticsReport,
    DailyStatisticsReportStatus,
)
from tests.integration.test_daily_statistics_materialization import (
    ACTIVATION,
    DAY,
    NEXT_DAY,
    PREVIOUS_DAY,
    _accepted_census,
    _bahia,
    _base_lines,
    _build_catalog,
    _closing_lines,
)

_COMMAND_MODULE = (
    "apps.statistics_reports.management.commands.materialize_daily_statistics"
)
CAP_VAR = "STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS"


@pytest.fixture
def catalog(db) -> CapacityCatalogVersion:
    """Synthetic historical catalog of the shared DSRS-S2 fixtures."""
    return _build_catalog(
        effective_from=date(2026, 1, 1),
        algorithm_version="occupancy-v5",
        source_reference="synthetic DSBS-S2 catalog",
        source_sha256="f" * 64,
    )


def _substituted_closing_day(catalog: CapacityCatalogVersion) -> int:
    """Real opening and a same-day substituted closing (14:41, gap 5.3h)."""
    _accepted_census(
        catalog=catalog,
        started_at=_bahia(PREVIOUS_DAY, 23, 30),
        finished_at=_bahia(DAY, 0, 30),
        lines=_base_lines(),
    )
    substitute = _accepted_census(
        catalog=catalog,
        started_at=_bahia(DAY, 14, 10),
        finished_at=_bahia(DAY, 14, 41),
        lines=_base_lines() + _closing_lines(),
    )
    return substitute.pk


def _substituted_opening_day(catalog: CapacityCatalogVersion) -> int:
    """Substituted opening (05:00, gap 2.0h) and a real closing."""
    substitute = _accepted_census(
        catalog=catalog,
        started_at=_bahia(DAY, 4, 30),
        finished_at=_bahia(DAY, 5, 0),
        lines=_base_lines(),
    )
    _accepted_census(
        catalog=catalog,
        started_at=_bahia(DAY, 21, 0),
        finished_at=_bahia(DAY, 21, 30),
        lines=_base_lines() + _closing_lines(),
    )
    return substitute.pk


@pytest.mark.django_db
class TestSubstitutedClosingMaterialization:
    """R2/R3: ``--date`` publishes the substituted closing with its detail."""

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    def test_date_materializes_substituted_closing_with_detail(
        self, catalog
    ):
        substitute_pk = _substituted_closing_day(catalog)

        call_command("materialize_daily_statistics", "--date", DAY.isoformat())

        report = DailyStatisticsReport.objects.get(local_date=DAY)
        assert report.status == DailyStatisticsReportStatus.READY
        assert report.closing_run_id == substitute_pk
        assert report.quality_warnings_json[0] == (
            "boundary_closing_substituted"
        )
        assert "boundary_closing_substituted" in (
            report.quality_warnings_json
        )
        assert all(
            isinstance(code, str) for code in report.quality_warnings_json
        )
        assert report.boundary_substitutions_json == [
            {
                "boundary": "closing",
                "run_id": substitute_pk,
                "gap_hours": 5.3,
            }
        ]

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    def test_rematerialization_of_the_same_sources_is_a_noop(
        self, catalog
    ):
        _substituted_closing_day(catalog)
        call_command("materialize_daily_statistics", "--date", DAY.isoformat())
        report = DailyStatisticsReport.objects.get(local_date=DAY)

        call_command("materialize_daily_statistics", "--date", DAY.isoformat())

        assert DailyStatisticsReport.objects.filter(local_date=DAY).count() == 1
        refreshed = DailyStatisticsReport.objects.get(local_date=DAY)
        assert refreshed.pk == report.pk
        assert refreshed.revision == report.revision == 1
        assert refreshed.boundary_substitutions_json == (
            report.boundary_substitutions_json
        )

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    @override_settings(**{CAP_VAR: 0})
    def test_cap_zero_keeps_the_original_fail_closed_behavior(
        self, catalog
    ):
        _substituted_closing_day(catalog)

        with pytest.raises(
            CommandError, match="missing_accepted_closing_census"
        ):
            call_command(
                "materialize_daily_statistics", "--date", DAY.isoformat()
            )

        assert DailyStatisticsReport.objects.count() == 0

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    @override_settings(**{CAP_VAR: 12})
    def test_cap_at_twelve_is_refused_before_materializing(self, catalog):
        _substituted_closing_day(catalog)

        with pytest.raises(CommandError, match=CAP_VAR):
            call_command(
                "materialize_daily_statistics", "--date", DAY.isoformat()
            )

        assert DailyStatisticsReport.objects.count() == 0

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    def test_beyond_the_cap_keeps_the_structured_refusal(self, catalog):
        _accepted_census(
            catalog=catalog,
            started_at=_bahia(PREVIOUS_DAY, 23, 30),
            finished_at=_bahia(DAY, 0, 30),
            lines=_base_lines(),
        )
        # 13:00 is 7h from the 20:00 edge, beyond the default cap of 6.
        _accepted_census(
            catalog=catalog,
            started_at=_bahia(DAY, 12, 30),
            finished_at=_bahia(DAY, 13, 0),
            lines=_base_lines() + _closing_lines(),
        )

        with pytest.raises(
            CommandError, match="missing_accepted_closing_census"
        ):
            call_command(
                "materialize_daily_statistics", "--date", DAY.isoformat()
            )

        assert DailyStatisticsReport.objects.count() == 0


@pytest.mark.django_db
class TestSubstitutedOpeningFinalize:
    """R3: ``--finalize`` materializes the substituted opening in its window."""

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    def test_finalize_materializes_substituted_opening(self, catalog):
        substitute_pk = _substituted_opening_day(catalog)

        with patch(f"{_COMMAND_MODULE}._bahia_today", return_value=NEXT_DAY):
            call_command("materialize_daily_statistics", "--finalize")

        report = DailyStatisticsReport.objects.get(local_date=DAY)
        assert report.status == DailyStatisticsReportStatus.READY
        assert report.opening_run_id == substitute_pk
        assert "boundary_opening_substituted" in (
            report.quality_warnings_json
        )
        assert report.boundary_substitutions_json == [
            {
                "boundary": "opening",
                "run_id": substitute_pk,
                "gap_hours": 2.0,
            }
        ]

    @override_settings(STATISTICS_ACTIVATION_DATE=ACTIVATION)
    @override_settings(**{CAP_VAR: 12})
    def test_finalize_with_cap_at_twelve_refuses_before_any_date(
        self, catalog
    ):
        _substituted_opening_day(catalog)

        with patch(f"{_COMMAND_MODULE}._bahia_today", return_value=NEXT_DAY):
            with pytest.raises(CommandError, match=CAP_VAR):
                call_command("materialize_daily_statistics", "--finalize")

        assert DailyStatisticsReport.objects.count() == 0


@pytest.mark.django_db
class TestNoAutomaticBackfill:
    """R4: a refused day only closes on an explicit re-execution."""

    @override_settings(STATISTICS_ACTIVATION_DATE=DAY)
    @override_settings(STATISTICS_FINALIZATION_LOOKBACK_DAYS=7)
    @override_settings(**{CAP_VAR: 0})
    def test_refused_day_outside_the_finalize_window_stays_without_report(
        self, catalog
    ):
        _substituted_closing_day(catalog)
        # First, a refused attempt: with substitution disabled the day is
        # incomplete and nothing is published.
        with pytest.raises(
            CommandError, match="missing_accepted_closing_census"
        ):
            call_command(
                "materialize_daily_statistics", "--date", DAY.isoformat()
            )
        assert not DailyStatisticsReport.objects.filter(
            local_date=DAY
        ).exists()
        # Ten days later the automatic window no longer covers DAY, and no
        # sweep in any other path reopens it by itself.
        with patch(
            f"{_COMMAND_MODULE}._bahia_today",
            return_value=DAY + timedelta(days=10),
        ):
            call_command("materialize_daily_statistics", "--finalize")

        assert not DailyStatisticsReport.objects.filter(
            local_date=DAY
        ).exists()

        # Only an explicit re-execution (with substitution enabled again)
        # closes it.
        with override_settings(**{CAP_VAR: 6}):
            call_command(
                "materialize_daily_statistics", "--date", DAY.isoformat()
            )

        assert DailyStatisticsReport.objects.filter(
            local_date=DAY, status=DailyStatisticsReportStatus.READY
        ).exists()
