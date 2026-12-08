"""Weekly or monthly trend and period comparison of the exit cohort.

PMDS-S3 R3/R4: the trend reuses the individual linear quantiles, ``H``/``D``/``L``
and whole-interval rule of the discharge domain. Each captured exit belongs to
exactly one bucket by its local exit date; the whole interval stays in that
bucket even when the medical discharge happened earlier or in another month.

Buckets are civil weeks starting on Monday or civil months, intersected with
the selected window and capped at the frozen ``as_of``. A bucket is marked as
a partial edge when its civil dates are clipped by the window *or* when the
frozen instant truncates its last day, even though that day closes a normal
week or civil month. A bucket without valid
intervals keeps ``None`` quantiles on the axis (missing data is never a zero
duration), while a bucket whose valid intervals are all zero keeps a real
zero. Every bucket also carries the independent hospital reference median for
the same period, so selecting a sector never recalculates the hospital as if
it contained only that sector.

The comparison window is resolved by ``periods.comparison_window``; this module
only projects the previous scope. An absent previous scope is explicitly
unavailable, never a zero and never an invalid current filter.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Sequence

from django.utils import timezone

from apps.discharges.indicators import (
    BAHIA_TZ,
    SECONDS_PER_HOUR,
    AnalysisPeriod,
    TimeAggregate,
    time_aggregate,
)
from apps.discharges.periods import GROUPING_MONTHLY, PeriodSelection
from apps.discharges.sector_indicators import (
    AttributedExit,
    SectorProjection,
    SectorRow,
    attributed_code,
    find_scope_row,
)

DAYS_PER_WEEK = 7


@dataclass(frozen=True)
class BucketWindow:
    """One bucket extent already intersected with the selected window."""

    start: date
    end: date
    label: str
    is_partial_edge: bool


@dataclass(frozen=True)
class TrendBucket:
    """Aggregate of one bucket; ``None`` times are unavailable, not zero."""

    start: date
    end: date
    label: str
    is_partial_edge: bool
    captured: int
    valid: int
    effective_days: float
    bed_hours: float | None
    bed_days: float | None
    equivalent_beds: float | None
    median_hours: float | None
    p90_hours: float | None
    hospital_median_hours: float | None

    @property
    def valid_percent(self) -> float | None:
        if self.captured == 0:
            return None
        return self.valid / self.captured * 100.0

    @property
    def has_captured(self) -> bool:
        return self.captured > 0

    @property
    def has_valid(self) -> bool:
        return self.valid > 0


@dataclass(frozen=True)
class Trend:
    """Bucket series of one scope plus the independent hospital reference."""

    grouping: str
    buckets: tuple[TrendBucket, ...]
    reference_visible: bool

    @property
    def has_valid_bucket(self) -> bool:
        return any(bucket.has_valid for bucket in self.buckets)


@dataclass(frozen=True)
class ScopeComparison:
    """Previous-window projection of the same scope; unavailable when absent."""

    window: AnalysisPeriod
    captured: int
    valid: int
    median_hours: float | None
    delta_hours: float | None

    @property
    def has_records(self) -> bool:
        return self.captured > 0

    @property
    def is_available(self) -> bool:
        return self.median_hours is not None

    @property
    def valid_percent(self) -> float | None:
        if self.captured == 0:
            return None
        return self.valid / self.captured * 100.0


def _next_month(first_day: date) -> date:
    if first_day.month == 12:
        return date(first_day.year + 1, 1, 1)
    return date(first_day.year, first_day.month + 1, 1)


def _bucket_windows(selection: PeriodSelection) -> list[BucketWindow]:
    """Bucket extents clipped to the selected window, in chronological order."""
    period = selection.period
    windows: list[BucketWindow] = []

    if selection.grouping == GROUPING_MONTHLY:
        cursor = period.start.replace(day=1)
        while cursor <= period.end:
            month_end = _next_month(cursor) - timedelta(days=1)
            start = max(cursor, period.start)
            end = min(month_end, period.end)
            windows.append(
                BucketWindow(
                    start=start,
                    end=end,
                    label=f"{start:%m/%Y}",
                    is_partial_edge=start != cursor or end != month_end,
                )
            )
            cursor = month_end + timedelta(days=1)
        return windows

    cursor = period.start - timedelta(days=period.start.weekday())
    while cursor <= period.end:
        week_end = cursor + timedelta(days=DAYS_PER_WEEK - 1)
        start = max(cursor, period.start)
        end = min(week_end, period.end)
        windows.append(
            BucketWindow(
                start=start,
                end=end,
                label=f"{start:%d/%m/%Y} a {end:%d/%m/%Y}",
                is_partial_edge=start != cursor or end != week_end,
            )
        )
        cursor = week_end + timedelta(days=1)
    return windows


def _local_exit_date(exit: AttributedExit) -> date:
    return timezone.localtime(exit.observation.saida_em, timezone=BAHIA_TZ).date()


def _exit_hours(exit: AttributedExit) -> float | None:
    """Valid duration in hours; ``None`` for missing or negative intervals."""
    duration_seconds = exit.observation.duration_seconds
    if duration_seconds is None or duration_seconds < 0:
        return None
    return duration_seconds / SECONDS_PER_HOUR


def _in_scope(exit: AttributedExit, scope: SectorRow) -> bool:
    if scope.is_hospital:
        return True
    code = attributed_code(exit)
    if scope.is_unknown:
        return not code
    return code == scope.code


def build_trend(
    selection: PeriodSelection,
    exits: Sequence[AttributedExit],
    scope: SectorRow,
) -> Trend:
    """Project the bucket series of ``scope`` and of the hospital reference."""
    windows = _bucket_windows(selection)
    as_of = selection.period.as_of
    as_of_date = (
        timezone.localdate(as_of, timezone=BAHIA_TZ) if as_of is not None else None
    )

    bucket_of_day: dict[date, int] = {}
    for bucket_index, window in enumerate(windows):
        day = window.start
        while day <= window.end:
            bucket_of_day[day] = bucket_index
            day += timedelta(days=1)

    hospital_captured = [0] * len(windows)
    hospital_hours: list[list[float]] = [[] for _ in windows]
    scope_captured = [0] * len(windows)
    scope_hours: list[list[float]] = [[] for _ in windows]

    for exit in exits:
        index = bucket_of_day.get(_local_exit_date(exit))
        if index is None:
            continue
        hours = _exit_hours(exit)
        hospital_captured[index] += 1
        if hours is not None:
            hospital_hours[index].append(hours)
        if not _in_scope(exit, scope):
            continue
        scope_captured[index] += 1
        if hours is not None:
            scope_hours[index].append(hours)

    buckets: list[TrendBucket] = []
    for index, window in enumerate(windows):
        bucket_period = AnalysisPeriod(
            start=window.start,
            end=window.end,
            as_of=as_of if as_of is not None and window.end == as_of_date else None,
        )
        aggregate: TimeAggregate = time_aggregate(bucket_period, scope_hours[index])
        hospital: TimeAggregate = (
            aggregate
            if scope.is_hospital
            else time_aggregate(bucket_period, hospital_hours[index])
        )
        # A bucket whose civil dates fill the week/month can still stop inside
        # its last day when it is capped by the frozen ``as_of``; the partial
        # marker must follow the effective instant, not only the date clipping.
        is_partial_edge = window.is_partial_edge or (
            bucket_period.effective_end_at < bucket_period.end_at
        )
        buckets.append(
            TrendBucket(
                start=window.start,
                end=window.end,
                label=window.label,
                is_partial_edge=is_partial_edge,
                captured=scope_captured[index],
                valid=len(scope_hours[index]),
                effective_days=bucket_period.effective_days,
                bed_hours=aggregate.bed_hours,
                bed_days=aggregate.bed_days,
                equivalent_beds=aggregate.equivalent_beds,
                median_hours=aggregate.median_hours,
                p90_hours=aggregate.p90_hours,
                hospital_median_hours=hospital.median_hours,
            )
        )

    return Trend(
        grouping=selection.grouping,
        buckets=tuple(buckets),
        reference_visible=not scope.is_hospital,
    )


def build_scope_comparison(
    window: AnalysisPeriod, previous: SectorProjection, current: SectorRow
) -> ScopeComparison:
    """Compare ``current`` with the same scope in the preceding window."""
    previous_row = find_scope_row(previous, current.selector_value)
    if previous_row is None:
        return ScopeComparison(
            window=window, captured=0, valid=0, median_hours=None, delta_hours=None
        )

    delta: float | None = None
    if previous_row.median_hours is not None and current.median_hours is not None:
        delta = current.median_hours - previous_row.median_hours
    return ScopeComparison(
        window=window,
        captured=previous_row.captured,
        valid=previous_row.valid,
        median_hours=previous_row.median_hours,
        delta_hours=delta,
    )


def trend_chart_data(trend: Trend) -> dict[str, Any]:
    """JSON-ready trend series: aggregates only, no identifiers."""
    buckets = trend.buckets
    return {
        "labels": [bucket.label for bucket in buckets],
        "selected_median": [bucket.median_hours for bucket in buckets],
        "hospital_median": (
            [bucket.hospital_median_hours for bucket in buckets]
            if trend.reference_visible
            else []
        ),
        "captured": [bucket.captured for bucket in buckets],
        "valid": [bucket.valid for bucket in buckets],
        "reference_visible": trend.reference_visible,
    }
