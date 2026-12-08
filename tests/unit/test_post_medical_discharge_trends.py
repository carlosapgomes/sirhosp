"""Unit: weekly/monthly median trend and period comparison (PMDS-S3).

PMDS-S3 R3/R4 pure layer: buckets aligned to Monday or to civil months,
intersected with the selected window and marked on partial edges, individual
linear quantiles per bucket, ``H``/``D``/``L`` with the bucket's effective
``T``, an independent hospital reference median, and an explicit unavailable
comparison when the preceding window has no records for the same scope.

Empty buckets keep ``None`` quantiles (never a fake zero); a bucket whose valid
intervals are all zero shows a real zero. Every fixture is synthetic.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.discharges.indicators import AnalysisPeriod, ExitObservation
from apps.discharges.periods import (
    GROUPING_MONTHLY,
    GROUPING_WEEKLY,
    PRESET_CURRENT_MONTH,
    PRESET_CUSTOM,
    PRESET_LAST_12_MONTHS,
    PRESET_PREVIOUS_MONTH,
    PeriodSelection,
    comparison_window,
    parse_period_selection,
)
from apps.discharges.sector_indicators import (
    REASON_IDENTIFIED,
    REASON_LINK_INCONSISTENT,
    REASON_MISSING_CODE,
    UNKNOWN_SECTOR_KEY,
    AttributedExit,
    SectorProjection,
    build_sector_projection,
    resolve_sector_selection,
    sector_selector_value,
)
from apps.discharges.trends import (
    build_scope_comparison,
    build_trend,
    trend_chart_data,
)

BAHIA = ZoneInfo("America/Bahia")


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


def _selection(
    preset: str,
    grouping: str,
    as_of: datetime,
    **extra: str,
) -> PeriodSelection:
    params = {"periodo": preset, "agrupamento": grouping}
    params.update(extra)
    return parse_period_selection(params, as_of)


def _exit(
    exit_at: datetime,
    *,
    hours: float = 6.0,
    alta_em: datetime | None = None,
    code: str | None = "640",
    name: str | None = "CLINICA MEDICA",
    reason: str = REASON_IDENTIFIED,
) -> AttributedExit:
    """One attributed cohort exit with an explicit local exit instant."""
    observed = exit_at - timedelta(hours=7)
    return AttributedExit(
        observation=ExitObservation(
            alta_em=exit_at - timedelta(hours=hours) if alta_em is None else alta_em,
            saida_em=exit_at,
        ),
        reason=reason,
        sector_code=code,
        sector_name=name,
        observed_at=observed,
    )


def _november_projection(exits: list[AttributedExit]) -> SectorProjection:
    period = AnalysisPeriod(start=date(2025, 11, 1), end=date(2025, 11, 30))
    return build_sector_projection(period, _within(period, exits))


def _within(
    period: AnalysisPeriod, exits: list[AttributedExit]
) -> list[AttributedExit]:
    """Cohort selection by exit instant, mirroring the read path."""
    return [
        exit
        for exit in exits
        if period.start_at <= exit.observation.saida_em < period.end_at
    ]


NOVEMBER_AS_OF = _bahia(2025, 12, 8, 12, 0)


class TestWeeklyBuckets:
    """Weeks start on Monday and are intersected with the selected window."""

    def test_buckets_align_to_monday_and_mark_the_partial_first_week(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        projection = _november_projection([])

        trend = build_trend(selection, [], projection.hospital_row)

        assert [(b.start, b.end) for b in trend.buckets] == [
            (date(2025, 11, 1), date(2025, 11, 2)),
            (date(2025, 11, 3), date(2025, 11, 9)),
            (date(2025, 11, 10), date(2025, 11, 16)),
            (date(2025, 11, 17), date(2025, 11, 23)),
            (date(2025, 11, 24), date(2025, 11, 30)),
        ]
        assert trend.buckets[0].is_partial_edge is True
        assert [b.is_partial_edge for b in trend.buckets[1:]] == [False] * 4

    def test_every_bucket_is_preserved_without_data(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        projection = _november_projection([])

        trend = build_trend(selection, [], projection.hospital_row)

        assert len(trend.buckets) == 5
        for bucket in trend.buckets:
            assert bucket.captured == 0
            assert bucket.valid == 0
            assert bucket.median_hours is None
            assert bucket.p90_hours is None
            assert bucket.bed_hours is None
            assert bucket.bed_days is None
            assert bucket.equivalent_beds is None
            assert bucket.hospital_median_hours is None
        assert trend.has_valid_bucket is False

    def test_exit_belongs_to_the_week_of_its_local_exit_date(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        exits = [
            _exit(_bahia(2025, 11, 1, 23, 55), hours=2.0),
            _exit(_bahia(2025, 11, 3, 0, 5), hours=4.0),
        ]
        projection = _november_projection(exits)

        trend = build_trend(selection, exits, projection.hospital_row)

        assert trend.buckets[0].captured == 1
        assert trend.buckets[0].median_hours == pytest.approx(2.0)
        assert trend.buckets[1].captured == 1
        assert trend.buckets[1].median_hours == pytest.approx(4.0)
        assert trend.buckets[2].median_hours is None


class TestMonthlyBuckets:
    """Monthly grouping keeps whole civil months except on window edges."""

    def test_twelve_complete_months_produce_twelve_full_buckets(self) -> None:
        selection = _selection(
            PRESET_LAST_12_MONTHS, GROUPING_MONTHLY, _bahia(2025, 12, 8, 22, 45)
        )
        projection = _november_projection([])

        trend = build_trend(selection, [], projection.hospital_row)

        assert len(trend.buckets) == 12
        assert trend.buckets[0].start == date(2024, 12, 1)
        assert trend.buckets[0].end == date(2024, 12, 31)
        assert trend.buckets[0].label == "12/2024"
        assert trend.buckets[-1].start == date(2025, 11, 1)
        assert trend.buckets[-1].end == date(2025, 11, 30)
        assert trend.buckets[-1].label == "11/2025"
        assert all(bucket.is_partial_edge is False for bucket in trend.buckets)

    def test_custom_edges_mark_partial_months(self) -> None:
        selection = _selection(
            PRESET_CUSTOM,
            GROUPING_MONTHLY,
            _bahia(2025, 12, 20),
            data_inicio="2025-11-05",
            data_fim="2025-12-10",
        )
        projection = _november_projection([])

        trend = build_trend(selection, [], projection.hospital_row)

        assert [(b.start, b.end) for b in trend.buckets] == [
            (date(2025, 11, 5), date(2025, 11, 30)),
            (date(2025, 12, 1), date(2025, 12, 10)),
        ]
        assert [b.is_partial_edge for b in trend.buckets] == [True, True]


class TestSectorAndHospitalReferences:
    """The selected scope and the hospital reference stay independent."""

    def _scene(self) -> tuple[list[AttributedExit], SectorProjection]:
        exits = [
            _exit(_bahia(2025, 11, 4, 10), hours=2.0, code="640"),
            _exit(_bahia(2025, 11, 5, 10), hours=4.0, code="640"),
            _exit(_bahia(2025, 11, 6, 10), hours=100.0, code="641"),
        ]
        return exits, _november_projection(exits)

    def test_filtered_bucket_keeps_the_independent_hospital_median(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF)
        exits, projection = self._scene()
        selected = resolve_sector_selection(projection, sector_selector_value("640"))

        trend = build_trend(selection, exits, selected)

        bucket = trend.buckets[0]
        assert trend.reference_visible is True
        assert bucket.captured == 2
        assert bucket.valid == 2
        assert bucket.median_hours == pytest.approx(3.0)
        assert bucket.p90_hours == pytest.approx(3.8)
        assert bucket.bed_hours == pytest.approx(6.0)
        assert bucket.bed_days == pytest.approx(0.25)
        assert bucket.equivalent_beds == pytest.approx(0.25 / 30.0)
        # Median of the three individual durations, not the mean of medians.
        assert bucket.hospital_median_hours == pytest.approx(4.0)

    def test_hospital_scope_has_no_duplicated_reference_column(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF)
        exits, projection = self._scene()

        trend = build_trend(selection, exits, projection.hospital_row)

        bucket = trend.buckets[0]
        assert trend.reference_visible is False
        assert bucket.captured == 3
        assert bucket.median_hours == pytest.approx(4.0)
        assert bucket.hospital_median_hours == pytest.approx(4.0)

    def test_unknown_scope_selects_only_unidentified_exits(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF)
        exits = [
            _exit(_bahia(2025, 11, 4, 10), hours=2.0, code="640"),
            _exit(
                _bahia(2025, 11, 5, 10),
                hours=8.0,
                code=None,
                name=None,
                reason=REASON_LINK_INCONSISTENT,
            ),
            _exit(
                _bahia(2025, 11, 6, 10),
                hours=10.0,
                code="  ",
                name="SEM CODIGO",
                reason=REASON_MISSING_CODE,
            ),
        ]
        projection = _november_projection(exits)
        unknown = resolve_sector_selection(projection, UNKNOWN_SECTOR_KEY)

        trend = build_trend(selection, exits, unknown)

        bucket = trend.buckets[0]
        assert bucket.captured == 2
        assert bucket.median_hours == pytest.approx(9.0)
        assert bucket.hospital_median_hours == pytest.approx(8.0)


class TestBucketUnavailableStates:
    """Missing data, invalid intervals and real zeros stay distinguishable."""

    def test_invalid_interval_counts_as_captured_without_a_quantile(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF)
        exits = [
            _exit(
                _bahia(2025, 11, 4, 10),
                alta_em=_bahia(2025, 11, 4, 12),
                hours=2.0,
            )
        ]
        projection = _november_projection(exits)

        trend = build_trend(selection, exits, projection.hospital_row)

        bucket = trend.buckets[0]
        assert bucket.captured == 1
        assert bucket.valid == 0
        assert bucket.valid_percent == pytest.approx(0.0)
        assert bucket.median_hours is None
        assert bucket.equivalent_beds is None

    def test_zero_duration_bucket_is_a_real_zero(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        exits = [_exit(_bahia(2025, 11, 4, 10), hours=0.0)]
        projection = _november_projection(exits)

        trend = build_trend(selection, exits, projection.hospital_row)

        bucket = trend.buckets[1]
        assert bucket.captured == 1
        assert bucket.valid == 1
        assert bucket.median_hours == pytest.approx(0.0)
        assert bucket.p90_hours == pytest.approx(0.0)
        assert bucket.bed_hours == pytest.approx(0.0)
        assert bucket.equivalent_beds == pytest.approx(0.0)
        # The neighbouring empty weeks stay unavailable, not zero.
        assert trend.buckets[0].median_hours is None
        assert trend.buckets[2].median_hours is None

    def test_partial_edge_bucket_uses_its_intersected_duration(self) -> None:
        selection = _selection(
            PRESET_CUSTOM,
            GROUPING_WEEKLY,
            _bahia(2025, 11, 20),
            data_inicio="2025-11-05",
            data_fim="2025-11-11",
        )
        exits = [_exit(_bahia(2025, 11, 6, 12), hours=24.0)]
        projection = _november_projection(exits)

        trend = build_trend(selection, exits, projection.hospital_row)

        assert [(b.start, b.end) for b in trend.buckets] == [
            (date(2025, 11, 5), date(2025, 11, 9)),
            (date(2025, 11, 10), date(2025, 11, 11)),
        ]
        first = trend.buckets[0]
        assert first.is_partial_edge is True
        assert first.effective_days == pytest.approx(5.0)
        assert first.bed_hours == pytest.approx(24.0)
        assert first.bed_days == pytest.approx(1.0)
        assert first.equivalent_beds == pytest.approx(1.0 / 5.0)
        assert trend.buckets[1].effective_days == pytest.approx(2.0)
        assert trend.buckets[1].equivalent_beds is None


class TestPartialLastBucket:
    """The frozen ``as_of`` truncates the last bucket even on a full civil edge.

    A weekly bucket that ends on its normal Sunday, or a monthly bucket that
    ends on the last civil day, can look complete by date while its calculation
    stopped inside that day. The partial marker must follow the effective
    instant, not only the date clipping.
    """

    def test_current_week_ending_today_is_partial_on_a_sunday(self) -> None:
        selection = _selection(
            PRESET_CURRENT_MONTH, GROUPING_WEEKLY, _bahia(2025, 12, 7, 15, 0)
        )
        projection = _november_projection([])

        trend = build_trend(selection, [], projection.hospital_row)

        assert [(b.start, b.end) for b in trend.buckets] == [
            (date(2025, 12, 1), date(2025, 12, 7))
        ]
        bucket = trend.buckets[0]
        assert bucket.is_partial_edge is True
        assert bucket.effective_days == pytest.approx(6 + 15.0 / 24)

    def test_current_month_ending_today_is_partial_on_the_last_day(self) -> None:
        selection = _selection(
            PRESET_CURRENT_MONTH, GROUPING_MONTHLY, _bahia(2025, 11, 30, 10, 0)
        )
        projection = _november_projection([])

        trend = build_trend(selection, [], projection.hospital_row)

        assert [(b.start, b.end) for b in trend.buckets] == [
            (date(2025, 11, 1), date(2025, 11, 30))
        ]
        bucket = trend.buckets[0]
        assert bucket.is_partial_edge is True
        assert bucket.effective_days == pytest.approx(29 + 10.0 / 24)

    def test_complete_period_keeps_full_buckets_unmarked(self) -> None:
        projection = _november_projection([])
        weekly = build_trend(
            _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF),
            [],
            projection.hospital_row,
        )
        monthly = build_trend(
            _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF),
            [],
            projection.hospital_row,
        )

        assert [b.is_partial_edge for b in weekly.buckets] == [True] + [False] * 4
        assert weekly.buckets[1].effective_days == pytest.approx(7.0)
        assert [b.is_partial_edge for b in monthly.buckets] == [False]
        assert monthly.buckets[0].effective_days == pytest.approx(30.0)


class TestScopeComparison:
    """The preceding window is compared with the same scope or unavailable."""

    def test_previous_window_delta_uses_the_same_sector(self) -> None:
        exits = [
            _exit(_bahia(2025, 11, 4, 10), hours=6.0, code="640"),
            _exit(_bahia(2025, 10, 8, 10), hours=10.0, code="640"),
            _exit(_bahia(2025, 10, 9, 10), hours=30.0, code="641"),
        ]
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        current = _november_projection(exits)
        previous_window = comparison_window(selection)
        assert previous_window is not None
        previous = build_sector_projection(previous_window, _within(previous_window, exits))
        selected = resolve_sector_selection(current, sector_selector_value("640"))

        comparison = build_scope_comparison(previous_window, previous, selected)

        assert comparison.window is previous_window
        assert comparison.captured == 1
        assert comparison.valid == 1
        assert comparison.median_hours == pytest.approx(10.0)
        assert comparison.delta_hours == pytest.approx(-4.0)
        assert comparison.is_available is True

    def test_absent_previous_scope_is_explicitly_unavailable(self) -> None:
        exits = [
            _exit(_bahia(2025, 11, 4, 10), hours=6.0, code="640"),
            _exit(_bahia(2025, 10, 9, 10), hours=30.0, code="641"),
        ]
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        current = _november_projection(exits)
        previous_window = comparison_window(selection)
        assert previous_window is not None
        previous = build_sector_projection(previous_window, _within(previous_window, exits))
        selected = resolve_sector_selection(current, sector_selector_value("640"))

        comparison = build_scope_comparison(previous_window, previous, selected)

        assert comparison.captured == 0
        assert comparison.valid == 0
        assert comparison.median_hours is None
        assert comparison.delta_hours is None
        assert comparison.is_available is False
        assert comparison.has_records is False

    def test_previous_window_without_valid_intervals_is_unavailable(self) -> None:
        exits = [
            _exit(_bahia(2025, 11, 4, 10), hours=6.0, code="640"),
            _exit(
                _bahia(2025, 10, 9, 10),
                alta_em=_bahia(2025, 10, 9, 12),
                hours=2.0,
                code="640",
            ),
        ]
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_WEEKLY, NOVEMBER_AS_OF)
        current = _november_projection(exits)
        previous_window = comparison_window(selection)
        assert previous_window is not None
        previous = build_sector_projection(previous_window, _within(previous_window, exits))
        selected = resolve_sector_selection(current, sector_selector_value("640"))

        comparison = build_scope_comparison(previous_window, previous, selected)

        assert comparison.captured == 1
        assert comparison.valid == 0
        assert comparison.median_hours is None
        assert comparison.delta_hours is None
        assert comparison.has_records is True


class TestTrendChartPayload:
    """The chart payload is aggregate and agrees with the accessible table."""

    def test_payload_mirrors_every_bucket_value(self) -> None:
        exits = [
            _exit(_bahia(2025, 11, 4, 10), hours=2.0, code="640"),
            _exit(_bahia(2025, 11, 5, 10), hours=4.0, code="640"),
            _exit(_bahia(2025, 11, 6, 10), hours=100.0, code="641"),
        ]
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF)
        projection = _november_projection(exits)
        selected = resolve_sector_selection(projection, sector_selector_value("640"))
        trend = build_trend(selection, exits, selected)

        payload = trend_chart_data(trend)

        assert payload["labels"] == [bucket.label for bucket in trend.buckets]
        assert payload["selected_median"] == [
            bucket.median_hours for bucket in trend.buckets
        ]
        assert payload["hospital_median"] == [
            bucket.hospital_median_hours for bucket in trend.buckets
        ]
        assert payload["captured"] == [bucket.captured for bucket in trend.buckets]
        assert payload["valid"] == [bucket.valid for bucket in trend.buckets]
        assert payload["reference_visible"] is True
        assert set(payload) == {
            "labels",
            "selected_median",
            "hospital_median",
            "captured",
            "valid",
            "reference_visible",
        }

    def test_hospital_payload_has_no_reference_series(self) -> None:
        selection = _selection(PRESET_PREVIOUS_MONTH, GROUPING_MONTHLY, NOVEMBER_AS_OF)
        projection = _november_projection([])
        trend = build_trend(selection, [], projection.hospital_row)

        payload = trend_chart_data(trend)

        assert payload["reference_visible"] is False
        assert payload["hospital_median"] == []
