"""Unit: sector attribution projection for post-medical-discharge intervals.

PMDS-S2 pure layer: independent N/V/S/A partitions, sector rows that reconcile
with the hospital reference, primary attribution-loss reasons, maximum
observation-exit lag and the sector selector contract (empty = hospital,
dedicated sentinel = unknown sector, unknown code = actionable error).

The SQL eligibility/provenance gates are covered by
``tests/integration/test_post_medical_discharge_sector_indicators.py`` and the
real user journey by
``tests/integration/test_post_medical_discharge_browser.py``.

Every fixture here is synthetic.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.discharges.indicators import AnalysisPeriod, ExitObservation
from apps.discharges.sector_indicators import (
    REASON_AMBIGUOUS_POSITION,
    REASON_IDENTIFIED,
    REASON_LINK_INCONSISTENT,
    REASON_MISSING_CODE,
    REASON_NO_ADMISSION_START,
    REASON_NO_ELIGIBLE_PHOTOGRAPH,
    STRIP_WHITESPACE_CHARS,
    UNKNOWN_SECTOR_KEY,
    AttributedExit,
    UnknownSectorError,
    build_sector_projection,
    resolve_sector_selection,
)

BAHIA = ZoneInfo("America/Bahia")
NOVEMBER = AnalysisPeriod(start=date(2025, 11, 1), end=date(2025, 11, 30))
_UNSET = object()


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return _bahia(NOVEMBER.start.year, NOVEMBER.start.month, day, hour, minute)


def _exit(
    day: int,
    *,
    hours: float = 6.0,
    alta_em: datetime | None | object = _UNSET,
    reason: str = REASON_IDENTIFIED,
    code: str | None = "640",
    name: str | None = "CLINICA MEDICA",
    observed_at: datetime | None | object = _UNSET,
) -> AttributedExit:
    """One cohort exit whose interval starts at ``day 08:00`` unless pinned."""
    if alta_em is _UNSET:
        resolved_alta: datetime | None = _at(day, 8)
    elif alta_em is None or isinstance(alta_em, datetime):
        resolved_alta = alta_em
    else:  # pragma: no cover - guards a test typo, never product input
        raise TypeError("alta_em must be a datetime, None or _UNSET")
    saida_em = (resolved_alta or _at(day, 8)) + timedelta(hours=hours)

    if observed_at is _UNSET:
        resolved_observed: datetime | None = (
            _at(day, 7)
            if reason
            in {
                REASON_IDENTIFIED,
                REASON_AMBIGUOUS_POSITION,
                REASON_MISSING_CODE,
            }
            else None
        )
    elif observed_at is None or isinstance(observed_at, datetime):
        resolved_observed = observed_at
    else:  # pragma: no cover - guards a test typo, never product input
        raise TypeError("observed_at must be a datetime, None or _UNSET")

    return AttributedExit(
        observation=ExitObservation(
            alta_em=resolved_alta, saida_em=saida_em
        ),
        reason=reason,
        sector_code=code,
        sector_name=name,
        observed_at=resolved_observed,
    )


class TestIndependentCoverageDimensions:
    """N/V/S/A stay independent and the spec 10/8/9/7 example reconciles."""

    def test_spec_example_partitions_and_denominators(self) -> None:
        exits = [
            _exit(day) for day in range(1, 8)
        ]  # 7 valid and identified
        exits.append(_exit(8, reason=REASON_NO_ELIGIBLE_PHOTOGRAPH, code=None))
        exits.append(_exit(9, alta_em=None))
        exits.append(_exit(10, alta_em=_at(10, 13), hours=-1))

        projection = build_sector_projection(NOVEMBER, exits)

        assert projection.hospital.partition.captured == 10
        assert projection.hospital.partition.valid == 8
        assert projection.attribution.captured == 10
        assert projection.attribution.identified == 9
        assert projection.hospital_row.captured == 10
        assert projection.hospital_row.valid == 8
        assert projection.hospital_row.sector_known == 9
        assert projection.hospital_row.both == 7
        assert projection.hospital_row.valid_percent == pytest.approx(80.0)
        assert projection.hospital_row.sector_known_percent == pytest.approx(90.0)
        assert projection.hospital_row.both_percent == pytest.approx(70.0)

    def test_attribution_partition_sums_captured(self) -> None:
        exits = [
            _exit(1),
            _exit(2, reason=REASON_LINK_INCONSISTENT, code=None),
            _exit(3, reason=REASON_NO_ADMISSION_START, code=None),
            _exit(4, reason=REASON_NO_ELIGIBLE_PHOTOGRAPH, code=None),
            _exit(5, reason=REASON_AMBIGUOUS_POSITION, code=None),
            _exit(6, reason=REASON_MISSING_CODE, code=""),
        ]

        projection = build_sector_projection(NOVEMBER, exits)

        counts = dict(projection.attribution.reason_counts)
        assert sum(counts.values()) == 6
        assert counts[REASON_LINK_INCONSISTENT] == 1
        assert counts[REASON_NO_ADMISSION_START] == 1
        assert counts[REASON_NO_ELIGIBLE_PHOTOGRAPH] == 1
        assert counts[REASON_AMBIGUOUS_POSITION] == 1
        assert counts[REASON_MISSING_CODE] == 1
        assert counts[REASON_IDENTIFIED] == 1

    def test_unknown_row_keeps_valid_durations_in_hospital_totals(self) -> None:
        exits = [
            _exit(1),
            _exit(2),
            _exit(3, reason=REASON_AMBIGUOUS_POSITION, code=None),
            _exit(4, reason=REASON_NO_ELIGIBLE_PHOTOGRAPH, code=None, hours=6),
        ]

        projection = build_sector_projection(NOVEMBER, exits)

        assert projection.hospital.partition.captured == 4
        assert projection.hospital.partition.valid == 4
        assert projection.hospital_row.bed_hours == pytest.approx(24.0)
        assert projection.unknown_row.captured == 2
        assert projection.unknown_row.valid == 2
        assert projection.unknown_row.bed_hours == pytest.approx(12.0)
        sector_hours = sum(
            row.bed_hours
            for row in projection.sector_rows
            if row.bed_hours is not None
        )
        unknown_hours = projection.unknown_row.bed_hours
        assert unknown_hours is not None
        assert projection.hospital_row.bed_hours == pytest.approx(
            sector_hours + unknown_hours
        )

    def test_sector_rows_plus_unknown_reconcile_counts_and_hours(self) -> None:
        exits = [
            _exit(1, code="640", name="CLINICA"),
            _exit(2, code="640", name="CLINICA", hours=12),
            _exit(3, code="641", name="UTI"),
            _exit(4, reason=REASON_NO_ELIGIBLE_PHOTOGRAPH, code=None),
            _exit(5, alta_em=None, code="641", name="UTI"),
        ]

        projection = build_sector_projection(NOVEMBER, exits)
        rows = projection.table_rows

        assert {row.code for row in rows if not row.is_unknown} == {"640", "641"}
        assert sum(row.captured for row in rows) == projection.hospital_row.captured
        assert sum(row.valid for row in rows) == projection.hospital_row.valid
        total_hours = sum(
            row.bed_hours for row in rows if row.bed_hours is not None
        )
        assert total_hours == pytest.approx(projection.hospital_row.bed_hours)


class TestSectorNamesAndGrouping:
    """The operational code is the key and the displayed name is historical."""

    def test_most_recent_observed_name_wins(self) -> None:
        exits = [
            _exit(1, code="640", name="ANTIGO", observed_at=_at(5, 7)),
            _exit(2, code="640", name="NOVO", observed_at=_at(9, 7)),
        ]

        projection = build_sector_projection(NOVEMBER, exits)

        assert len(projection.sector_rows) == 1
        assert projection.sector_rows[0].code == "640"
        assert projection.sector_rows[0].name == "NOVO"

    def test_name_tie_break_is_deterministic(self) -> None:
        exits = [
            _exit(1, code="640", name="ZETA", observed_at=_at(9, 7)),
            _exit(2, code="640", name="ALFA", observed_at=_at(9, 7)),
        ]

        forward = build_sector_projection(NOVEMBER, exits)
        reverse = build_sector_projection(NOVEMBER, list(reversed(exits)))

        assert forward.sector_rows[0].name == reverse.sector_rows[0].name
        assert forward.sector_rows[0].name == "ZETA"

    def test_distinct_codes_sharing_a_name_stay_separate(self) -> None:
        exits = [
            _exit(1, code="640", name="CLINICA"),
            _exit(2, code="641", name="CLINICA"),
        ]

        projection = build_sector_projection(NOVEMBER, exits)

        assert [row.code for row in projection.sector_rows] == ["640", "641"]

    def test_empty_code_is_unknown_even_when_name_exists(self) -> None:
        exits = [_exit(1, code="  ", name="CLINICA")]

        projection = build_sector_projection(NOVEMBER, exits)

        assert projection.sector_rows == ()
        assert projection.unknown_row.captured == 1
        assert projection.attribution.missing_code == 1


class TestObservationLag:
    """Observation-exit lag is reported per sector and globally."""

    def test_max_lag_per_sector_and_global(self) -> None:
        exits = [
            _exit(1, code="640", observed_at=_at(1, 7)),  # 7h
            _exit(1, code="640", observed_at=_at(1, 11)),  # 3h
            _exit(2, code="641", observed_at=_at(2, 9)),  # 5h
            _exit(
                3,
                reason=REASON_AMBIGUOUS_POSITION,
                code=None,
                observed_at=_at(3, 6),
            ),  # 8h
        ]

        projection = build_sector_projection(NOVEMBER, exits)
        rows = {row.code: row for row in projection.sector_rows if row.code}

        assert rows["640"].max_lag_hours == pytest.approx(7.0)
        assert rows["641"].max_lag_hours == pytest.approx(5.0)
        assert projection.unknown_row.max_lag_hours == pytest.approx(8.0)
        assert projection.max_lag_hours == pytest.approx(8.0)
        assert projection.hospital_row.max_lag_hours == pytest.approx(8.0)

    def test_no_observation_leaves_lag_unavailable(self) -> None:
        exits = [_exit(1, reason=REASON_NO_ELIGIBLE_PHOTOGRAPH, code=None)]

        projection = build_sector_projection(NOVEMBER, exits)

        assert projection.max_lag_hours is None
        assert projection.unknown_row.max_lag_hours is None


class TestEmptyCohort:
    """No captured exit keeps every time value unavailable, not zero."""

    def test_empty_cohort(self) -> None:
        projection = build_sector_projection(NOVEMBER, [])

        assert projection.hospital_row.captured == 0
        assert projection.hospital_row.bed_hours is None
        assert projection.hospital_row.median_hours is None
        assert projection.unknown_row.captured == 0
        assert projection.attribution.identified == 0
        assert projection.max_lag_hours is None


class TestStripWhitespaceContract:
    """The SQL normalization set must match Python ``str.strip()`` exactly."""

    def test_character_set_matches_python_str_isspace(self) -> None:
        python_whitespace = {
            chr(code) for code in range(0x110000) if chr(code).isspace()
        }

        assert set(STRIP_WHITESPACE_CHARS) == python_whitespace
        assert len(STRIP_WHITESPACE_CHARS) == len(python_whitespace)


class TestSectorSelection:
    """Empty value is hospital; the sentinel is unknown; bad code is an error."""

    def _projection(self):
        return build_sector_projection(
            NOVEMBER,
            [
                _exit(1, code="640", name="CLINICA"),
                _exit(2, code="641", name="UTI"),
                _exit(3, reason=REASON_AMBIGUOUS_POSITION, code=None),
            ],
        )

    def test_empty_value_selects_hospital(self) -> None:
        row = resolve_sector_selection(self._projection(), "")

        assert row.is_hospital is True
        assert row.captured == 3

    def test_unknown_sentinel_is_distinct_from_hospital(self) -> None:
        row = resolve_sector_selection(self._projection(), UNKNOWN_SECTOR_KEY)

        assert row.is_unknown is True
        assert row.is_hospital is False
        assert row.captured == 1

    def test_known_code_selects_that_sector(self) -> None:
        row = resolve_sector_selection(self._projection(), "sector:640")

        assert row.code == "640"
        assert row.captured == 1

    def test_known_code_equal_to_unknown_sentinel_is_encoded_separately(
        self,
    ) -> None:
        projection = build_sector_projection(
            NOVEMBER,
            [
                _exit(1, code=UNKNOWN_SECTOR_KEY, name="CODIGO REAL"),
                _exit(2, code="sector:640", name="CODIGO PREFIXADO"),
                _exit(3, reason=REASON_AMBIGUOUS_POSITION, code=None),
            ],
        )

        unknown = resolve_sector_selection(projection, UNKNOWN_SECTOR_KEY)
        sentinel_like_code = resolve_sector_selection(
            projection, f"sector:{UNKNOWN_SECTOR_KEY}"
        )
        prefix_like_code = resolve_sector_selection(
            projection, "sector:sector:640"
        )

        assert unknown.is_unknown is True
        assert sentinel_like_code.code == UNKNOWN_SECTOR_KEY
        assert sentinel_like_code.is_unknown is False
        assert sentinel_like_code.captured == 1
        assert prefix_like_code.code == "sector:640"
        assert prefix_like_code.captured == 1

    def test_unencoded_known_code_is_not_silently_accepted(self) -> None:
        with pytest.raises(UnknownSectorError):
            resolve_sector_selection(self._projection(), "640")

    def test_unknown_code_raises_actionable_error(self) -> None:
        with pytest.raises(UnknownSectorError) as error:
            resolve_sector_selection(self._projection(), "999")

        assert "não existe" in str(error.value)
        assert "setor" in str(error.value).lower()
