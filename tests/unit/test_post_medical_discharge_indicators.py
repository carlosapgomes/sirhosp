"""Unit: hospital projection of the medical-discharge-to-exit interval.

PMDS-S1 covers the pure layer: the previous complete ``America/Bahia``
calendar month, whole-interval cohort arithmetic, equivalent units, linear
quantiles, the ``T <= 0`` guard and the distinction between missing,
excluded, zero and valid intervals. The HTTP surface is covered by
``tests/integration/test_post_medical_discharge_indicators.py``.

Every fixture here is synthetic.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.discharges.indicators import (
    AnalysisPeriod,
    ExitObservation,
    build_hospital_indicators,
    linear_quantile,
    previous_complete_month,
)

BAHIA = ZoneInfo("America/Bahia")
NOVEMBER = AnalysisPeriod(start=date(2025, 11, 1), end=date(2025, 11, 30))


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    """Pin a wall-clock instant to ``America/Bahia`` explicitly."""
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


def _at(period: AnalysisPeriod, day: int, hour: int, minute: int = 0) -> datetime:
    return _bahia(period.start.year, period.start.month, day, hour, minute)


def _observation(alta_em: datetime | None, saida_em: datetime) -> ExitObservation:
    return ExitObservation(alta_em=alta_em, saida_em=saida_em)


def _duration(hours: float, day: int = 10) -> ExitObservation:
    """One admission whose medical discharge precedes the exit by ``hours``."""
    alta_em = _at(NOVEMBER, day, 8)
    return _observation(alta_em, alta_em + timedelta(hours=hours))


class TestPreviousCompleteMonth:
    """The default cohort window is the last whole local calendar month."""

    def test_default_window_is_previous_calendar_month(self) -> None:
        period = previous_complete_month(_bahia(2025, 12, 8, 10, 30))

        assert period.start == date(2025, 11, 1)
        assert period.end == date(2025, 11, 30)
        assert period.effective_days == 30.0
        assert period.is_partial is False

    def test_first_local_day_still_selects_the_previous_month(self) -> None:
        period = previous_complete_month(_bahia(2026, 1, 1, 0, 30))

        assert period.start == date(2025, 12, 1)
        assert period.end == date(2025, 12, 31)

    def test_leap_february_keeps_its_29_civil_days(self) -> None:
        period = previous_complete_month(_bahia(2028, 3, 5, 9, 0))

        assert period.start == date(2028, 2, 1)
        assert period.end == date(2028, 2, 29)
        assert period.effective_days == 29.0


class TestEquivalentUnits:
    """Bed-hours, bed-days and equivalent beds keep one explicit chain."""

    def test_four_six_hour_intervals_are_one_bed_day(self) -> None:
        indicators = build_hospital_indicators(NOVEMBER, [_duration(6, day=d) for d in range(1, 5)])

        assert indicators.bed_hours == pytest.approx(24.0)
        assert indicators.bed_days == pytest.approx(1.0)
        assert indicators.equivalent_beds == pytest.approx(1.0 / 30.0)

    def test_bed_days_do_not_divide_by_the_patient_count(self) -> None:
        one_long = build_hospital_indicators(NOVEMBER, [_duration(24.0)])
        four_short = build_hospital_indicators(
            NOVEMBER, [_duration(6, day=d) for d in range(1, 5)]
        )

        assert one_long.bed_hours == pytest.approx(four_short.bed_hours)
        assert one_long.bed_days == pytest.approx(four_short.bed_days)
        assert one_long.equivalent_beds == pytest.approx(four_short.equivalent_beds)

    def test_monthly_projection_uses_the_period_day_denominator(self) -> None:
        observations = [_duration(24.0, day=1 + index % 30) for index in range(300)]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.bed_hours == pytest.approx(7200.0)
        assert indicators.bed_days == pytest.approx(300.0)
        assert indicators.equivalent_beds == pytest.approx(10.0)


class TestLinearQuantiles:
    """Quantiles interpolate individual ordered durations, not totals."""

    def test_spec_example_interpolates_median_and_p90(self) -> None:
        observations = [_duration(0.0, 1), _duration(6.0, 2), _duration(6.0, 3), _duration(12.0, 4)]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.median_hours == pytest.approx(6.0)
        assert indicators.p90_hours == pytest.approx(10.2)

    def test_single_duration_returns_itself_for_every_quantile(self) -> None:
        observations = [_duration(5.0)]

        assert linear_quantile([5.0], 0.5) == pytest.approx(5.0)
        assert linear_quantile([5.0], 0.9) == pytest.approx(5.0)
        assert build_hospital_indicators(NOVEMBER, observations).median_hours == pytest.approx(5.0)

    def test_two_durations_interpolate_between_neighbours(self) -> None:
        assert linear_quantile([0.0, 10.0], 0.5) == pytest.approx(5.0)
        assert linear_quantile([0.0, 10.0], 0.9) == pytest.approx(9.0)

    def test_empty_durations_have_no_quantile(self) -> None:
        assert linear_quantile([], 0.5) is None

    def test_quantiles_ignore_excluded_intervals(self) -> None:
        observations = [
            _duration(6.0, 1),
            _duration(6.0, 2),
            _duration(6.0, 3),
            _duration(6.0, 4),
            _duration(0.0, 5),
            _observation(None, _at(NOVEMBER, 6, 10)),
            _observation(_at(NOVEMBER, 7, 12), _at(NOVEMBER, 7, 11)),
        ]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.partition.valid == 5
        assert indicators.median_hours == pytest.approx(6.0)
        assert indicators.p90_hours == pytest.approx(6.0)


class TestTemporalPartition:
    """Missing, negative, zero and valid intervals stay distinguishable."""

    def test_seven_records_partition_into_five_valid_intervals(self) -> None:
        observations = [
            _duration(6.0, 1),
            _duration(6.0, 2),
            _duration(6.0, 3),
            _duration(6.0, 4),
            _observation(None, _at(NOVEMBER, 5, 10)),
            _observation(_at(NOVEMBER, 6, 12), _at(NOVEMBER, 6, 11)),
            _duration(0.0, 7),
        ]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.partition.captured == 7
        assert indicators.partition.valid == 5
        assert indicators.partition.missing_medical_discharge == 1
        assert indicators.partition.negative_interval == 1
        assert indicators.partition.captured == (
            indicators.partition.valid
            + indicators.partition.missing_medical_discharge
            + indicators.partition.negative_interval
        )
        assert indicators.partition.valid_percent == pytest.approx(5 / 7 * 100)
        assert indicators.bed_hours == pytest.approx(24.0)
        assert indicators.bed_days == pytest.approx(1.0)

    def test_zero_duration_is_valid_and_does_not_become_missing(self) -> None:
        indicators = build_hospital_indicators(
            NOVEMBER, [_observation(_at(NOVEMBER, 8, 9), _at(NOVEMBER, 8, 9))]
        )

        assert indicators.partition.captured == 1
        assert indicators.partition.valid == 1
        assert indicators.partition.missing_medical_discharge == 0
        assert indicators.partition.negative_interval == 0
        assert indicators.partition.valid_percent == pytest.approx(100.0)
        assert indicators.median_hours == pytest.approx(0.0)
        assert indicators.p90_hours == pytest.approx(0.0)
        assert indicators.bed_hours == pytest.approx(0.0)
        assert indicators.bed_days == pytest.approx(0.0)
        assert indicators.equivalent_beds == pytest.approx(0.0)

    def test_negative_interval_is_excluded_and_not_clamped_to_zero(self) -> None:
        observations = [
            _observation(_at(NOVEMBER, 9, 12), _at(NOVEMBER, 9, 11)),
        ]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.partition.captured == 1
        assert indicators.partition.valid == 0
        assert indicators.partition.negative_interval == 1
        assert indicators.bed_hours is None
        assert indicators.bed_days is None
        assert indicators.median_hours is None
        assert indicators.p90_hours is None
        assert indicators.partition.valid_percent == pytest.approx(0.0)

    def test_missing_medical_discharge_is_never_imputed(self) -> None:
        observations = [
            _observation(None, _at(NOVEMBER, 10, 10)),
            _observation(None, _at(NOVEMBER, 11, 10)),
        ]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.partition.captured == 2
        assert indicators.partition.valid == 0
        assert indicators.partition.missing_medical_discharge == 2
        assert indicators.bed_hours is None
        assert indicators.median_hours is None
        assert indicators.bed_days is None
        assert indicators.equivalent_beds is None


class TestUnavailableStates:
    """No cohort, no valid interval and zero duration are different states."""

    def test_no_captured_exits_has_no_temporal_indicators(self) -> None:
        indicators = build_hospital_indicators(NOVEMBER, [])

        assert indicators.partition.captured == 0
        assert indicators.partition.valid == 0
        assert indicators.partition.valid_percent is None
        assert indicators.has_captured_exits is False
        assert indicators.has_valid_intervals is False
        assert indicators.bed_hours is None
        assert indicators.bed_days is None
        assert indicators.equivalent_beds is None
        assert indicators.median_hours is None
        assert indicators.p90_hours is None

    def test_captured_exits_without_valid_interval_have_no_temporal_indicators(
        self,
    ) -> None:
        observations = [
            _observation(None, _at(NOVEMBER, 12, 10)),
            _observation(_at(NOVEMBER, 13, 12), _at(NOVEMBER, 13, 11)),
        ]

        indicators = build_hospital_indicators(NOVEMBER, observations)

        assert indicators.has_captured_exits is True
        assert indicators.has_valid_intervals is False
        assert indicators.partition.valid_percent == pytest.approx(0.0)
        assert indicators.bed_hours is None
        assert indicators.median_hours is None

    def test_zero_elapsed_time_makes_equivalent_beds_unavailable(self) -> None:
        as_of = _bahia(2025, 12, 1, 0, 0)
        period = AnalysisPeriod(start=date(2025, 12, 1), end=date(2025, 12, 1), as_of=as_of)
        alta_em = _bahia(2025, 11, 30, 22, 0)

        indicators = build_hospital_indicators(
            period, [_observation(alta_em, _bahia(2025, 12, 1, 2, 0))]
        )

        assert period.effective_days == pytest.approx(0.0)
        assert indicators.has_valid_intervals is True
        assert indicators.bed_hours == pytest.approx(4.0)
        assert indicators.bed_days == pytest.approx(4.0 / 24.0)
        assert indicators.equivalent_beds is None

    def test_negative_elapsed_time_makes_equivalent_beds_unavailable(self) -> None:
        period = AnalysisPeriod(
            start=date(2025, 12, 1),
            end=date(2025, 12, 1),
            as_of=_bahia(2025, 11, 30, 23, 0),
        )

        indicators = build_hospital_indicators(
            period,
            [_observation(_bahia(2025, 12, 1, 0, 30), _bahia(2025, 12, 1, 1, 30))],
        )

        assert period.effective_days < 0
        assert indicators.equivalent_beds is None

    def test_partial_elapsed_time_uses_the_fractional_day_denominator(self) -> None:
        period = AnalysisPeriod(
            start=date(2025, 12, 1),
            end=date(2025, 12, 31),
            as_of=_bahia(2025, 12, 1, 12, 0),
        )

        indicators = build_hospital_indicators(
            period,
            [
                _observation(
                    _bahia(2025, 11, 30, 12, 0), _bahia(2025, 12, 1, 12, 0)
                )
            ],
        )

        assert period.effective_days == pytest.approx(0.5)
        assert indicators.bed_hours == pytest.approx(24.0)
        assert indicators.bed_days == pytest.approx(1.0)
        assert indicators.equivalent_beds == pytest.approx(2.0)
