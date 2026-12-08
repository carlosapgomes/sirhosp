"""Read-only hospital indicators for the medical-discharge-to-exit interval.

PMDS-S1: the analytical population is the cohort of captured exits whose
``saida_em`` falls on the selected ``America/Bahia`` civil dates. Each
eligible interval counts once and in full, attributed by the exit date —
never split across months and never read as physical occupancy of the
calendar days. Records without ``saida_em`` are outside the cohort and are
not imputed.

The module has no write path: it reads ``DischargeRecord`` regardless of
``reconciliation_status`` for temporal metrics and returns aggregates only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.discharges.models import DischargeRecord

BAHIA_TZ = ZoneInfo("America/Bahia")
SECONDS_PER_HOUR = 3600.0
SECONDS_PER_DAY = 86400.0
HOURS_PER_DAY = 24.0

MEDIAN_QUANTILE = 0.5
P90_QUANTILE = 0.9


@dataclass(frozen=True)
class AnalysisPeriod:
    """Inclusive ``America/Bahia`` civil-date window.

    ``as_of`` is the frozen request instant for a period that includes today.
    It caps the cohort and turns ``T`` into the elapsed time since the local
    start. Complete periods keep it ``None`` and use inclusive civil days.
    """

    start: date
    end: date
    as_of: datetime | None = None

    @property
    def start_at(self) -> datetime:
        return datetime.combine(self.start, time.min, tzinfo=BAHIA_TZ)

    @property
    def end_at(self) -> datetime:
        """Exclusive local midnight right after the last selected day."""
        return datetime.combine(
            self.end + timedelta(days=1), time.min, tzinfo=BAHIA_TZ
        )

    @property
    def is_partial(self) -> bool:
        return self.as_of is not None

    @property
    def effective_end_at(self) -> datetime:
        if self.as_of is not None and self.as_of < self.end_at:
            return self.as_of
        return self.end_at

    @property
    def effective_days(self) -> float:
        """``T``: inclusive civil days, or elapsed time on a partial period.

        A period that has not accumulated positive elapsed time yields zero or
        a negative value; bed equivalence then stays unavailable instead of
        dividing by zero or by a negative duration.
        """
        if self.as_of is None:
            return float((self.end - self.start).days + 1)
        elapsed = self.effective_end_at - self.start_at
        return elapsed.total_seconds() / SECONDS_PER_DAY


@dataclass(frozen=True)
class ExitObservation:
    """One captured exit inside the cohort; ``saida_em`` is never missing."""

    alta_em: datetime | None
    saida_em: datetime

    @property
    def duration_seconds(self) -> float | None:
        if self.alta_em is None:
            return None
        return (self.saida_em - self.alta_em).total_seconds()


@dataclass(frozen=True)
class TemporalPartition:
    """Primary temporal partition of the captured exits; it sums to ``N``."""

    captured: int
    valid: int
    missing_medical_discharge: int
    negative_interval: int

    @property
    def valid_percent(self) -> float | None:
        if self.captured == 0:
            return None
        return self.valid / self.captured * 100.0


@dataclass(frozen=True)
class HospitalIndicators:
    """Aggregate hospital projection; temporal values are ``None`` if absent.

    ``None`` means unavailable (no valid interval or no positive ``T``), while
    ``0.0`` is a real observed zero. No nominal data crosses this boundary.
    """

    period: AnalysisPeriod
    partition: TemporalPartition
    bed_hours: float | None
    bed_days: float | None
    equivalent_beds: float | None
    median_hours: float | None
    p90_hours: float | None

    @property
    def period_days(self) -> float:
        return self.period.effective_days

    @property
    def has_captured_exits(self) -> bool:
        return self.partition.captured > 0

    @property
    def has_valid_intervals(self) -> bool:
        return self.partition.valid > 0


@dataclass(frozen=True)
class TimeAggregate:
    """Time and equivalent-unit projection shared by every analytical scope.

    ``None`` means unavailable (no valid interval or ``T <= 0``); ``0.0`` is
    a real observed zero. Keeping one implementation for hospital, sector and
    unknown scopes prevents divergent unit or quantile rules.
    """

    bed_hours: float | None
    bed_days: float | None
    equivalent_beds: float | None
    median_hours: float | None
    p90_hours: float | None


def previous_complete_month(as_of: datetime) -> AnalysisPeriod:
    """Last whole local calendar month before the ``as_of`` local date."""
    local_today = timezone.localdate(as_of, timezone=BAHIA_TZ)
    first_of_current_month = local_today.replace(day=1)
    end = first_of_current_month - timedelta(days=1)
    return AnalysisPeriod(start=end.replace(day=1), end=end)


def linear_quantile(values: Sequence[float], quantile: float) -> float | None:
    """Quantile at position ``(n - 1) * q`` with linear interpolation.

    Returns ``None`` for an empty sample so missing data never becomes zero.
    """
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    lower = ordered[lower_index]
    if lower_index == upper_index:
        return lower
    fraction = position - lower_index
    return lower + (ordered[upper_index] - lower) * fraction


def time_aggregate(
    period: AnalysisPeriod, durations_hours: Sequence[float]
) -> TimeAggregate:
    """Project hours, bed-days, equivalent beds, median and P90.

    ``durations_hours`` must already contain only temporally valid intervals.
    """
    if not durations_hours:
        return TimeAggregate(
            bed_hours=None,
            bed_days=None,
            equivalent_beds=None,
            median_hours=None,
            p90_hours=None,
        )

    bed_hours = sum(durations_hours)
    bed_days = bed_hours / HOURS_PER_DAY
    period_days = period.effective_days
    return TimeAggregate(
        bed_hours=bed_hours,
        bed_days=bed_days,
        equivalent_beds=bed_days / period_days if period_days > 0 else None,
        median_hours=linear_quantile(durations_hours, MEDIAN_QUANTILE),
        p90_hours=linear_quantile(durations_hours, P90_QUANTILE),
    )


def load_exit_observations(period: AnalysisPeriod) -> list[ExitObservation]:
    """Read the cohort interval fields; nothing here mutates clinical state."""
    rows = (
        DischargeRecord.objects.filter(
            saida_em__gte=period.start_at,
            saida_em__lt=period.effective_end_at,
        )
        .order_by()
        .values_list("alta_em", "saida_em")
    )
    # The date range already excludes null exits; the guard narrows the type.
    return [
        ExitObservation(alta_em=alta_em, saida_em=saida_em)
        for alta_em, saida_em in rows
        if saida_em is not None
    ]


def build_hospital_indicators(
    period: AnalysisPeriod, observations: Iterable[ExitObservation]
) -> HospitalIndicators:
    """Project the temporal indicators from already-selected observations."""
    durations_hours: list[float] = []
    missing_medical_discharge = 0
    negative_interval = 0

    for observation in observations:
        duration_seconds = observation.duration_seconds
        if duration_seconds is None:
            missing_medical_discharge += 1
        elif duration_seconds < 0:
            negative_interval += 1
        else:
            durations_hours.append(duration_seconds / SECONDS_PER_HOUR)

    valid = len(durations_hours)
    partition = TemporalPartition(
        captured=valid + missing_medical_discharge + negative_interval,
        valid=valid,
        missing_medical_discharge=missing_medical_discharge,
        negative_interval=negative_interval,
    )
    aggregate = time_aggregate(period, durations_hours)

    return HospitalIndicators(
        period=period,
        partition=partition,
        bed_hours=aggregate.bed_hours,
        bed_days=aggregate.bed_days,
        equivalent_beds=aggregate.equivalent_beds,
        median_hours=aggregate.median_hours,
        p90_hours=aggregate.p90_hours,
    )


def hospital_indicators(period: AnalysisPeriod) -> HospitalIndicators:
    """Read the cohort for ``period`` and return its hospital projection."""
    return build_hospital_indicators(period, load_exit_observations(period))
