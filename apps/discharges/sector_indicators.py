"""Read-only sector attribution for the medical-discharge-to-exit interval.

PMDS-S2 extends the temporal hospital projection with the last historical
census position observed inside the linked admission. The rules are
deliberately narrow and fail closed:

- the discharge must link to a canonical admission whose patient record
  matches after ``strip()``, whose start is known and not after the exit and
  whose ``reconciliation_status`` is strictly ``reconciled`` or
  ``already_reconciled``; no clinical rematching is attempted;
- a photograph is evidence only when one succeeded ``census_extraction`` run
  owns exactly one capture instant, the entire photograph reaches the public
  ``MINIMUM_CENSUS_SECTORS`` coverage gate and every row at the instant
  belongs to that same non-null execution;
- only occupied rows of the patient with a captured instant in the closed
  ``[admission_date, saida_em]`` interval participate.

Eligibility, provenance and latest-position resolution run in one batch SQL
statement. The application then projects aggregate N/V/S/A scopes, primary
attribution-loss reasons and observation-exit lag. Nothing here writes to the
sources, contacts the legacy system or persists eligibility.

The full interval belongs to the inferred exit sector: transfers are not
split and the projection never claims exact location, exclusive
responsibility or physical occupancy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

from django.db import connection

from apps.census.models import BedStatus, CensusSnapshot
from apps.census.services import MINIMUM_CENSUS_SECTORS
from apps.discharges.indicators import (
    SECONDS_PER_HOUR,
    AnalysisPeriod,
    ExitObservation,
    HospitalIndicators,
    build_hospital_indicators,
    time_aggregate,
)
from apps.discharges.models import DischargeRecord
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    Patient,
)

UNKNOWN_SECTOR_KEY: str = "__unknown__"
"""Dedicated selector value for the unknown-sector row.

It is distinct from the empty value, which selects the full hospital
reference, and it lives outside the known source-code namespace
(``SECTOR_CODE_SELECTOR_PREFIX``).
"""

SECTOR_CODE_SELECTOR_PREFIX: str = "sector:"
"""Selector namespace for known operational source codes.

Every known code is encoded as ``sector:<code>``. The prefix keeps the
encoding injective and disjoint from the empty hospital value and from
``UNKNOWN_SECTOR_KEY``, including when the real source code is
``__unknown__`` or itself starts with ``sector:``. The source code shown to
the user stays the unencoded historical value.
"""


def sector_selector_value(code: str) -> str:
    """Encode one observed operational code for the sector selector."""
    return f"{SECTOR_CODE_SELECTOR_PREFIX}{code}"

CENSUS_EXTRACTION_INTENT: str = "census_extraction"
"""Stable ingestion intent that owns a complete hospital census photograph."""

REASON_LINK_INCONSISTENT = "link_inconsistent"
REASON_NO_ADMISSION_START = "no_admission_start"
REASON_NO_ELIGIBLE_PHOTOGRAPH = "no_eligible_photograph"
REASON_AMBIGUOUS_POSITION = "ambiguous_position"
REASON_MISSING_CODE = "missing_code"
REASON_IDENTIFIED = "identified"

_REASON_DEFINITIONS: tuple[tuple[str, str, str], ...] = (
    (
        REASON_LINK_INCONSISTENT,
        "link_inconsistent",
        "Vínculo ausente ou inconsistente",
    ),
    (
        REASON_NO_ADMISSION_START,
        "no_admission_start",
        "Sem início de internação válido",
    ),
    (
        REASON_NO_ELIGIBLE_PHOTOGRAPH,
        "no_eligible_photograph",
        "Sem fotografia censitária elegível",
    ),
    (
        REASON_AMBIGUOUS_POSITION,
        "ambiguous_position",
        "Posição ambígua na última fotografia",
    ),
    (
        REASON_MISSING_CODE,
        "missing_code",
        "Código de setor ausente",
    ),
    (
        REASON_IDENTIFIED,
        "identified",
        "Setor identificado",
    ),
)
"""Primary attribution reasons in canonical presentation order."""

_REASON_ATTRIBUTES = {reason for reason, _field, _label in _REASON_DEFINITIONS}


class UnknownSectorError(ValueError):
    """The requested sector code does not exist in the selected cohort."""


@dataclass(frozen=True)
class AttributedExit:
    """One cohort exit with its primary sector-attribution outcome.

    ``sector_code``/``sector_name`` are normalized historical evidence and
    stay ``None`` for every reason except ``REASON_IDENTIFIED``.
    ``observed_at`` is the latest eligible capture instant containing the
    patient, when one exists. No patient identifier crosses this boundary.
    """

    observation: ExitObservation
    reason: str
    sector_code: str | None = None
    sector_name: str | None = None
    observed_at: datetime | None = None


def attributed_code(exit: AttributedExit) -> str:
    """Normalized operational code of one exit; empty when not identified.

    Single spelling of the rule shared by the sector projection and by the
    trend scope filter, so a blank code and a non-identified reason can never
    be classified differently in the two places.
    """
    if exit.reason != REASON_IDENTIFIED:
        return ""
    return (exit.sector_code or "").strip()


@dataclass(frozen=True)
class AttributionPartition:
    """Primary attribution partition of the captured exits; it sums to ``N``."""

    captured: int
    link_inconsistent: int
    no_admission_start: int
    no_eligible_photograph: int
    ambiguous_position: int
    missing_code: int
    identified: int

    @property
    def reason_counts(self) -> tuple[tuple[str, int], ...]:
        return tuple(
            (reason, getattr(self, attribute))
            for reason, attribute, _label in _REASON_DEFINITIONS
        )

    @property
    def reason_summaries(self) -> tuple[tuple[str, str, int], ...]:
        return tuple(
            (reason, label, getattr(self, attribute))
            for reason, attribute, label in _REASON_DEFINITIONS
        )


def _percent(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return numerator / denominator * 100.0


@dataclass(frozen=True)
class SectorRow:
    """Aggregate of one analytical scope (hospital, sector or unknown).

    ``None`` time values are unavailable; ``0.0`` is a real observed zero.
    ``captured`` is the scope denominator and ``valid`` its temporally valid
    intervals. The hospital row additionally exposes independent
    ``sector_known`` and ``both`` counts.
    """

    code: str | None
    name: str
    captured: int
    valid: int
    sector_known: int
    both: int
    bed_hours: float | None
    bed_days: float | None
    equivalent_beds: float | None
    median_hours: float | None
    p90_hours: float | None
    max_lag_hours: float | None
    is_unknown: bool = False
    is_hospital: bool = False

    @property
    def valid_percent(self) -> float | None:
        return _percent(self.valid, self.captured)

    @property
    def sector_known_percent(self) -> float | None:
        return _percent(self.sector_known, self.captured)

    @property
    def both_percent(self) -> float | None:
        return _percent(self.both, self.captured)

    @property
    def has_captured(self) -> bool:
        return self.captured > 0

    @property
    def has_valid(self) -> bool:
        return self.valid > 0

    @property
    def selector_value(self) -> str:
        """Value this scope uses in the sector selector querystring."""
        if self.is_hospital:
            return ""
        if self.is_unknown:
            return UNKNOWN_SECTOR_KEY
        return sector_selector_value(self.code or "")



@dataclass(frozen=True)
class SectorProjection:
    """One read-only projection of a cohort for the hospital indicators page."""

    period: AnalysisPeriod
    hospital: HospitalIndicators
    hospital_row: SectorRow
    sector_rows: tuple[SectorRow, ...]
    unknown_row: SectorRow
    attribution: AttributionPartition
    max_lag_hours: float | None

    @property
    def table_rows(self) -> tuple[SectorRow, ...]:
        """Sector rows plus the unknown row; they reconcile with the hospital."""
        return self.sector_rows + (self.unknown_row,)


def _row(
    period: AnalysisPeriod,
    *,
    code: str | None,
    name: str,
    captured: int,
    valid: int,
    sector_known: int,
    both: int,
    durations_hours: list[float],
    max_lag_hours: float | None,
    is_unknown: bool = False,
    is_hospital: bool = False,
) -> SectorRow:
    aggregate = time_aggregate(period, durations_hours)
    return SectorRow(
        code=code,
        name=name,
        captured=captured,
        valid=valid,
        sector_known=sector_known,
        both=both,
        bed_hours=aggregate.bed_hours,
        bed_days=aggregate.bed_days,
        equivalent_beds=aggregate.equivalent_beds,
        median_hours=aggregate.median_hours,
        p90_hours=aggregate.p90_hours,
        max_lag_hours=max_lag_hours,
        is_unknown=is_unknown,
        is_hospital=is_hospital,
    )


def _lag_hours(exit: AttributedExit) -> float | None:
    observed_at = exit.observed_at
    if observed_at is None:
        return None
    lag_seconds = (exit.observation.saida_em - observed_at).total_seconds()
    lag = lag_seconds / SECONDS_PER_HOUR
    return lag if lag >= 0 else None


def _max_lag(lags: list[float]) -> float | None:
    return max(lags) if lags else None


@dataclass
class _SectorBucket:
    captured: int = 0
    valid: int = 0
    durations_hours: list[float] = field(default_factory=list)
    latest_name: tuple[datetime, str] | None = None
    lags: list[float] = field(default_factory=list)


def build_sector_projection(
    period: AnalysisPeriod, exits: Iterable[AttributedExit]
) -> SectorProjection:
    """Project independent scopes from already-attributed cohort exits.

    The hospital scope is the same temporal projection used by PMDS-S1; the
    sector scopes only reuse the shared ``time_aggregate`` rule. Attribution
    and temporal losses are separate dimensions and must never be added
    together as if they were disjoint exclusions.
    """
    attributed = list(exits)
    observations = [exit.observation for exit in attributed]
    hospital = build_hospital_indicators(period, observations)

    counts = {reason: 0 for reason in _REASON_ATTRIBUTES}
    identified_valid = 0
    global_lags: list[float] = []

    sector_buckets: dict[str, _SectorBucket] = {}
    unknown_captured = 0
    unknown_valid = 0
    unknown_durations: list[float] = []
    unknown_lags: list[float] = []

    for exit in attributed:
        reason = exit.reason
        if reason not in _REASON_ATTRIBUTES:
            raise ValueError(f"unknown attribution reason: {reason!r}")

        duration_seconds = exit.observation.duration_seconds
        valid = duration_seconds is not None and duration_seconds >= 0
        duration_hours = (
            duration_seconds / SECONDS_PER_HOUR
            if valid and duration_seconds is not None
            else None
        )
        lag = _lag_hours(exit)
        if lag is not None:
            global_lags.append(lag)

        code = attributed_code(exit)
        if reason == REASON_IDENTIFIED and not code:
            reason = REASON_MISSING_CODE

        counts[reason] += 1

        if reason == REASON_IDENTIFIED:
            if duration_hours is not None:
                identified_valid += 1
            bucket = sector_buckets.setdefault(code, _SectorBucket())
            bucket.captured += 1
            if duration_hours is not None:
                bucket.valid += 1
                bucket.durations_hours.append(duration_hours)
            name = (exit.sector_name or "").strip()
            if name and exit.observed_at is not None:
                candidate = (exit.observed_at, name)
                if bucket.latest_name is None or candidate > bucket.latest_name:
                    bucket.latest_name = candidate
            if lag is not None:
                bucket.lags.append(lag)
        else:
            unknown_captured += 1
            if duration_hours is not None:
                unknown_valid += 1
                unknown_durations.append(duration_hours)
            if lag is not None:
                unknown_lags.append(lag)

    sector_rows = tuple(
        _row(
            period,
            code=code,
            name=bucket.latest_name[1] if bucket.latest_name else "",
            captured=bucket.captured,
            valid=bucket.valid,
            sector_known=bucket.captured,
            both=bucket.valid,
            durations_hours=bucket.durations_hours,
            max_lag_hours=_max_lag(bucket.lags),
        )
        for code, bucket in sorted(sector_buckets.items(), key=lambda item: item[0])
    )

    # The hospital time aggregate is exactly the PMDS-S1 projection, never a
    # mean of sector medians and never filtered to identified sectors only.
    hospital_row = SectorRow(
        code=None,
        name="Hospital inteiro",
        captured=hospital.partition.captured,
        valid=hospital.partition.valid,
        sector_known=counts[REASON_IDENTIFIED],
        both=identified_valid,
        bed_hours=hospital.bed_hours,
        bed_days=hospital.bed_days,
        equivalent_beds=hospital.equivalent_beds,
        median_hours=hospital.median_hours,
        p90_hours=hospital.p90_hours,
        max_lag_hours=_max_lag(global_lags),
        is_hospital=True,
    )

    unknown_row = _row(
        period,
        code=None,
        name="Setor não identificado",
        captured=unknown_captured,
        valid=unknown_valid,
        sector_known=0,
        both=0,
        durations_hours=unknown_durations,
        max_lag_hours=_max_lag(unknown_lags),
        is_unknown=True,
    )

    attribution = AttributionPartition(
        captured=len(attributed),
        **{attribute: counts[reason] for reason, attribute, _label in _REASON_DEFINITIONS},
    )

    return SectorProjection(
        period=period,
        hospital=hospital,
        hospital_row=hospital_row,
        sector_rows=sector_rows,
        unknown_row=unknown_row,
        attribution=attribution,
        max_lag_hours=_max_lag(global_lags),
    )


def find_scope_row(
    projection: SectorProjection, raw_value: str | None
) -> SectorRow | None:
    """Scope row for a selector value, or ``None`` when it is not present.

    Callers that must not fail silently use this lookup for a *comparison*
    window, where a sector absent from the preceding cohort is an explicit
    unavailability rather than an invalid current filter.
    """
    value = (raw_value or "").strip()
    if value == "":
        return projection.hospital_row
    if value == UNKNOWN_SECTOR_KEY:
        return projection.unknown_row
    if value.startswith(SECTOR_CODE_SELECTOR_PREFIX):
        code = value[len(SECTOR_CODE_SELECTOR_PREFIX) :]
        for row in projection.sector_rows:
            if row.code == code:
                return row
    return None


def resolve_sector_selection(
    projection: SectorProjection, raw_value: str | None
) -> SectorRow:
    """Resolve the selector value to a scope row.

    ``""`` means the full hospital reference and ``UNKNOWN_SECTOR_KEY`` the
    dedicated unknown row. Known operational codes are always encoded as
    ``sector:<code>``; this keeps a real code equal to the sentinel or to the
    prefix itself selectable. Any other value raises instead of silently
    showing the hospital.
    """
    row = find_scope_row(projection, raw_value)
    if row is not None:
        return row
    raise UnknownSectorError(
        "O setor informado não existe nesta coorte. "
        "Selecione outro setor ou limpe o filtro de setor."
    )


_DISCHARGE = DischargeRecord._meta.db_table
_ADMISSION = Admission._meta.db_table
_PATIENT = Patient._meta.db_table
_CENSUS = CensusSnapshot._meta.db_table
_INGESTION_RUN = IngestionRun._meta.db_table

STRIP_WHITESPACE_CHARS: str = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0"
    "\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
"""Exact character set removed by Python ``str.strip()``.

PostgreSQL's default ``btrim``/``TRIM`` removes spaces only. Passing this
set to ``btrim(value, characters)`` keeps the SQL candidate predicates,
position collapse and whole-photograph completeness gate equivalent to the
public Python ``strip()`` rules.
"""


def _btrim(expression: str) -> str:
    return f"btrim({expression}, %(strip_chars)s)"


ATTRIBUTION_SQL = f"""
WITH cohort AS (
    SELECT
        dr.id AS discharge_id,
        dr.alta_em,
        dr.saida_em,
        {_btrim("dr.prontuario")} AS record,
        a.admission_date,
        CASE
            WHEN dr.admission_id IS NOT NULL
             AND dr.reconciliation_status IN (
                 %(reconciled)s, %(already_reconciled)s
             )
             AND a.merged_into_id IS NULL
             AND p.id IS NOT NULL
             AND {_btrim("dr.prontuario")} <> ''
             AND {_btrim("p.patient_source_key")} = {_btrim("dr.prontuario")}
            THEN TRUE
            ELSE FALSE
        END AS link_valid
    FROM {_DISCHARGE} dr
    LEFT JOIN {_ADMISSION} a ON a.id = dr.admission_id
    LEFT JOIN {_PATIENT} p ON p.id = a.patient_id
    WHERE dr.saida_em >= %(period_start)s
      AND dr.saida_em < %(period_end)s
),
candidate_instant AS (
    SELECT DISTINCT s.captured_at
    FROM cohort c
    JOIN {_CENSUS} s
      ON s.bed_status = %(occupied)s
     AND {_btrim("s.prontuario")} = c.record
     AND s.captured_at >= c.admission_date
     AND s.captured_at <= c.saida_em
    WHERE c.link_valid
      AND c.admission_date IS NOT NULL
      AND c.admission_date <= c.saida_em
),
capture AS (
    SELECT
        s.captured_at,
        COUNT(DISTINCT {_btrim("s.setor")})
            FILTER (WHERE {_btrim("s.setor")} <> '') AS sector_count,
        COUNT(DISTINCT s.ingestion_run_id) AS run_count,
        COUNT(*) FILTER (WHERE s.ingestion_run_id IS NULL) AS null_run_count,
        MIN(s.ingestion_run_id) AS run_id
    FROM {_CENSUS} s
    JOIN candidate_instant ci ON ci.captured_at = s.captured_at
    GROUP BY s.captured_at
),
candidate_capture AS (
    SELECT c.captured_at, c.run_id
    FROM capture c
    JOIN {_INGESTION_RUN} r ON r.id = c.run_id
    WHERE c.sector_count >= %(minimum_sectors)s
      AND c.run_count = 1
      AND c.null_run_count = 0
      AND r.intent = %(census_intent)s
      AND r.status = %(succeeded)s
),
run_capture AS (
    SELECT
        s.ingestion_run_id AS run_id,
        COUNT(DISTINCT s.captured_at) AS instant_count
    FROM {_CENSUS} s
    JOIN candidate_capture cc ON cc.run_id = s.ingestion_run_id
    GROUP BY s.ingestion_run_id
),
eligible_capture AS (
    SELECT cc.captured_at
    FROM candidate_capture cc
    JOIN run_capture rc ON rc.run_id = cc.run_id
    WHERE rc.instant_count = 1
),
positions AS (
    SELECT DISTINCT
        c.discharge_id,
        e.captured_at,
        {_btrim("s.setor_codigo")} AS code,
        {_btrim("s.setor")} AS sector_name,
        {_btrim("s.leito")} AS bed
    FROM cohort c
    JOIN eligible_capture e
      ON e.captured_at >= c.admission_date
     AND e.captured_at <= c.saida_em
    JOIN {_CENSUS} s
      ON s.captured_at = e.captured_at
     AND s.bed_status = %(occupied)s
     AND {_btrim("s.prontuario")} = c.record
    WHERE c.link_valid
      AND c.admission_date IS NOT NULL
      AND c.admission_date <= c.saida_em
),
latest AS (
    SELECT
        p.*,
        COUNT(*) OVER (
            PARTITION BY p.discharge_id, p.captured_at
        ) AS position_count,
        ROW_NUMBER() OVER (
            PARTITION BY p.discharge_id ORDER BY p.captured_at DESC
        ) AS position_rank
    FROM positions p
)
SELECT
    c.discharge_id,
    c.alta_em,
    c.saida_em,
    CASE
        WHEN NOT c.link_valid THEN %(link_inconsistent)s
        WHEN c.admission_date IS NULL OR c.admission_date > c.saida_em
            THEN %(no_admission_start)s
        WHEN l.discharge_id IS NULL THEN %(no_eligible_photograph)s
        WHEN l.position_count > 1 THEN %(ambiguous_position)s
        WHEN l.code = '' THEN %(missing_code)s
        ELSE %(identified)s
    END AS reason,
    l.captured_at,
    l.code,
    l.sector_name
FROM cohort c
LEFT JOIN latest l
  ON l.discharge_id = c.discharge_id
 AND l.position_rank = 1
ORDER BY c.discharge_id
"""


def _attribution_params(period: AnalysisPeriod) -> dict[str, Any]:
    return {
        "period_start": period.start_at,
        "period_end": period.effective_end_at,
        "reconciled": RECONCILIATION_STATUS_RECONCILED,
        "already_reconciled": RECONCILIATION_STATUS_ALREADY_RECONCILED,
        "minimum_sectors": MINIMUM_CENSUS_SECTORS,
        "census_intent": CENSUS_EXTRACTION_INTENT,
        "succeeded": "succeeded",
        "occupied": BedStatus.OCCUPIED,
        "link_inconsistent": REASON_LINK_INCONSISTENT,
        "no_admission_start": REASON_NO_ADMISSION_START,
        "no_eligible_photograph": REASON_NO_ELIGIBLE_PHOTOGRAPH,
        "ambiguous_position": REASON_AMBIGUOUS_POSITION,
        "missing_code": REASON_MISSING_CODE,
        "identified": REASON_IDENTIFIED,
        "strip_chars": STRIP_WHITESPACE_CHARS,
    }


def load_attributed_exits(period: AnalysisPeriod) -> list[AttributedExit]:
    """Read one row per cohort exit; eligibility and resolution run in SQL."""
    with connection.cursor() as cursor:
        cursor.execute(ATTRIBUTION_SQL, _attribution_params(period))
        rows = cursor.fetchall()

    attributed: list[AttributedExit] = []
    for (
        _discharge_id,
        alta_em,
        saida_em,
        reason,
        captured_at,
        code,
        sector_name,
    ) in rows:
        attributed.append(
            AttributedExit(
                observation=ExitObservation(alta_em=alta_em, saida_em=saida_em),
                reason=reason,
                sector_code=(code or "").strip() or None,
                sector_name=(sector_name or "").strip() or None,
                observed_at=captured_at,
            )
        )
    return attributed


def sector_projection(period: AnalysisPeriod) -> SectorProjection:
    """Read the cohort for ``period`` and return its sector projection."""
    return build_sector_projection(period, load_attributed_exits(period))
