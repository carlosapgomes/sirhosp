"""Deterministic selection of the statistical day window (DSRS-S1).

The statistical day of one ``America/Bahia`` local date ``D`` is bounded by two
accepted census photographs:

- **opening**: the first accepted census extraction run completed in
  ``[D 00:00, D 03:00)``; it may have started on the previous civil day;
- **closing**: the last accepted census extraction run started at/after
  ``D 20:00`` and completed before ``D+1 00:00``, always distinct from the
  opening;
- **anchor**: the last accepted census extraction run completed before the
  opening started; it is only a comparison base and never day evidence.

When a boundary window has no accepted census, the boundary may be
substituted by the nearest accepted photograph within the declared cap
(opening: same day at/after 03:00; closing: same day before midnight,
gap clamped at zero from 20:00, or a coordinated travessia in
``[D+1 00:00, D+1 01:00)``). A substituted
closing of D ends D's chain and anchors D+1 (forced), with D+1's
opening strictly after it. Substitution codes are quality warnings
emitted only for complete days, after opening/closing distinction passes.

A census extraction run is *accepted* only when it succeeded, owns one complete
snapshot photograph (existing sector-coverage gate) whose rows resolve to that
single execution, and resolves the exact official occupancy measurement of the
same run. ``CensusExecutionBatch.finished_at`` never participates: it reports
the drain of clinical synchronization work, not the census photograph.

This module is read-only. It selects boundaries and reports structured reasons;
event derivation, persistence, page and export belong to later slices.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import QuerySet

from apps.census.models import CensusSnapshot, OccupancyMeasurement
from apps.census.services import (
    recent_accepted_census_row_counts,
    resolve_single_census_run,
    validate_census_row_count_anomaly,
    validate_snapshot_completeness,
)
from apps.ingestion.models import IngestionRun

# America/Bahia literal — never an inherited default timezone.
BAHIA_TZ = ZoneInfo("America/Bahia")

CENSUS_RUN_INTENT: str = "census_extraction"
"""Stable ingestion intent that owns a full hospital census photograph."""

OPENING_WINDOW_START = time(0, 0)
"""Opening window start (inclusive), local Bahia time."""

OPENING_WINDOW_END = time(3, 0)
"""Opening window end (exclusive), local Bahia time."""

CLOSING_WINDOW_START = time(20, 0)
"""Closing window start (inclusive), local Bahia time."""

INCOMPLETE_MISSING_OPENING = "missing_accepted_opening_census"
"""Structured reason: no accepted census completed in the opening window."""

INCOMPLETE_MISSING_CLOSING = "missing_accepted_closing_census"
"""Structured reason: no accepted census completed in the closing window."""

INCOMPLETE_OPENING_EQUALS_CLOSING = "closing_not_distinct_from_opening"
"""Structured reason: a single anomalous run would supply both boundaries."""

QUALITY_MISSING_ANCHOR = "missing_accepted_anchor_census"
"""Quality degradation: no accepted census precedes the opening."""

QUALITY_BOUNDARY_OPENING_SUBSTITUTED = "boundary_opening_substituted"
"""Quality degradation: the opening boundary was substituted same-day."""

QUALITY_BOUNDARY_CLOSING_SUBSTITUTED = "boundary_closing_substituted"
"""Quality degradation: the closing boundary was substituted."""

SUBSTITUTION_CAP_SETTING = "STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS"
"""Setting that declares the maximum boundary substitution gap, in hours."""

DEFAULT_SUBSTITUTION_CAP_HOURS = 6
"""Default substitution cap: six hours from the window edge."""

TRAVESSIA_WINDOW_END = time(1, 0)
"""Travessia window end (exclusive): 01:00 of the next local day."""

_ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class AcceptedCensus:
    """One accepted census extraction run and its exact official measurement."""

    run: IngestionRun
    measurement: OccupancyMeasurement


BOUNDARY_OPENING = "opening"
"""Boundary name of the substituted opening photograph."""

BOUNDARY_CLOSING = "closing"
"""Boundary name of the substituted closing photograph."""


@dataclass(frozen=True)
class BoundarySubstitution:
    """One substituted boundary of a complete day and its gap from the edge.

    ``gap`` is the distance between the window edge (03:00 for the opening,
    20:00 clamped at zero or midnight for the closing) and the substitute
    photograph completion, which the materializer persists with one decimal
    of precision.
    """

    boundary: str
    census: AcceptedCensus
    gap: timedelta


@dataclass(frozen=True)
class DailyStatisticsWindow:
    """Deterministic boundaries of one statistical day (Bahia local date).

    A day is complete when both mandatory boundaries were selected; it may
    still carry quality warnings when the anchor photograph is absent.
    Substitutions are exposed only for complete days: a refused day never
    retains a substitution detail, mirroring the quality codes.
    """

    local_date: date
    opening: AcceptedCensus | None
    closing: AcceptedCensus | None
    anchor: AcceptedCensus | None
    incomplete_reasons: tuple[str, ...] = ()
    quality_warnings: tuple[str, ...] = ()
    boundary_substitutions: tuple[BoundarySubstitution, ...] = ()

    @property
    def complete(self) -> bool:
        """True when opening and closing were both selected."""
        return not self.incomplete_reasons


def select_daily_statistics_window(local_date: date) -> DailyStatisticsWindow:
    """Select opening, closing and anchor census of one Bahia local date.

    Selection is deterministic and read-only: it never creates, updates or
    deletes source records and never invents movements.

    Args:
        local_date: Local ``America/Bahia`` calendar date to evaluate.

    Returns:
        A :class:`DailyStatisticsWindow` with the selected boundaries, the
        structured reasons of an incomplete day and any quality warnings.
    """
    cap = _substitution_cap()
    previous_closing = (
        _previous_substituted_closing(local_date, cap) if cap else None
    )

    opening = _first_accepted_after(_opening_candidates(local_date), previous_closing)
    opening_substitution: BoundarySubstitution | None = None
    if opening is None and cap is not None:
        substitute = _opening_substitute(local_date, cap)
        if substitute is not None:
            opening, opening_gap = substitute
            opening_substitution = BoundarySubstitution(
                boundary=BOUNDARY_OPENING, census=opening, gap=opening_gap
            )

    closing = _first_accepted(_closing_candidates(local_date))
    closing_substitution: BoundarySubstitution | None = None
    if closing is None and cap is not None:
        closing_substitute = _closing_substitute(local_date, cap)
        if closing_substitute is not None:
            closing, _crossed_days, closing_gap = closing_substitute
            closing_substitution = BoundarySubstitution(
                boundary=BOUNDARY_CLOSING, census=closing, gap=closing_gap
            )

    incomplete_reasons: list[str] = []
    if opening is None:
        incomplete_reasons.append(INCOMPLETE_MISSING_OPENING)
    if closing is None:
        incomplete_reasons.append(INCOMPLETE_MISSING_CLOSING)
    elif opening is not None and closing.run.pk == opening.run.pk:
        # Opening and closing must be distinct photographs; the day stays
        # incomplete instead of presenting one photograph twice.
        closing = None
        incomplete_reasons.append(INCOMPLETE_OPENING_EQUALS_CLOSING)

    anchor: AcceptedCensus | None = None
    missing_anchor = False
    if opening is not None:
        # The anchor only exists relative to the opening photograph. The
        # previous day's substituted closing (any pool) ends its chain and
        # is forced as this day's anchor, even when the opening started
        # before it finished.
        if previous_closing is not None:
            anchor = previous_closing
        else:
            anchor = _first_accepted(_anchor_candidates(opening.run))
            missing_anchor = anchor is None

    quality_warnings: list[str] = []
    substitutions: list[BoundarySubstitution] = []
    if not incomplete_reasons:
        # Substitution codes and details are emitted only after distinction
        # passes: a refused day never retains a substitution code or detail.
        if opening_substitution is not None:
            quality_warnings.append(QUALITY_BOUNDARY_OPENING_SUBSTITUTED)
            substitutions.append(opening_substitution)
        if closing_substitution is not None:
            quality_warnings.append(QUALITY_BOUNDARY_CLOSING_SUBSTITUTED)
            substitutions.append(closing_substitution)
    if missing_anchor:
        quality_warnings.append(QUALITY_MISSING_ANCHOR)

    return DailyStatisticsWindow(
        local_date=local_date,
        opening=opening,
        closing=closing,
        anchor=anchor,
        incomplete_reasons=tuple(incomplete_reasons),
        quality_warnings=tuple(quality_warnings),
        boundary_substitutions=tuple(substitutions),
    )


def _bahia_instant(local_date: date, local_time: time) -> datetime:
    """Explicit ``America/Bahia`` instant for ``local_date`` at ``local_time``."""
    return datetime.combine(local_date, local_time, tzinfo=BAHIA_TZ)


def _succeeded_census_runs() -> QuerySet[IngestionRun]:
    """Completed successful census extraction runs of any local date."""
    return IngestionRun.objects.filter(
        intent=CENSUS_RUN_INTENT,
        status="succeeded",
        finished_at__isnull=False,
    )


def _opening_candidates(local_date: date) -> QuerySet[IngestionRun]:
    """Runs completed inside ``[D 00:00, D 03:00)``, earliest first.

    The start instant is unconstrained: an opening census may have started on
    the previous civil day.
    """
    return _succeeded_census_runs().filter(
        finished_at__gte=_bahia_instant(local_date, OPENING_WINDOW_START),
        finished_at__lt=_bahia_instant(local_date, OPENING_WINDOW_END),
    ).order_by("finished_at", "pk")


def _closing_candidates(local_date: date) -> QuerySet[IngestionRun]:
    """Runs started at/after ``D 20:00`` and completed before ``D+1 00:00``.

    Preference is the latest started photograph, so the queryset is ordered
    against the opening preference order.
    """
    return _succeeded_census_runs().filter(
        started_at__gte=_bahia_instant(local_date, CLOSING_WINDOW_START),
        finished_at__lt=_bahia_instant(local_date + _ONE_DAY, time(0, 0)),
    ).order_by("-started_at", "-finished_at", "-pk")


def _anchor_candidates(opening_run: IngestionRun) -> QuerySet[IngestionRun]:
    """Runs completed before the opening run started, latest first."""
    return _succeeded_census_runs().filter(
        finished_at__lt=opening_run.started_at,
    ).order_by("-finished_at", "-pk")


def _first_accepted(
    candidates: QuerySet[IngestionRun],
) -> AcceptedCensus | None:
    """Return the first accepted census in the candidate preference order."""
    for run in candidates:
        accepted = _accepted_census(run)
        if accepted is not None:
            return accepted
    return None


def _first_accepted_after(
    candidates: QuerySet[IngestionRun],
    previous_closing: AcceptedCensus | None,
) -> AcceptedCensus | None:
    """First accepted census strictly posterior to ``previous_closing``, if any.

    A census that closed the previous day by substitution never opens
    the next day, and no census completed at or before it may open that
    day either: the photograph chain must stay strictly increasing.
    """
    for run in candidates:
        if previous_closing is not None and (
            run.pk == previous_closing.run.pk
            or run.finished_at is None
            or run.finished_at <= previous_closing.run.finished_at  # type: ignore[operator]
        ):
            continue
        accepted = _accepted_census(run)
        if accepted is not None:
            return accepted
    return None


def parse_substitution_cap_hours(raw: object) -> int | None:
    """Integer hour count of a raw cap value, or ``None`` when not a whole number.

    The setting carries the raw environment string (``config/settings.py``
    preserves it so a misconfigured value can never prevent Django from
    starting); integer values set programmatically are accepted as-is, so
    the same parser serves both paths. Booleans are not hour counts, and a
    string that is not a whole number (``"abc"``, ``"6.5"``, ``""``) is
    refused by returning ``None`` instead of raising.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _substitution_cap() -> timedelta | None:
    """Declared substitution cap, or ``None`` when substitution is off.

    The setting is read with a declared default so selection stays
    deterministic before the setting is propagated everywhere; a
    non-positive or non-integer value disables every pool (fail-closed).
    Materialization refuses such a value explicitly before selection runs;
    returning ``None`` here keeps direct selection calls fail-closed too.
    """
    raw = getattr(settings, SUBSTITUTION_CAP_SETTING, DEFAULT_SUBSTITUTION_CAP_HOURS)
    hours = parse_substitution_cap_hours(raw)
    if hours is None or hours <= 0:
        return None
    return timedelta(hours=hours)


def _accepted_finished_between(start: datetime, end: datetime) -> list[AcceptedCensus]:
    """Accepted censuses completed in ``[start, end)``, earliest first."""
    accepted: list[AcceptedCensus] = []
    candidates = _succeeded_census_runs().filter(
        finished_at__gte=start,
        finished_at__lt=end,
    ).order_by("finished_at", "pk")
    for run in candidates:
        census = _accepted_census(run)
        if census is not None:
            accepted.append(census)
    return accepted


def _best_substitute(
    pairs: list[tuple[AcceptedCensus, timedelta]],
) -> AcceptedCensus | None:
    """Best substitute: smallest gap, then most recent, then largest pk."""
    best: AcceptedCensus | None = None
    best_gap: timedelta | None = None
    for census, gap in pairs:
        if best is None or best_gap is None:
            best, best_gap = census, gap
        elif gap < best_gap or (
            gap == best_gap
            and (
                census.run.finished_at > best.run.finished_at  # type: ignore[operator]
                or (
                    census.run.finished_at == best.run.finished_at
                    and census.run.pk > best.run.pk
                )
            )
        ):
            best, best_gap = census, gap
    return best


def _opening_substitute(
    local_date: date, cap: timedelta
) -> tuple[AcceptedCensus, timedelta] | None:
    """Nearest accepted census of ``local_date`` completed at/after 03:00.

    The substitute never comes from the previous day: borrowing it
    would count a transition that already belongs to that day. Returns
    the substitute census and its gap from the 03:00 edge.
    """
    edge = _bahia_instant(local_date, OPENING_WINDOW_END)
    pairs = [
        (census, census.run.finished_at - edge)  # type: ignore[operator]
        for census in _accepted_finished_between(
            edge, _bahia_instant(local_date + _ONE_DAY, time(0, 0))
        )
        if census.run.finished_at - edge <= cap  # type: ignore[operator]
    ]
    best = _best_substitute(pairs)
    if best is None:
        return None
    gap = next(gap for census, gap in pairs if census.run.pk == best.run.pk)
    return best, gap


def _closing_substitute(
    local_date: date, cap: timedelta
) -> tuple[AcceptedCensus, bool, timedelta] | None:
    """Best closing substitute of ``local_date`` and whether it crossed days.

    Two pools compete by gap: same-day censuses completed before
    midnight (gap clamped at zero from 20:00, so a census started
    before 20:00 and completed after it is a legitimate candidate
    with gap zero) and the coordinated travessia in ``[00:00, 01:00)``
    of the next day. The winner is always the last photograph of the
    day or the first of the travessia, so no photograph sits between
    the closing and the next opening.
    """
    closing_edge = _bahia_instant(local_date, CLOSING_WINDOW_START)
    next_midnight = _bahia_instant(local_date + _ONE_DAY, time(0, 0))
    pairs: list[tuple[AcceptedCensus, timedelta, bool]] = []
    for census in _accepted_finished_between(
        _bahia_instant(local_date, time(0, 0)), next_midnight
    ):
        gap = max(
            timedelta(0),
            closing_edge - census.run.finished_at,  # type: ignore[operator]
        )
        if gap <= cap:
            pairs.append((census, gap, False))
    for census in _accepted_finished_between(
        next_midnight, _bahia_instant(local_date + _ONE_DAY, TRAVESSIA_WINDOW_END)
    ):
        gap = census.run.finished_at - next_midnight  # type: ignore[operator]
        if gap <= cap:
            pairs.append((census, gap, True))
    best = _best_substitute([(census, gap) for census, gap, _ in pairs])
    if best is None:
        return None
    crossed, gap = next(
        (flag, gap) for census, gap, flag in pairs if census.run.pk == best.run.pk
    )
    return best, crossed, gap


def _previous_substituted_closing(
    local_date: date, cap: timedelta
) -> AcceptedCensus | None:
    """Census that closed the previous day by substitution, if any.

    The previous day is re-evaluated purely over accepted census runs,
    without reading any materialized report: its substituted closing
    (same-day or travessia pool) anchors ``local_date`` and is never
    its opening. The previous day's own opening is reproduced with
    the same rule, chained through the day before, so an incomplete
    previous day never consumes a census. Short-circuits when the
    previous day already has a real closing.
    """
    previous_day = local_date - _ONE_DAY
    if _first_accepted(_closing_candidates(previous_day)) is not None:
        return None
    previous_opening = _first_accepted(_opening_candidates(previous_day))
    if previous_opening is not None:
        # Only a real opening can be displaced by the day before's
        # substituted closing; a substituted opening never is, so the
        # chain stops at the first day without a real opening.
        previous_consumed = _previous_substituted_closing(previous_day, cap)
        previous_opening = _first_accepted_after(
            _opening_candidates(previous_day), previous_consumed
        )
    if previous_opening is None:
        opening_substitute = _opening_substitute(previous_day, cap)
        previous_opening = (
            opening_substitute[0] if opening_substitute is not None else None
        )
    if previous_opening is None:
        return None
    previous_closing = _closing_substitute(previous_day, cap)
    if previous_closing is None:
        return None
    candidate, _crossed_days, _gap = previous_closing
    if candidate.run.pk == previous_opening.run.pk:
        return None
    return candidate


def accepted_photograph_queryset(
    run: IngestionRun,
) -> QuerySet[CensusSnapshot] | None:
    """Return the validated snapshot queryset of ``run``, or ``None``.

    Enforces single capture instant, sector coverage completeness, unique run
    provenance, and the rolling-baseline row-count inflation guard.
    """
    captured_at = _unique_capture_instant(run)
    if captured_at is None or run.finished_at is None:
        return None

    photograph = CensusSnapshot.objects.filter(captured_at=captured_at)
    coverage = validate_snapshot_completeness(photograph)
    if not coverage["accepted"]:
        return None
    if resolve_single_census_run(photograph) != run.pk:
        return None

    baseline_row_counts = recent_accepted_census_row_counts(
        before=run.finished_at,
        exclude_run_id=run.pk,
    )
    if not validate_census_row_count_anomaly(
        row_count=coverage["row_count"],
        baseline_row_counts=baseline_row_counts,
    )["accepted"]:
        return None

    return photograph


def _accepted_census(run: IngestionRun) -> AcceptedCensus | None:
    """Accept ``run`` as a census photograph, or return ``None``.

    Acceptance requires one complete snapshot photograph whose rows all belong
    to this exact execution, pass the row-count anomaly guard, and resolve the
    exact official occupancy measurement of the same run. A measurement of
    another census is never reused.
    """
    if accepted_photograph_queryset(run) is None:
        return None

    measurement = OccupancyMeasurement.objects.filter(
        census_run_id=run.pk
    ).first()
    if measurement is None:
        return None

    return AcceptedCensus(run=run, measurement=measurement)


def _unique_capture_instant(run: IngestionRun) -> datetime | None:
    """Return the single snapshot instant of ``run``, or ``None``.

    ``None`` means the run persisted no snapshot or persisted more than one
    photograph, either of which makes its provenance ambiguous.
    """
    instants = set(
        CensusSnapshot.objects.filter(ingestion_run_id=run.pk)
        .order_by()
        .values_list("captured_at", flat=True)
        .distinct()
    )
    if len(instants) != 1:
        return None
    return instants.pop()
